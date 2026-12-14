"""Guard large whole-file and oversized slice reads."""

import json
import os
import re
import sys
from pathlib import Path

from .context_telemetry import _read_line_arg, _read_path, is_child_payload
from .host_adapter import READ_TOOLS, MalformedToolPayload, guard_payload_error, normalize_tool_payload

RESEARCH_ROUTING = (
    "仅在确需跨多个文件广泛查证时委派 research 子代理，并明确范围和停止条件。"
)

SKIP_READ_GUARD_RE = re.compile(
    r"全文读取|完整读取|直接读全文|跳过读文件护栏|read\s+full|skip\s+read\s+guard|"
    r"no\s+read\s+guard|allow\s+full\s+read",
    re.IGNORECASE,
)
_BINARY_EXTENSIONS = frozenset("""
    .png .jpg .jpeg .gif .webp .bmp .ico .svg .pdf
    .mp3 .wav .m4a .ogg .flac .mp4 .mov .webm .mkv .avi
    .zip .tar .gz .tgz .bz2 .xz .7z .pt .pth .ckpt .safetensors
    .npz .npy .pkl .parquet .so .dylib .dll .exe .wasm .bin
""".split())
_DISABLED_VALUES = {"0", "off", "false", "no"}
_LINE_COUNT_MAX_BYTES = 2 * 1024 * 1024
_SLICE_PREFIX_MAX_BYTES = 8 * 1024 * 1024
_SHORT_FILE_MAX_BYTES = 65536
_MAX_SLICE_BYTES = 32768
_RUN_MARKERS = ("summary.json", "parallel-summary.json")
_RUN_ARTIFACTS = {*_RUN_MARKERS, "last_message.md", "changes.patch", "verification.json", "stderr.log"}


def _positive_env_int(environ, name, default):
    try:
        value = int(environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _run_marker(path):
    """Inspect only top-level fields, even when a large receipt exceeds the prefix."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as stream:
            prefix = stream.read(8192).decode("utf-8", errors="ignore").lstrip()
        if not prefix.startswith("{"):
            return False
        decoder = json.JSONDecoder()
        fields = {}
        rest = prefix[1:].lstrip()
        while rest and not rest.startswith("}"):
            key, end = decoder.raw_decode(rest)
            rest = rest[end:].lstrip()
            if not isinstance(key, str) or not rest.startswith(":"):
                return False
            rest = rest[1:].lstrip()
            if path.name == "parallel-summary.json" and rest.startswith("["):
                fields[key] = True
                if "tasks" in fields and ("merge_check" in fields or "merge_checks" in fields):
                    return True
            value, end = decoder.raw_decode(rest)
            if path.name == "summary.json":
                fields[key] = value
                if isinstance(fields.get("invocation_id"), str) and fields["invocation_id"].strip():
                    return True
                if (isinstance(fields.get("mode"), str) and isinstance(fields.get("out_dir"), str)
                        and ("codex_exit_code" in fields or "status" in fields)
                        and Path(fields["out_dir"]).resolve() == path.parent):
                    return True
            rest = rest[end:].lstrip()
            if not rest.startswith(","):
                break
            rest = rest[1:].lstrip()
    except (OSError, ValueError, RecursionError, RuntimeError):
        pass
    return False


def _is_exempt_path(path, environ):
    real_path = Path(os.path.realpath(path))
    if real_path.name in _RUN_ARTIFACTS:
        parent = real_path.parent
        run_dirs = [parent]
        if parent.name.startswith("attempt-") and parent.parent.name == "attempts":
            run_dirs.append(parent.parent.parent)
        if any(_run_marker(root / marker) for root in run_dirs for marker in _RUN_MARKERS):
            return True
    normalized = Path(path).absolute()
    gemini = Path(environ.get("HOME") or Path.home()).expanduser() / ".gemini"
    roots = ["/tmp/codex-orchestrator", "/private/tmp/codex-orchestrator"]
    for candidate, base in ((normalized, gemini), (real_path, gemini.resolve())):
        if candidate.is_relative_to(base):
            parts = candidate.relative_to(base).parts
            if len(parts) >= 2 and parts[1] == "brain":
                roots.append(base / parts[0] / "brain")
    app_data = environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        roots.append(Path(app_data).expanduser() / "brain")
    return any(real_path.is_relative_to(os.path.realpath(root)) for root in roots)


def _offset_slice_overflows(path, byte_offset, start, end, max_slice):
    """Return None if the starting line cannot be reached within the scan budget."""
    if start - 1 > _SLICE_PREFIX_MAX_BYTES:
        return None
    with open(path, "rb") as stream:
        stream.seek(byte_offset)
        scan_budget = _SLICE_PREFIX_MAX_BYTES
        for _ in range(start - 1):
            line = stream.readline(scan_budget + 1)
            if not line:
                return None
            scan_budget -= len(line)
            if scan_budget < 0:
                return None
        for _ in range(end - start + 1):
            line = stream.readline(max_slice + 1)
            if not line:
                return False
            max_slice -= len(line)
            if max_slice < 0:
                return True
    return False


def evaluate_read_guard(payload, *, environ=None):
    allow = {"decision": "allow"}
    source = os.environ if environ is None else environ
    try:
        if source.get("CODEX_READ_GUARD", "").strip().lower() in _DISABLED_VALUES:
            return allow
        name, args = normalize_tool_payload(payload, guarded_tools=READ_TOOLS)
        if name not in READ_TOOLS:
            return allow

        path = _read_path(args)
        if not path or "\0" in path:
            raise MalformedToolPayload
        for key in ("ByteOffset", "byte_offset", "StartLine", "start_line", "offset",
                    "EndLine", "end_line", "limit"):
            if key in args and _read_line_arg(args, key) is None:
                raise MalformedToolPayload
        user_input = payload.get("lastUserInput") or payload.get("last_user_input")
        if isinstance(user_input, str) and SKIP_READ_GUARD_RE.search(user_input):
            return allow
        if "/handoff/" in path or path.endswith("/handoff") or _is_exempt_path(path, source):
            return allow
        if os.path.splitext(path)[1].lower() in _BINARY_EXTENSIONS:
            return allow
        if not os.path.isfile(path):
            return allow
        size = os.path.getsize(path)
        max_span = _positive_env_int(source, "CODEX_READ_GUARD_MAX_SPAN_LINES", 450)
        max_bytes = _positive_env_int(source, "CODEX_READ_GUARD_MAX_BYTES", 20480)
        max_slice = _positive_env_int(source, "CODEX_READ_GUARD_MAX_SLICE_BYTES", _MAX_SLICE_BYTES)
        byte_offset = _read_line_arg(args, "ByteOffset", "byte_offset") or 0
        start = _read_line_arg(args, "StartLine", "start_line", "offset")
        valid_start = start is None or start >= 0
        start = max(1, start if start is not None else 1)
        end = _read_line_arg(args, "EndLine", "end_line")
        limit = _read_line_arg(args, "limit")
        if end is None and limit is not None:
            end = start + limit - 1
        bounded = end is not None and 0 < end - start + 1 <= max_span
        line_count = ""
        slice_overflow = False
        if byte_offset > 0 and 0 <= size - byte_offset <= max_slice:
            return allow
        if not 0 <= byte_offset <= size:
            slice_overflow = None
        elif bounded and valid_start:
            if size <= max_slice:
                return allow
            try:
                slice_overflow = _offset_slice_overflows(path, byte_offset, start, end, max_slice)
            except OSError:
                slice_overflow = None
            if slice_overflow is False:
                return allow
        elif byte_offset == 0 and size <= max_bytes:
            return allow
        elif byte_offset == 0 and size <= _LINE_COUNT_MAX_BYTES:
            with open(path, "rb") as stream:
                count = longest = 0
                for line in stream:
                    count += 1
                    longest = max(longest, len(line))
                line_count = f"，{count:,} 行"
                if (size <= _SHORT_FILE_MAX_BYTES and count <= min(max_span, 200)
                        and longest <= 1024 and size <= max(max_bytes, count * 512)):
                    return allow
        if slice_overflow is None:
            guidance = f"无法确认所选片段不超过 {max_slice:,} 字节。请直接"
        elif slice_overflow:
            guidance = f"所选片段超过 {max_slice:,} 字节。请缩小行范围至 {max_slice:,} 字节以内，或"
        else:
            guidance = (
                f"请用 StartLine/EndLine 限定范围（通常 <= 200 行，"
                f"护栏硬上限为 <= {max_span} 行且 <= {max_slice:,} 字节），或"
            )
        if is_child_payload(payload):
            extraction = "用 ag-peek outline/symbol、rg 或简短的 python3 命令提取所需片段或统计摘要。"
        else:
            extraction = f"用定向 rg 或 ag-peek 提取所需片段。{RESEARCH_ROUTING}"
        reason = (
            f"`{os.path.basename(path)}` 大小为 {size / 1024:.1f} KB{line_count}。{guidance}{extraction}"
            "确需全文时，可设置 CODEX_READ_GUARD=off，或由用户明确要求“全文读取”。"
        )
        return {"decision": "deny", "reason": reason}
    except MalformedToolPayload:
        return guard_payload_error("codex-read-guard", environ=source)
    except Exception:
        return guard_payload_error("codex-read-guard", environ=source, internal=True)


def main():
    try:
        payload = json.load(sys.stdin)
    except (ValueError, RecursionError):
        decision = guard_payload_error("codex-read-guard")
    except Exception:
        decision = guard_payload_error("codex-read-guard", internal=True)
    else:
        decision = evaluate_read_guard(payload)
    print(json.dumps(decision))
    return 0
