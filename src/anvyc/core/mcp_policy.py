"""Claude Code 가 등록된 MCP 서버를 차단·허용·승인 대기 중 어느 것으로 보는지 판정한다.

파일은 읽지 않는다. 입력은 남의 설정 파일에서 온 값이라 어떤 모양이어도 예외를 내지 않는다.
틀렸을 때 가장 나쁜 것은 켜진 서버를 차단됨으로 숨기는 것이므로, 애매하면 막지 않는 쪽을 고른다.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from anvyc.core.mcp_model import State

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_DEFAULT_PORTS = {"http": "80", "ws": "80", "https": "443", "wss": "443"}


@dataclass(frozen=True)
class ServerRef:
    """판정에 쓰는 등록 원문. 저장하거나 출력하지 않는다."""

    # mcp_model.printable 로 바꾸기 전 이름이어야 정책의 serverName 과 맞는다
    name: str
    transport: str
    command_line: tuple[str, ...] | None
    url: str | None


@dataclass(frozen=True)
class AccessLists:
    """합친 차단·허용 목록. allowed 가 None 이면 허용 목록이 없다."""

    denied: tuple[Mapping[str, object], ...]
    allowed: tuple[Mapping[str, object], ...] | None


@dataclass(frozen=True)
class McpjsonApproval:
    """`.mcp.json` 서버의 승인 기록."""

    enabled: frozenset[str]
    disabled: frozenset[str]
    enable_all: bool


def _entry(item: object) -> tuple[str, object] | None:
    """올바른 정책 항목이면 (키, 값)."""
    if not isinstance(item, Mapping) or len(item) != 1:
        return None
    key, value = next(iter(item.items()))
    if key == "serverName":
        valid = isinstance(value, str) and value != ""
    elif key == "serverCommand":
        valid = (
            isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value)
        )
    elif key == "serverUrl":
        valid = isinstance(value, str)
    else:
        return None
    return (key, value) if valid else None


def _entries(source: object, key: str) -> list[Mapping[str, object]] | None:
    """파일 하나의 목록. 없는 것으로 볼 때는 None."""
    if not isinstance(source, Mapping):
        return None
    raw = source.get(key)
    if not isinstance(raw, list):
        return None
    valid = [item for item in raw if _entry(item) is not None]
    # 원래 빈 목록은 전부 막지만, 항목이 모두 잘못된 목록은 막을 근거가 없다
    return None if raw and not valid else valid


def merge_access_lists(
    *,
    managed: Mapping[str, object] | None,
    user: Sequence[Mapping[str, object]],
    project: Sequence[Mapping[str, object]] = (),
) -> AccessLists:
    """설정 파일들의 목록을 합친다. 프로젝트 설정의 차단 목록은 세지 않는다."""
    denied = [
        item
        for source in (managed, *user)
        for item in _entries(source, "deniedMcpServers") or ()
    ]
    allow_sources: tuple[object, ...] = (managed, *user, *project)
    if isinstance(managed, Mapping) and managed.get("allowManagedMcpServersOnly") is True:
        allow_sources = (managed,)
    found = [_entries(source, "allowedMcpServers") for source in allow_sources]
    present = [items for items in found if items is not None]
    allowed = tuple(item for items in present for item in items) if present else None
    return AccessLists(tuple(denied), allowed)


def expand_vars(text: str, environ: Mapping[str, str]) -> str:
    """`${VAR}`·`${VAR:-기본값}` 을 편다. 값도 기본값도 없으면 그대로 둔다."""

    def replace(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in environ:
            return environ[name]
        return match.group(0) if default is None else default

    return _VAR.sub(replace, text)


def _wildcard(pattern: str, text: str) -> bool:
    """`*` 만 와일드카드인 일치. 정규식은 별표가 많으면 되돌아가기가 폭발해 쓰지 않는다."""
    first, *rest = pattern.split("*")
    if not rest:
        return text == first
    *middle, last = rest
    end = len(text) - len(last)
    if end < len(first) or not text.startswith(first) or not text.endswith(last):
        return False
    position = len(first)
    for piece in middle:
        found = text.find(piece, position, end)
        if found < 0:
            return False
        position = found + len(piece)
    return True


def _split_pattern(pattern: str) -> tuple[str, str, str | None, str] | None:
    """(스킴, 호스트, 포트, 경로). 포트를 안 적었으면 None, 경로가 없으면 빈 문자열."""
    scheme, separator, rest = pattern.partition("://")
    if not separator:
        return None
    cut = next((i for i, c in enumerate(rest) if c in "/?#"), len(rest))
    authority, path = rest[:cut], rest[cut:]
    port: str | None = None
    head, colon, tail = authority.rpartition(":")
    # `[::1]` 안의 콜론은 포트 구분자가 아니다
    if colon and "]" not in tail:
        authority, port = head, tail
    if path.startswith("?"):
        path = "/" + path
    return scheme, authority.removeprefix("[").removesuffix("]"), port, path


def url_matches(pattern: str, url: str) -> bool:
    """`serverUrl` 패턴이 URL 에 맞는지 본다. 해석할 수 없으면 False."""
    parts = _split_pattern(pattern)
    if parts is None:
        return False
    scheme, host, port, path = parts
    try:
        target = urlsplit(url)
        target_port = target.port
    except ValueError:
        return False
    target_host = target.hostname
    if target_host is None:
        return False
    if not _wildcard(scheme.lower(), target.scheme):
        return False
    if not _wildcard(host.lower().removesuffix("."), target_host.removesuffix(".")):
        return False

    default_port = _DEFAULT_PORTS.get(target.scheme)
    effective_port = default_port if target_port is None else str(target_port)
    if port is not None:
        if not _wildcard(port, effective_port or ""):
            return False
    elif "*" not in host and target_port is not None and effective_port != default_port:
        return False

    if not path:
        return True
    target_path = target.path or "/"
    if target.query:
        target_path += "?" + target.query
    return _wildcard(path, target_path)


def _matches(server: ServerRef, kind: str, value: object, environ: Mapping[str, str]) -> bool:
    if kind == "serverName":
        return value == server.name
    if kind == "serverCommand":
        if server.transport != "stdio" or server.command_line is None:
            return False
        if not isinstance(value, list):
            return False
        wanted = [expand_vars(str(v), environ) for v in value]
        return wanted == [expand_vars(v, environ) for v in server.command_line]
    if server.transport == "stdio" or server.url is None:
        return False
    return url_matches(expand_vars(str(value), environ), expand_vars(server.url, environ))


def _allowed(
    server: ServerRef, entries: list[tuple[str, object]], environ: Mapping[str, str]
) -> bool:
    values: tuple[str, ...]
    if server.transport == "stdio":
        required, values = "serverCommand", server.command_line or ()
    else:
        required, values = "serverUrl", () if server.url is None else (server.url,)
    if all(kind != required for kind, _ in entries):
        required, values = "serverName", ()
    if any(
        kind == required and _matches(server, kind, value, environ) for kind, value in entries
    ):
        return True
    # 여기의 환경변수는 Claude 세션의 것과 다를 수 있어(settings 의 env 등), 못 편 값으로는 막지 않는다
    if required != "serverName":
        for kind, value in entries:
            if kind == required:
                items = value if isinstance(value, list) else [value]
                values += tuple(str(item) for item in items)
    return any(_VAR.search(expand_vars(v, environ)) for v in values)


def blocked_reasons(
    server: ServerRef,
    lists: AccessLists,
    *,
    environ: Mapping[str, str],
    skip_allowlist: bool = False,
) -> tuple[str, ...]:
    """차단 사유를 글자 순서로 돌려준다. 비어 있으면 차단되지 않는다."""
    reasons: set[str] = set()
    for item in lists.denied:
        entry = _entry(item)
        if entry is not None and _matches(server, *entry, environ):
            reasons.add("deny:" + entry[0].removeprefix("server").lower())
    if not skip_allowlist and lists.allowed is not None:
        entries = [entry for item in lists.allowed if (entry := _entry(item)) is not None]
        if not _allowed(server, entries, environ):
            reasons.add("allowlist")
    return tuple(sorted(reasons))


def _names(source: Mapping[str, object], key: str) -> set[str]:
    value = source.get(key)
    if not isinstance(value, list):
        return set()
    return {v for v in value if isinstance(v, str)}


def merge_approvals(*sources: Mapping[str, object]) -> McpjsonApproval:
    """설정 파일들의 `.mcp.json` 승인 기록을 합친다."""
    enabled: set[str] = set()
    disabled: set[str] = set()
    enable_all = False
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        enabled |= _names(source, "enabledMcpjsonServers")
        disabled |= _names(source, "disabledMcpjsonServers")
        enable_all = enable_all or source.get("enableAllProjectMcpServers") is True
    return McpjsonApproval(frozenset(enabled), frozenset(disabled), enable_all)


def claude_state(
    *,
    scope: str,
    name: str,
    reasons: tuple[str, ...],
    approval: McpjsonApproval | None = None,
    project_disabled: frozenset[str] = frozenset(),
) -> State:
    """설계 §5.4 의 Claude 판정. 위에서부터 처음 맞는 것을 쓴다."""
    if reasons:
        return State.BLOCKED
    if scope == "project":
        if approval is None:
            return State.PENDING
        if name in approval.disabled:
            return State.REJECTED
        if approval.enable_all or name in approval.enabled:
            return State.ACTIVE
        return State.PENDING
    if scope == "local" and name in project_disabled:
        return State.DISABLED
    return State.ACTIVE
