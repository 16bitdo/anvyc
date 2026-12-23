"""MCP 등록 원본에서 비밀 없는 사실을 뽑는다.

env 값·args 원문·헤더 값·URL 경로는 판정과 해시에만 쓰고 결과에 남기지 않는다.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from anvyc.core.mcp_model import LaunchFacts, ScriptInfo, printable
from anvyc.core.mcp_projects import is_protected_path

VANTA_RE = re.compile(r"(?<![a-z])vanta(?![a-z])", re.IGNORECASE)
ARGS_OP_CALL_RE = re.compile(r"\bop[ \t]+(?:run|read|inject|item|signin)\b")
SCRIPT_OP_CALL_RE = re.compile(r"\bop[ \t]+(?:read|run|inject|item|signin|whoami)\b")
SIMPLE_COMMAND_RE = re.compile(r"[\w./~@+-]+")
INTERPRETERS = frozenset({"bash", "sh", "zsh", "python", "python3", "node"})

_SCRIPT_TEXT_LIMIT = 1024 * 1024
_BINARY_PROBE = 4096


def is_vanta(text: str) -> bool:
    return VANTA_RE.search(text) is not None


def salted_hash(salt: str, value: object) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    # 짝 없는 서로게이트가 든 JSON 에도 멈추지 않는다
    return hmac.new(
        salt.encode(), text.encode("utf-8", "surrogatepass"), hashlib.sha256
    ).hexdigest()


def expand_home(path: str, home: Path) -> Path:
    if path == "~":
        return home
    if path.startswith("~/"):
        return home / path[2:].lstrip("/")
    return Path(path)


def _is_path(text: str) -> bool:
    return text == "~" or text.startswith(("/", "~/"))


def inspect_script(command: str, args: Sequence[str], home: Path) -> ScriptInfo | None:
    """실행 스크립트의 내용 해시와 op 호출 수. 볼 파일이 없으면 None."""
    if command.rsplit("/", 1)[-1] in INTERPRETERS and args and _is_path(args[0]):
        target = args[0]
    elif _is_path(command):
        target = command
    else:
        return None
    path = expand_home(target, home)
    if is_protected_path(str(path), home):
        return ScriptInfo("skipped")
    try:
        # 일반 파일이 아니면 열지 않는다. FIFO 는 여는 것만으로 멈춘다
        if not stat.S_ISREG(path.stat().st_mode):
            return ScriptInfo("unreadable")
        with path.open("rb") as handle:
            data = handle.read(_SCRIPT_TEXT_LIMIT + 1)
            digest = hashlib.sha256(data)
            large = len(data) > _SCRIPT_TEXT_LIMIT
            if large:
                while chunk := handle.read(_SCRIPT_TEXT_LIMIT):
                    digest.update(chunk)
    except (FileNotFoundError, NotADirectoryError):
        return ScriptInfo("missing")
    except (OSError, ValueError):  # ValueError: 경로에 NUL 문자
        return ScriptInfo("unreadable")
    op_calls: int | None = None
    if not large and b"\0" not in data[:_BINARY_PROBE]:
        op_calls = len(SCRIPT_OP_CALL_RE.findall(data.decode("utf-8", "replace")))
    return ScriptInfo("ok", digest.hexdigest(), op_calls)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _transport(declared: object, command: str | None) -> str:
    if isinstance(declared, str):
        if declared == "streamable-http":
            return "http"
        return declared if declared in ("stdio", "http", "sse") else "unknown"
    return "stdio" if command is not None else "http"


def _url_host(url: str | None) -> str | None:
    if url is None:
        return None
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _shown(names: Iterable[str]) -> tuple[str, ...]:
    """결과에 담는 이름. 남이 만든 설정의 글자가 화면·저장 파일로 그대로 가지 않게 한다."""
    return tuple(sorted({printable(n) for n in names}))


def _header_keys(raw: Mapping[str, object]) -> tuple[str, ...]:
    keys: set[str] = set()
    for field in ("headers", "http_headers", "env_http_headers"):
        table = raw.get(field)
        if isinstance(table, Mapping):
            keys.update(str(k) for k in table)
    bearer = _text(raw.get("bearer_token_env_var"))
    if bearer is not None:
        keys.add(bearer)
    return _shown(keys)


def _env_var_names(raw: Mapping[str, object]) -> list[str]:
    """Codex `env_vars` 가 넘겨받는 변수 이름의 원문."""
    declared = raw.get("env_vars")
    if not isinstance(declared, list):
        return []
    names = (_text(i.get("name") if isinstance(i, Mapping) else i) for i in declared)
    return [name for name in names if name is not None]


def server_facts(
    name: str, raw: Mapping[str, object], *, salt: str, home: Path
) -> LaunchFacts | None:
    """등록 원본 하나를 사실로 바꾼다. 등록으로 볼 수 없는 모양이면 None."""
    if not isinstance(raw, Mapping):
        return None
    command = _text(raw.get("command"))
    url = _text(raw.get("url"))
    raw_args = raw.get("args")
    raw_env = raw.get("env")
    if command is None and url is None:
        return None
    if raw_args is not None and not isinstance(raw_args, list):
        return None
    if raw_env is not None and not isinstance(raw_env, Mapping):
        return None
    args = [str(a) for a in raw_args or []]
    env = {str(k): str(v) for k, v in (raw_env or {}).items()}

    transport = _transport(raw.get("type"), command)
    url_host = _url_host(url)
    env_op_refs = sum(v.startswith("op://") for v in env.values())
    args_op_refs = sum("op://" in a for a in args)
    args_op_call = ARGS_OP_CALL_RE.search(" ".join(args)) is not None
    args_hash = salted_hash(salt, args)

    shown_command: str | None = None
    command_hash: str | None = None
    script: ScriptInfo | None = None
    if command is not None:
        if SIMPLE_COMMAND_RE.fullmatch(command):
            shown_command = command
        else:
            command_hash = salted_hash(salt, command)
        script = inspect_script(command, args, home)

    op_dependent = (
        (command is not None and command.rsplit("/", 1)[-1] == "op")
        or env_op_refs > 0
        or args_op_refs > 0
        or args_op_call
        or (script is not None and (script.op_calls or 0) > 0)
    )
    # 판정과 launch_fp 는 원문으로 한다. 바꾼 글자는 `\x1bvanta` 처럼 단어 경계를 바꾼다
    env_vars = _env_var_names(raw)
    judged = (name, command or "", *args, *env, *env_vars, url_host or "")
    launch = [
        shown_command or command_hash,
        args_hash,
        transport,
        url_host,
        None if script is None else asdict(script),
    ]
    return LaunchFacts(
        transport=transport,
        command=shown_command,
        command_hash=command_hash,
        args_hash=args_hash,
        n_args=len(args),
        args_op_refs=args_op_refs,
        args_op_call=args_op_call,
        env_keys=_shown(env),
        env_op_refs=env_op_refs,
        env_passthrough=_shown(env_vars),
        header_keys=_header_keys(raw),
        url_host=None if url_host is None else printable(url_host),
        script=script,
        op_dependent=op_dependent,
        vanta_related=any(is_vanta(t) for t in judged),
        launch_fp=hashlib.sha256(json.dumps(launch, sort_keys=True).encode()).hexdigest(),
    )
