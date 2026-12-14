"""Content snapshots for workspaces without a Git index."""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .verify import _atomic_write, match_repo_glob

_IGNORED_NAMES = {".git", ".pytest_cache", "__pycache__"}
_IGNORED_PATTERNS = ("*.pt", "*.safetensors", "*.npy")
_TEXT_LIMIT = 512 * 1024


@dataclass(frozen=True)
class FileSnapshot:
    sha256: str
    size: int
    text: str | None
    symlink: bool = False
    executable: bool = False

    @property
    def mode(self) -> str:
        if self.symlink:
            return "120000"
        return "100755" if self.executable else "100644"


def _ignored(name):
    return name in _IGNORED_NAMES or any(fnmatch.fnmatchcase(name, p) for p in _IGNORED_PATTERNS)


def _workspace_files(root: Path, out_dir: Path, protected_patterns=(), exact_protected_paths=(), allowed_paths=()):
    def fail(error):
        raise error

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        parent = Path(directory)
        # A protected glob may match below an otherwise ignored directory.
        dirs[:] = sorted(name for name in dirs if parent / name != out_dir and (
            allowed_paths or protected_patterns or exact_protected_paths or not _ignored(name)
        ))
        links = [name for name in dirs if (parent / name).is_symlink()]
        for name in (*links, *sorted(files)):
            path = parent / name
            relative = path.relative_to(root)
            if not allowed_paths and any(_ignored(part) for part in relative.parts):
                key = relative.as_posix()
                if key not in exact_protected_paths and not any(match_repo_glob(key, p) for p in protected_patterns):
                    continue
            yield path


def inventory(root: Path, out_dir: Path, limit: int = 30) -> str:
    paths = sorted(path.relative_to(root).as_posix() for path in _workspace_files(root, out_dir))
    return f"{len(paths)} files. First {min(limit, len(paths))} paths: {json.dumps(paths[:limit])}"


def snapshot_workspace(
    root: Path, out_dir: Path, *, protected_patterns=(), exact_protected_paths=(), allowed_paths=(),
) -> dict[str, FileSnapshot]:
    result = {}
    for path in _workspace_files(root, out_dir, protected_patterns, exact_protected_paths, allowed_paths):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            target = os.fsencode(os.readlink(path))
            entry = FileSnapshot(hashlib.sha256(target).hexdigest(), len(target), None, symlink=True)
        elif stat.S_ISREG(mode):
            digest = hashlib.sha256()
            size = 0
            content = bytearray()
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                mode = info.st_mode
                if not stat.S_ISREG(mode):
                    raise OSError(f"File type changed while taking snapshot: {path}")
                executable = bool(mode & stat.S_IXUSR)
                capture_text = info.st_size <= _TEXT_LIMIT and not _ignored(path.name)
                while chunk := stream.read(128 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                    if capture_text and size <= _TEXT_LIMIT:
                        content.extend(chunk)
            value = None
            if capture_text and len(content) == size and b"\0" not in content:
                try:
                    value = content.decode("utf-8")
                except UnicodeDecodeError:
                    pass
            entry = FileSnapshot(digest.hexdigest(), size, value, executable=executable)
        else:
            continue
        result[path.relative_to(root).as_posix()] = entry
    return result


snapshot = snapshot_workspace


def _file_label(prefix: str, path: str) -> str:
    label = os.fsencode(f"{prefix}/{path}")
    if all(33 <= byte <= 126 and byte not in (34, 92) for byte in label):
        return label.decode("ascii")
    quoted = "".join(chr(byte) if 32 <= byte <= 126 and byte not in (34, 92) else f"\\{byte:03o}"
                     for byte in label)
    return f'"{quoted}"'


def _lines(text: str) -> list[str]:
    *complete, last = text.split("\n")
    return [line + "\n" for line in complete] + ([last] if last else [])


def diff_snapshots(before: dict[str, FileSnapshot], after: dict[str, FileSnapshot]) -> tuple[dict, bytes]:
    added = sorted(after.keys() - before.keys())
    deleted = sorted(before.keys() - after.keys())
    modified = sorted(path for path in before.keys() & after.keys() if before[path] != after[path])
    mode_changed = [path for path in modified if before[path].mode != after[path].mode]
    changed = sorted(added + modified + deleted)
    entries = [(path, entry.mode, entry.sha256) for path, entry in sorted(after.items())]
    digest = hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode("ascii")).hexdigest()

    patch = []
    text_diff_omitted = []
    for path in changed:
        old, new = before.get(path), after.get(path)
        if (old is not None and old.text is None) or (new is not None and new.text is None):
            text_diff_omitted.append(path)
            continue
        old_label, new_label = _file_label("a", path), _file_label("b", path)
        if old is None or new is None:
            patch.append(f"diff --git {old_label} {new_label}\n")
            patch.append(f"new file mode {new.mode}\n" if old is None else f"deleted file mode {old.mode}\n")
        elif old.mode != new.mode:
            patch.append(f"diff --git {old_label} {new_label}\nold mode {old.mode}\nnew mode {new.mode}\n")
        diff = difflib.unified_diff(
            _lines(old.text) if old else [], _lines(new.text) if new else [],
            fromfile=old_label if old else "/dev/null",
            tofile=new_label if new else "/dev/null",
        )
        for line in diff:
            patch.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")

    content = "".join(patch).encode("utf-8")
    result = {
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "changed_files": changed,
        "mode_changed": mode_changed,
        "snapshot_digest": digest,
        "text_diff_omitted": text_diff_omitted,
        "patch_bytes": len(content),
    }
    return result, content


def write_diff(before: dict[str, FileSnapshot], after: dict[str, FileSnapshot],
               out_path: Path, patch_path: Path) -> dict:
    result, content = diff_snapshots(before, after)
    result["patch_file"] = str(patch_path)
    _atomic_write(patch_path, content)
    _atomic_write(out_path, (json.dumps(result, indent=2) + "\n").encode("utf-8"))
    return result
