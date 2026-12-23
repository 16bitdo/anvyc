"""MCP 등록의 공통 모델 — 비밀 값 없이 해시·키 이름·개수만 담는다."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from enum import StrEnum
from typing import cast


class State(StrEnum):
    """등록이 지금 켜져 있는지에 대한 판정."""

    ACTIVE = "active"
    PENDING = "pending"
    UNKNOWN = "unknown"
    BLOCKED = "blocked"
    DISABLED = "disabled"
    REJECTED = "rejected"
    UNREADABLE = "unreadable"


OFF_STATES: frozenset[State] = frozenset({State.BLOCKED, State.DISABLED, State.REJECTED})

_SCRIPT_STATUSES = ("ok", "missing", "unreadable", "skipped")


def state_rank(s: State) -> int | None:
    """켜진 정도. 읽지 못한 상태는 비교 대상이 아니다."""
    if s in OFF_STATES:
        return 0
    if s in (State.PENDING, State.UNKNOWN):
        return 1
    if s is State.ACTIVE:
        return 2
    return None


def printable(text: str) -> str:
    """터미널에서 줄을 지우거나 가리는 글자를 escape 표기로 바꾼다."""
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text
    )


def make_entry_id(
    client: str, profile: str, scope: str, project_key: str | None, name: str
) -> str:
    return f"{client}:{profile}:{scope}:{project_key or '-'}:{name}"


@dataclass(frozen=True)
class ScriptInfo:
    """실행 스크립트 조사 결과. status 는 ok·missing·unreadable·skipped."""

    status: str
    sha256: str | None = None
    op_calls: int | None = None


@dataclass(frozen=True)
class LaunchFacts:
    """등록 하나의 실행 방식."""

    transport: str
    command: str | None
    command_hash: str | None
    args_hash: str
    n_args: int
    args_op_refs: int
    args_op_call: bool
    env_keys: tuple[str, ...]
    env_op_refs: int
    env_passthrough: tuple[str, ...]
    header_keys: tuple[str, ...]
    url_host: str | None
    script: ScriptInfo | None
    op_dependent: bool
    vanta_related: bool
    launch_fp: str


@dataclass(frozen=True)
class McpEntry:
    """클라이언트·프로필·범위에 놓인 등록 하나."""

    entry_id: str
    client: str
    profile: str
    scope: str
    project_key: str | None
    project_paths: tuple[str, ...]
    name: str
    transport: str
    command: str | None
    command_hash: str | None
    args_hash: str
    n_args: int
    args_op_refs: int
    args_op_call: bool
    env_keys: tuple[str, ...]
    env_op_refs: int
    env_passthrough: tuple[str, ...]
    header_keys: tuple[str, ...]
    url_host: str | None
    script: ScriptInfo | None
    op_dependent: bool
    vanta_related: bool
    state: State
    blocked_by: tuple[str, ...]
    disabled_in: tuple[str, ...]
    launch_fps: tuple[str, ...]
    source: str

    @classmethod
    def from_facts(
        cls,
        *,
        client: str,
        profile: str,
        scope: str,
        project_key: str | None,
        project_path: str | None,
        name: str,
        facts: LaunchFacts,
        state: State,
        blocked_by: tuple[str, ...] = (),
        disabled_in: tuple[str, ...] = (),
        source: str,
    ) -> McpEntry:
        shown = printable(name)
        return cls(
            entry_id=make_entry_id(client, profile, scope, project_key, shown),
            client=client,
            profile=profile,
            scope=scope,
            project_key=project_key,
            project_paths=(project_path,) if project_path else (),
            name=shown,
            transport=facts.transport,
            command=facts.command,
            command_hash=facts.command_hash,
            args_hash=facts.args_hash,
            n_args=facts.n_args,
            args_op_refs=facts.args_op_refs,
            args_op_call=facts.args_op_call,
            env_keys=facts.env_keys,
            env_op_refs=facts.env_op_refs,
            env_passthrough=facts.env_passthrough,
            header_keys=facts.header_keys,
            url_host=facts.url_host,
            script=facts.script,
            op_dependent=facts.op_dependent,
            vanta_related=facts.vanta_related,
            state=state,
            blocked_by=blocked_by,
            disabled_in=disabled_in,
            launch_fps=(facts.launch_fp,),
            source=source,
        )

    def to_dict(self) -> dict[str, object]:
        """저장용 매핑. entry_id 는 저장 쪽의 키라서 뺀다."""
        data: dict[str, object] = {}
        for field in fields(self):
            if field.name in ("entry_id", "project_key", "project_paths"):
                continue
            value = getattr(self, field.name)
            data[field.name] = list(value) if isinstance(value, tuple) else value
        data["state"] = self.state.value
        script = self.script
        data["script"] = None if script is None else {
            "status": script.status,
            "sha256": script.sha256,
            "op_calls": script.op_calls,
        }
        data["project"] = None
        if self.project_key is not None or self.project_paths:
            data["project"] = {"key": self.project_key, "paths": list(self.project_paths)}
        return data

    @classmethod
    def from_dict(cls, entry_id: str, data: Mapping[str, object]) -> McpEntry:
        """저장된 매핑을 되살린다. 형식이 다르면 ValueError."""
        if not isinstance(data, Mapping):
            raise ValueError("등록 항목이 매핑이 아니다")
        project = _get(data, "project")
        project_key: str | None = None
        project_paths: tuple[str, ...] = ()
        if project is not None:
            if not isinstance(project, Mapping):
                raise ValueError("project: 매핑이 아니다")
            project_key = _opt_str(project, "key")
            project_paths = _str_tuple(project, "paths")
        return cls(
            entry_id=entry_id,
            client=_str(data, "client"),
            profile=_str(data, "profile"),
            scope=_str(data, "scope"),
            project_key=project_key,
            project_paths=project_paths,
            name=_str(data, "name"),
            transport=_str(data, "transport"),
            command=_opt_str(data, "command"),
            command_hash=_opt_str(data, "command_hash"),
            args_hash=_str(data, "args_hash"),
            n_args=_int(data, "n_args"),
            args_op_refs=_int(data, "args_op_refs"),
            args_op_call=_bool(data, "args_op_call"),
            env_keys=_str_tuple(data, "env_keys"),
            env_op_refs=_int(data, "env_op_refs"),
            env_passthrough=_str_tuple(data, "env_passthrough"),
            header_keys=_str_tuple(data, "header_keys"),
            url_host=_opt_str(data, "url_host"),
            script=_script(data),
            op_dependent=_bool(data, "op_dependent"),
            vanta_related=_bool(data, "vanta_related"),
            state=State(_str(data, "state")),
            blocked_by=_str_tuple(data, "blocked_by"),
            disabled_in=_str_tuple(data, "disabled_in"),
            launch_fps=_str_tuple(data, "launch_fps"),
            source=_str(data, "source"),
        )


def _get(data: Mapping[str, object], key: str) -> object:
    if key not in data:
        raise ValueError(f"{key}: 값이 없다")
    return data[key]


def _str(data: Mapping[str, object], key: str) -> str:
    value = _get(data, key)
    if not isinstance(value, str):
        raise ValueError(f"{key}: 문자열이 아니다")
    return value


def _opt_str(data: Mapping[str, object], key: str) -> str | None:
    return None if _get(data, key) is None else _str(data, key)


def _int(data: Mapping[str, object], key: str) -> int:
    value = _get(data, key)
    # bool 은 int 의 하위형이라 따로 거른다
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{key}: 정수가 아니다")
    return value


def _bool(data: Mapping[str, object], key: str) -> bool:
    value = _get(data, key)
    if not isinstance(value, bool):
        raise ValueError(f"{key}: 참·거짓이 아니다")
    return value


def _str_tuple(data: Mapping[str, object], key: str) -> tuple[str, ...]:
    value = _get(data, key)
    if not isinstance(value, list | tuple) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{key}: 문자열 목록이 아니다")
    return tuple(cast("list[str]", value))


def _script(data: Mapping[str, object]) -> ScriptInfo | None:
    value = _get(data, "script")
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("script: 매핑이 아니다")
    status = _str(value, "status")
    if status not in _SCRIPT_STATUSES:
        raise ValueError("script.status: 모르는 값")
    return ScriptInfo(
        status=status,
        sha256=_opt_str(value, "sha256"),
        op_calls=None if _get(value, "op_calls") is None else _int(value, "op_calls"),
    )


@dataclass(frozen=True)
class PluginFact:
    client: str
    profile: str
    plugin_id: str
    enabled: bool
    scope: str
    project: str | None
    source: str


@dataclass(frozen=True)
class ReadFailure:
    """읽지 못한 파일. role 은 source·state(수집기)·exceptions(기록 계획)."""

    path: str
    role: str
    entry_prefixes: tuple[str, ...]


@dataclass(frozen=True)
class Inventory:
    """한 번의 수집 결과."""

    entries: tuple[McpEntry, ...]
    # 합치기 전 등록. entries 는 대표 하나의 transport 만 남아 등록별 판정에 못 쓴다
    registrations: tuple[McpEntry, ...]
    plugins: tuple[PluginFact, ...]
    failures: tuple[ReadFailure, ...]
    skipped_paths: tuple[str, ...]
    # 프로필마다 아직 있는 프로젝트 경로 전부
    claude_project_paths: Mapping[str, frozenset[str]]
