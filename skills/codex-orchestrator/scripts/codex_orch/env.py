from __future__ import annotations

import errno
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path


_PRESERVED_KEYS = frozenset("""
    PATH HOME USER LOGNAME SHELL TERM COLORTERM TMPDIR TEMP TMP LANG TZ PWD
    SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE
    AWS_CA_BUNDLE GIT_SSL_CAINFO GRPC_DEFAULT_SSL_ROOTS_FILE_PATH NODE_EXTRA_CA_CERTS PIP_CERT npm_config_cafile
    HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy
    GIT_CEILING_DIRECTORIES GIT_TERMINAL_PROMPT
    CONDA_PREFIX CONDA_DEFAULT_ENV CONDA_EXE VIRTUAL_ENV
    CUDA_VISIBLE_DEVICES PPU_VISIBLE_DEVICES OMP_NUM_THREADS OPENBLAS_NUM_THREADS MKL_NUM_THREADS
    HF_HOME TORCH_HOME
    OPENAI_API_KEY OPENAI_BASE_URL OPENAI_ORG_ID OPENAI_PROJECT OPENAI_API_BASE
""".split())
_PRESERVED_PREFIXES = ("LC_", "XDG_", "PYTHON", "CODEX_", "TEST_CODEX_")

_ARG_SPACE = r"(?:[ \t]|\\\r?\n)"
_ARG_SEPARATOR = rf"(?:{_ARG_SPACE}*={_ARG_SPACE}*|{_ARG_SPACE}+)"
_ESCAPED_QUOTE = r"""(?P<quote>\\["'])(?:(?!(?P=quote))[^\r\n])*(?P=quote)"""
_CREDENTIAL_WORD = rf"""(?:{_ESCAPED_QUOTE} | "(?:\\[\s\S]|[^"\\])*" | '[^']*' |
    \\(?:\r\n|[\s\S]) | [^\s"'\\;&|<>])+"""
_CREDENTIAL_VALUE = rf"""(?:{_CREDENTIAL_WORD}(?:"[^\r\n]*|'[^\r\n]*)?|"[^\r\n]*|'[^\r\n]*)"""
_SENSITIVE_FLAG = re.compile(
    rf"""(?P<prefix>(?<![\w-])--(?:token|api-key|apikey|password|passwd|secret|(?P<auth>auth)|bearer)
        ["']?{_ARG_SEPARATOR})(?P<value>
        (?(auth)(?:(?P<scheme_quote>["']?)(?:Basic|Bearer)(?P=scheme_quote){_ARG_SPACE}+(?!--))?)
        {_CREDENTIAL_VALUE})""",
    re.IGNORECASE | re.VERBOSE,
)

_REDACTED = "[REDACTED]"
# Match shell word fragments, including adjacent quoted segments and escaped whitespace.
_WORD = r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*"| '[^'\r\n]*' | \\[^\r\n] | [^\s"'\\;&|<>])+"""
_VALUE = rf"""(?:{_WORD}(?:"[^\r\n]*|'[^\r\n]*)?|"[^\r\n]*|'[^\r\n]*)"""
_CURL_CREDENTIAL = re.compile(
    rf"""(?<![\w-])(?P<prefix>(?P<flag_quote>\\?["'])?(?:
        --(?:proxy-)?user(?:(?P=flag_quote))?{_ARG_SEPARATOR}
        |(?P<short>-[uU])(?P<separator>(?:(?P=flag_quote))?{_ARG_SEPARATOR})?
    ))(?P<value>{_CREDENTIAL_VALUE})""", re.VERBOSE,
)
_COMMAND_TOKEN = re.compile(
    rf"{_ARG_SPACE}+|(?P<boundary>&&|\|\||[;|\n])|(?P<word>{_CREDENTIAL_VALUE})", re.VERBOSE,
)
_HEADER = re.compile(
    rf"""(?P<prefix>(?<![\w-])(?:--header["']?{_ARG_SEPARATOR}|-H(?:["']?{_ARG_SEPARATOR})?))
        (?P<value>{_CREDENTIAL_VALUE})""", re.VERBOSE,
)
_SENSITIVE_HEADER_NAME = (
    r"(?:authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth(?:-[\w-]+)?|x-[\w-]*token)"
)
_SENSITIVE_HEADER = re.compile(rf"""^[\s"'\\$]*{_SENSITIVE_HEADER_NAME}[\s"'\\]*:""", re.I)
_FOLDED_AUTH_SCHEME = r"(?:(?:Basic|Bearer)[ \t]*\r?\n[ \t]+)?"
_RAW_SENSITIVE_HEADER = re.compile(
    rf"(?<![\w-])(?P<prefix>{_SENSITIVE_HEADER_NAME}[ \t]*:)[ \t]*(?:\r?\n[ \t]+)?"
    rf"{_FOLDED_AUTH_SCHEME}[^\r\n]*", re.I,
)
_UNQUOTED_HEADER_TAIL = re.compile(rf"[ \t]*{_FOLDED_AUTH_SCHEME}[^;|&<>\r\n]*", re.I)
_ASSIGNMENT = re.compile(
    rf"""(?<![\w-])(?:(?P<double>")|(?P<single>'))?(?P<key>[A-Za-z_][A-Za-z0-9_]*)=
        (?(double)(?:\\[^\r\n]|[^"\\\r\n])*"|(?(single)[^'\r\n]*'|{_VALUE}))""", re.VERBOSE,
)
_SENSITIVE_KEY = re.compile(r"token|secret|password|passwd|api_?key|auth|cookie|credential", re.I)
_PACKET_CREDENTIAL_KEY = re.compile(
    r"(?:^|_)(?:token|secret|secret_access_key|password|passwd|auth|authorization|cookie|credentials?)$", re.I,
)

_URL_CREDENTIALS = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_SECRET_RULES = (
    ("CSRF token assignment",
     r"""(?i:(?<![\w-])(?:["']?x-antigravity-csrf-token["']?[ \t]*:|"""
     r"""["']?ANTIGRAVITY_CSRF_TOKEN["']?[ \t]*[:=])[ \t]*"""
     r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'[^'\r\n]*'|[^\s,;}]+))"""),
    ("Authorization/API-Key header",
     rf"(?i:(?<![\w-]){_SENSITIVE_HEADER_NAME}[ \t]*:\s*{_FOLDED_AUTH_SCHEME}[^\r\n]+)"),
    ("Bearer token", r"(?i:Bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
    ("GitHub token", r"gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+"),
    ("OpenAI-style key", r"sk-[A-Za-z0-9_-]{12,}"),
    ("Linear API key", r"lin_api_[A-Za-z0-9_-]+"),
    ("Google API key", r"AIza[0-9A-Za-z_-]{20,}"),
    ("Slack token", r"xox[baprs]-[0-9A-Za-z-]+"),
    ("AWS access key", r"AKIA[0-9A-Z]{16}"),
)
_SECRET = re.compile("|".join(f"({pattern})" for _, pattern in _SECRET_RULES))
_SK_PROSE = re.compile(r"sk-[a-z]+(?:-[a-z]+)+")
_SK_PROVIDER_PREFIXES = ("sk-proj-", "sk-svcacct-", "sk-admin-", "sk-live-", "sk-test-", "sk-ant-")


def plugin_data_dir(
    environ: Mapping[str, str] | None = None, *, fallback_subdir: str = "plugin-data",
) -> Path:
    env = os.environ if environ is None else environ
    override = env.get("CODEX_ORCH_PLUGIN_DATA", "").strip()
    if override:
        return Path(override).expanduser()
    plugin_data = env.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        candidate = Path(plugin_data).expanduser()
        if candidate.name == "codex-orchestrator":
            return candidate
    app_data = env.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        return Path(app_data).expanduser() / "plugin_data" / "codex-orchestrator"
    explicit_home = env.get("HOME", "").strip()
    home = Path.home() if environ is None else (Path(explicit_home).expanduser() if explicit_home else None)
    if home is not None:
        antigravity = home / ".gemini" / "antigravity"
        if antigravity.is_dir():
            return antigravity / "plugin_data" / "codex-orchestrator"
    return Path("/tmp/codex-orchestrator") / fallback_subdir


def ensure_private_dir(path: str | Path) -> Path:
    directory = Path(path)
    if directory.is_symlink():
        raise PermissionError(f"Artifact directory must not be a symlink: {directory}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise PermissionError(f"Artifact directory must not be a symlink: {directory}")
    try:
        directory.chmod(0o700)
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
    if os.name == "posix":
        st = directory.stat()
        if st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise PermissionError(f"Artifact directory must be owned by the current user and private: {directory}")
    return directory


def build_child_env(
    base_env: Mapping[str, str] | None = None, *, inherit_all: bool = False
) -> dict[str, str]:
    source = os.environ if base_env is None or (inherit_all and not base_env) else base_env
    return {
        key: value
        for key, value in source.items()
        if not key.startswith("ANTIGRAVITY_")
        and (inherit_all or key in _PRESERVED_KEYS or key.startswith(_PRESERVED_PREFIXES))
    }


def _mask_headers(text):
    parts = []
    previous = 0
    for match in _HEADER.finditer(text):
        if match.start() < previous:
            continue
        value = match["value"]
        if _SENSITIVE_HEADER.match(value):
            end = match.end()
            if not value.startswith(('"', "'", "\\'", '\\"', "$'", '$"')):
                end = _UNQUOTED_HEADER_TAIL.match(text, end).end()
            parts.extend((text[previous:match.start()], match["prefix"], _REDACTED))
            previous = end
    parts.append(text[previous:])
    return "".join(parts)


def _mask_assignment(match):
    if not _SENSITIVE_KEY.search(match["key"]):
        return match[0]
    quote = match["double"] or match["single"] or ""
    return f"{quote}{match['key']}={_REDACTED}{quote}"


def _mask_curl_segment(text, words, offset):
    command_start = None
    name = ""
    for word in words:
        candidate = word[0].strip("\"'").rsplit("/", 1)[-1]
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", word[0]) or candidate in ("command", "env", "exec", "sudo"):
            continue
        command_start, name = word.start(), candidate
        break
    invokes_curl = name.lower() in ("curl", "curl.exe")

    def mask(match):
        value = match["value"]
        separator = match["separator"]
        if (not match["short"] or invokes_curl or ":" in value
                or separator and "=" in separator
                or not separator and value.startswith(('"', "'", '\\"', "\\'"))):
            return match["prefix"] + _REDACTED
        return match[0]

    if name in ("bash", "dash", "ksh", "sh", "zsh"):
        # A shell's -c argument has its own command boundaries.
        for option, script in zip(words, words[1:]):
            if option.start() > command_start and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", option[0]):
                value = script[0]
                if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                    start, end = script.start() - offset + 1, script.end() - offset - 1
                    return (_CURL_CREDENTIAL.sub(mask, text[:start])
                            + _mask_curl_credentials(text[start:end])
                            + _CURL_CREDENTIAL.sub(mask, text[end:]))
                break
    return _CURL_CREDENTIAL.sub(mask, text)


def _mask_curl_credentials(text):
    if not any(flag in text for flag in ("--proxy-user", "-u", "-U")):
        return text
    parts = []
    start = 0
    words = []
    for token in _COMMAND_TOKEN.finditer(text):
        if token["boundary"]:
            parts.extend((_mask_curl_segment(text[start:token.start()], words, start), token[0]))
            start = token.end()
            words.clear()
        elif token["word"]:
            words.append(token)
    parts.append(_mask_curl_segment(text[start:], words, start))
    return "".join(parts)


def _redact_cli_flags(text: str) -> str:
    if "--" not in text:
        return text
    spans = [match.span("value") for match in _SENSITIVE_FLAG.finditer(text)]
    if not spans:
        return text
    # Match both on the original text. Either substitution can hide the other's
    # prefix, as in "--bearer <value>" or "--auth Bearer <value>".
    spans.extend(match.span() for match in _SECRET.finditer(text))
    return _redact_spans(text, spans)


def _redact_credentials(text: str) -> str:
    return _SECRET.sub("[REDACTED]", _URL_CREDENTIALS.sub("://[REDACTED]@", text))


def redact_secrets(text: str, *, mask_cli_args: bool = True) -> str:
    if mask_cli_args:
        text = _mask_curl_credentials(text)
        text = _mask_headers(text)
        text = _redact_cli_flags(text)
        if "=" in text:
            text = _ASSIGNMENT.sub(_mask_assignment, text)
    # Preserve diagnostic header names while withholding the entire value,
    # including multiword schemes and cookie attributes.
    parts = []
    start = 0
    for header in _RAW_SENSITIVE_HEADER.finditer(text):
        prefix = header["prefix"] + " "
        if prefix.lower().startswith("x-antigravity-csrf-token"):
            prefix = ""  # The CSRF assignment rule suppresses the entire field.
        parts.extend((_redact_credentials(text[start:header.start()]), prefix + _REDACTED))
        start = header.end()
    parts.append(_redact_credentials(text[start:]))
    return "".join(parts)


def secret_pattern_offsets(text: str) -> Iterator[int]:
    """Yield only the starting offsets of credential patterns, without exposing their values."""
    for pattern in (_SECRET, _URL_CREDENTIALS, _SENSITIVE_FLAG):
        for match in pattern.finditer(text):
            yield match.start()


def _packet_secret_matches(text: str) -> Iterator[tuple[re.Match[str], str]]:
    for assignment in _ASSIGNMENT.finditer(text):
        key = assignment["key"].upper()
        if key.endswith(("API_KEY", "APIKEY")):
            yield assignment, "API key assignment"
        elif key != "ANTIGRAVITY_CSRF_TOKEN" and _PACKET_CREDENTIAL_KEY.search(key):
            yield assignment, "Credential assignment"
    for flag in _SENSITIVE_FLAG.finditer(text):
        yield flag, "CLI credential flag"
    for flag in _CURL_CREDENTIAL.finditer(text):
        if ":" in flag["value"]:
            yield flag, "CLI credential flag"
    position = 0
    while match := _SECRET.search(text, position):
        rule = _SECRET_RULES[match.lastindex - 1][0]
        start = match.start()
        candidate = match[0]
        if (rule == "OpenAI-style key" and start > 0
                and text[start - 1].isascii() and text[start - 1].isalnum()
                and _SK_PROSE.fullmatch(candidate) and not candidate.startswith(_SK_PROVIDER_PREFIXES)):
            # A second credential can start inside the skipped candidate.
            position = start + 1
            continue
        yield match, rule
        position = match.end()


def packet_secret_findings(text: str) -> list[tuple[int, str]]:
    """Return sorted credential locations and rule names for a handoff packet."""
    findings = [(match.start(), rule) for match, rule in _packet_secret_matches(text)]
    findings.extend((match.start(), "URL credentials") for match in _URL_CREDENTIALS.finditer(text))
    return sorted(findings)


def redact_packet_secrets(text: str) -> str:
    """Redact packet findings while preserving permitted identifiers and URL delimiters."""
    spans = [match.span("value") if match.re in (_SENSITIVE_FLAG, _CURL_CREDENTIAL) else match.span()
             for match, _ in _packet_secret_matches(text)]
    return _redact_spans(text, spans)


def _redact_spans(text: str, spans: list[tuple[int, int]]) -> str:
    spans.extend((match.start() + 3, match.end() - 1) for match in _URL_CREDENTIALS.finditer(text))
    parts = []
    end = 0
    for start, stop in sorted(spans):
        if start >= end:
            parts.extend((text[end:start], "[REDACTED]"))
        end = max(end, stop)
    parts.append(text[end:])
    return "".join(parts)
