"""이 머신의 MCP 등록을 설정 파일에서 읽어 Inventory 로 모은다.

읽기만 하고 외부 명령을 실행하지 않는다. 켜진 등록을 없음·차단됨으로 숨기는 것이 가장 나쁘므로,
못 읽은 파일은 없는 것으로 넘기지 않고 ReadFailure 와 UNREADABLE 로 드러낸다.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from anvyc.checks.hook_integrity import discover_claude_settings
from anvyc.core.mcp_facts import server_facts
from anvyc.core.mcp_model import (
    Inventory,
    LaunchFacts,
    McpEntry,
    PluginFact,
    ReadFailure,
    State,
    make_entry_id,
    printable,
)
from anvyc.core.mcp_policy import (
    AccessLists,
    McpjsonApproval,
    ServerRef,
    _names,
    blocked_reasons,
    claude_state,
    merge_access_lists,
    merge_approvals,
)
from anvyc.core.mcp_projects import is_skipped_project, merge_by_project, project_key


@dataclass(frozen=True)
class InventoryPaths:
    """설정을 읽을 위치. 계산만 하고 파일은 보지 않는다."""

    home: Path
    managed_dir: Path | None
    desktop_config: Path | None
    codex_home: Path | None

    @classmethod
    def default(cls) -> InventoryPaths:
        home = Path.home()
        darwin = sys.platform == "darwin"
        support = "Library/Application Support"
        codex_home = os.environ.get("CODEX_HOME")
        return cls(
            home=home,
            managed_dir=Path(f"/{support}/ClaudeCode" if darwin else "/etc/claude-code"),
            desktop_config=home / support / "Claude/claude_desktop_config.json" if darwin else None,
            codex_home=Path(codex_home) if codex_home else None,
        )

    @classmethod
    def for_home(cls, home: Path) -> InventoryPaths:
        """시험용. 모든 위치를 home 아래에 둔다."""
        return cls(home, home / "_managed", home / "_desktop.json", codex_home=None)


@dataclass(frozen=True)
class _Document:
    """설정 하나. 없는 파일은 빈 설정이고, 못 읽은 파일은 failed 다."""

    path: Path
    data: Mapping[str, object] = field(default_factory=dict)
    failed: bool = False


class _Files:
    """수집 한 번 동안 파일마다 한 번만 읽고, 읽기 실패를 모은다."""

    def __init__(self, sleep: Callable[[float], None], retry_delay: float) -> None:
        self._sleep = sleep
        self._retry_delay = retry_delay
        self._documents: dict[Path, _Document] = {}
        self._failures: dict[tuple[str, str], dict[str, None]] = {}

    def read_json(self, path: Path, role: str, *prefixes: str) -> _Document:
        """못 읽으면 id 가 prefixes 로 시작하는 항목의 실패로 남긴다."""
        return self._read(path, json.loads, role, prefixes)

    def _read(
        self, path: Path, parse: Callable[[bytes], object], role: str, prefixes: Iterable[str]
    ) -> _Document:
        if path not in self._documents:
            self._documents[path] = self._load(path, parse)
        document = self._documents[path]
        if document.failed:
            self.fail(path, role, *prefixes)
        return document

    def _load(self, path: Path, parse: Callable[[bytes], object]) -> _Document:
        for attempt in range(2):
            if attempt:
                # 다른 프로그램이 고쳐 쓰는 중에 읽었을 수 있다
                self._sleep(self._retry_delay)
            try:
                mode = os.stat(path).st_mode
            except (FileNotFoundError, NotADirectoryError):
                return _Document(path)
            except OSError:
                continue
            # FIFO 는 여는 것만으로 멈추거나 비밀 관리 도구의 승인 창을 띄운다
            if not stat.S_ISREG(mode):
                break
            try:
                data = parse(path.read_bytes())
            # ValueError 는 문법·UTF-8 오류, RecursionError 는 깊게 겹친 값
            except (OSError, ValueError, RecursionError):
                continue
            if isinstance(data, dict):
                return _Document(path, data)
        return _Document(path, failed=True)

    def fail(self, path: str | Path, role: str, *prefixes: str) -> None:
        """실패를 (경로, role) 마다 한 건으로 모은다."""
        self._failures.setdefault((str(path), role), {}).update(dict.fromkeys(prefixes))

    def failures(self) -> tuple[ReadFailure, ...]:
        return tuple(
            ReadFailure(path, role, tuple(prefixes))
            for (path, role), prefixes in self._failures.items()
        )


def _table(data: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _merge_settings(
    base: Mapping[str, object], extra: Mapping[str, object]
) -> dict[str, object]:
    """관리형 설정에 뒤 파일을 합친다. 목록을 이어 붙여 앞 파일의 차단이 남게 한다."""
    merged = dict(base)
    for key, value in extra.items():
        old = merged.get(key)
        if isinstance(old, dict) and isinstance(value, dict):
            # 같은 이름의 서버를 키별로 섞으면 어느 파일에도 없는 등록이 된다
            whole = key == "managedMcpServers"
            merged[key] = {**old, **value} if whole else _merge_settings(old, value)
        elif isinstance(old, list) and isinstance(value, list):
            both = [*old, *value]
            merged[key] = [item for i, item in enumerate(both) if item not in both[:i]]
        else:
            merged[key] = value
    return merged


def _source(documents: Sequence[_Document], table: str, name: str) -> Path:
    """표에서 이 이름의 값을 정한 파일. 이름이 든 마지막 파일이다."""
    return next(d.path for d in reversed(documents) if name in _table(d.data, table))


@dataclass(frozen=True)
class _Server:
    ref: ServerRef
    facts: LaunchFacts
    source: Path


@dataclass(frozen=True)
class _Project:
    """설정에 적힌 프로젝트 경로. skipped 면 폴더를 열지 않는다."""

    path: str
    key: str
    skipped: bool


class _Collector:
    """수집 한 번의 입력과 결과. 프로필들이 함께 아는 프로젝트는 한 번만 조사한다."""

    def __init__(
        self, salt: str, paths: InventoryPaths, environ: Mapping[str, str], files: _Files
    ) -> None:
        self._salt = salt
        self._paths = paths
        self._environ = environ
        self._files = files
        # 합친 관리형 설정
        self._managed = _Document(Path())
        self._projects: dict[str, _Project | None] = {}
        self._mcpjson: dict[Path, tuple[_Server, ...]] = {}
        self._claude_project_paths: dict[str, frozenset[str]] = {}
        self._entries: list[McpEntry] = []
        self._plugins: list[PluginFact] = []

    def inventory(self) -> Inventory:
        return Inventory(
            entries=tuple(sorted(merge_by_project(self._entries), key=lambda e: e.entry_id)),
            plugins=tuple(self._plugins),
            failures=self._files.failures(),
            skipped_paths=tuple(sorted(p.path for p in self._projects.values() if p and p.skipped)),
            claude_project_paths=self._claude_project_paths,
        )

    def read_claude(self) -> None:
        if self._paths.managed_dir is not None:
            self._read_managed(self._paths.managed_dir)
        try:
            profiles = discover_claude_settings(self._paths.home)
        except OSError as error:
            # 들어갈 수 없는 프로필 폴더가 하나라도 있으면 찾기 전체가 권한 오류로 끝난다
            self._files.fail(error.filename or self._paths.home, "source", "claude:")
            return
        for settings_path in profiles:
            self._read_profile(settings_path)

    def _read_managed(self, folder: Path) -> None:
        drop_ins = folder / "managed-settings.d"
        names: list[str] = []
        failed = False
        # exists 는 stat 오류를 모두 '없음' 으로 바꿔, 못 보는 폴더의 차단이 말없이 빠진다
        if os.path.lexists(drop_ins):
            try:
                names = os.listdir(drop_ins)
            except FileNotFoundError:
                pass
            except OSError:
                self._files.fail(drop_ins, "state", "claude:")
                failed = True
        names = [n for n in sorted(names) if n.endswith(".json") and not n.startswith(".")]
        paths = [folder / "managed-settings.json", *(drop_ins / n for n in names)]
        documents = [self._files.read_json(path, "state", "claude:") for path in paths]
        settings: dict[str, object] = {}
        for document in documents:
            try:
                settings = _merge_settings(settings, document.data)
            except RecursionError:
                # 3.12 부터는 깊게 겹친 값이 읽을 때 통과하고 합칠 때 넘친다
                self._files.fail(document.path, "state", "claude:")
                failed = True
        self._managed = _Document(folder, settings, failed or any(d.failed for d in documents))

        mcp = self._files.read_json(folder / "managed-mcp.json", "source", "claude:-:managed:")
        servers = [*self._servers(_table(mcp.data, "mcpServers"), mcp.path)]
        fixed = {s.ref.name for s in servers}
        for name, raw in _table(settings, "managedMcpServers").items():
            # 두 곳에 같은 이름이 있으면 Claude 는 managed-mcp.json 의 것만 켠다
            if name not in fixed:
                servers += self._servers({name: raw}, _source(documents, "managedMcpServers", name))
        self._add(servers, self._lists(), profile="-", scope="managed")
        plugins = _table(settings, "enabledPlugins")
        self._add_plugins(plugins, documents, profile="-", scope="managed")

    def _read_profile(self, settings_path: Path) -> None:
        folder = settings_path.parent
        profile = folder.name.removeprefix(".")
        prefix = f"claude:{profile}:"
        # 기본 프로필만 상태 파일이 프로필 폴더 밖(홈)에 있다
        state_folder = self._paths.home if folder.name == ".claude" else folder
        settings = self._files.read_json(settings_path, "state", prefix)
        state = self._files.read_json(state_folder / ".claude.json", "source", prefix)
        plugins = _table(settings.data, "enabledPlugins")
        self._add_plugins(plugins, [settings], profile=profile, scope="user")

        records = _table(state.data, "projects")
        # Claude 가 파일을 다시 쓰며 키 순서를 바꿔도 결과가 같게 정렬한다
        projects = [p for path in sorted(records) if (p := self._project(path)) is not None]
        self._claude_project_paths[profile] = frozenset(p.path for p in projects)
        toggled = {p.path: _names(_table(records, p.path), "disabledMcpServers") for p in projects}
        servers = self._servers(_table(state.data, "mcpServers"), state.path)
        self._add(servers, self._lists(settings), profile=profile, scope="user", toggled=toggled)
        for project in projects:
            self._read_project(project, profile, settings, state)

    def _read_project(
        self, project: _Project, profile: str, settings: _Document, state: _Document
    ) -> None:
        """프로필이 아는 프로젝트 하나의 local·project 등록."""
        local_prefix = make_entry_id("claude", profile, "local", project.key, "")
        project_prefix = make_entry_id("claude", profile, "project", project.key, "")
        documents: list[_Document] = []
        shared: tuple[_Server, ...] = ()
        if not project.skipped:
            folder = Path(project.path)
            paths = [folder / ".claude" / n for n in ("settings.json", "settings.local.json")]
            documents = [
                self._files.read_json(path, "state", local_prefix, project_prefix)
                for path in paths
                # 홈이 프로젝트면 기본 프로필의 사용자 설정과 같은 파일이라 두 번 세지 않는다
                if path != settings.path
            ]
            shared = self._mcpjson_servers(folder / ".mcp.json", project_prefix)

        # settings.local.json 이 settings.json 을 이긴다
        plugins = {k: v for d in documents for k, v in _table(d.data, "enabledPlugins").items()}
        self._add_plugins(
            plugins, documents, profile=profile, scope="project", project=project.path
        )

        record = _table(_table(state.data, "projects"), project.path)
        lists = self._lists(settings, project=documents)
        local = self._servers(_table(record, "mcpServers"), state.path)
        disabled = frozenset(_names(record, "disabledMcpServers"))
        self._add(
            local, lists, profile=profile, scope="local", project=project, disabled=disabled
        )
        approval = merge_approvals(settings.data, *(d.data for d in documents), record)
        self._add(
            shared, lists, profile=profile, scope="project", project=project, approval=approval
        )

    def _project(self, path: str) -> _Project | None:
        """프로젝트 경로와 식별자. 디스크에 없으면 None 이다."""
        if path not in self._projects:
            home = self._paths.home
            skipped = is_skipped_project(path, home)
            # Path.is_dir 는 3.13 까지 권한 오류를 그대로 낸다
            known = skipped or os.path.isdir(path)
            self._projects[path] = (
                _Project(path, project_key(path, home), skipped) if known else None
            )
        return self._projects[path]

    def _mcpjson_servers(self, path: Path, prefix: str) -> tuple[_Server, ...]:
        """`.mcp.json` 의 서버. 프로필이 여럿이어도 실행 스크립트는 한 번만 조사한다."""
        document = self._files.read_json(path, "source", prefix)
        if path not in self._mcpjson:
            self._mcpjson[path] = self._servers(_table(document.data, "mcpServers"), path)
        return self._mcpjson[path]

    def _servers(self, table: Mapping[str, object], source: Path) -> tuple[_Server, ...]:
        """이름→설정 표에서 등록으로 볼 수 있는 것만 뽑는다."""
        servers: list[_Server] = []
        for name, raw in table.items():
            if not isinstance(raw, dict):
                continue
            facts = server_facts(name, raw, salt=self._salt, home=self._paths.home)
            if facts is None:
                continue
            command, args, url = raw.get("command"), raw.get("args"), raw.get("url")
            ref = ServerRef(
                name=name,
                transport=facts.transport,
                command_line=(command, *map(str, args or ())) if isinstance(command, str) else None,
                url=url if isinstance(url, str) else None,
            )
            servers.append(_Server(ref, facts, source))
        return tuple(servers)

    def _lists(self, *user: _Document, project: Sequence[_Document] = ()) -> AccessLists | None:
        """판정에 쓸 차단·허용 목록. 설정을 하나라도 못 읽었으면 None 이다."""
        if any(d.failed for d in (self._managed, *user, *project)):
            return None
        return merge_access_lists(
            managed=self._managed.data,
            user=[d.data for d in user],
            project=[d.data for d in project],
        )

    def _add(
        self,
        servers: Iterable[_Server],
        lists: AccessLists | None,
        *,
        profile: str,
        scope: str,
        project: _Project | None = None,
        approval: McpjsonApproval | None = None,
        disabled: frozenset[str] = frozenset(),
        toggled: Mapping[str, set[str]] | None = None,
    ) -> None:
        """등록을 판정해 더한다. toggled 는 프로젝트 경로마다 끈 서버 이름이다."""
        for server in servers:
            name = server.ref.name
            state = State.UNREADABLE
            reasons: tuple[str, ...] = ()
            if lists is not None:
                reasons = blocked_reasons(
                    server.ref, lists, environ=self._environ, skip_allowlist=scope == "managed"
                )
                state = claude_state(
                    scope=scope,
                    name=name,
                    reasons=reasons,
                    approval=approval,
                    project_disabled=disabled,
                )
            self._entries.append(McpEntry.from_facts(
                client="claude",
                profile=profile,
                scope=scope,
                project_key=project.key if project else None,
                project_path=project.path if project else None,
                name=name,
                facts=server.facts,
                state=state,
                blocked_by=reasons,
                disabled_in=tuple(p for p, names in (toggled or {}).items() if name in names),
                source=str(server.source),
            ))

    def _add_plugins(
        self,
        table: Mapping[str, object],
        documents: Sequence[_Document],
        *,
        profile: str,
        scope: str,
        project: str | None = None,
    ) -> None:
        for plugin_id in sorted(table):
            if plugin_id.lower().startswith("vanta@"):
                self._plugins.append(PluginFact(
                    client="claude",
                    profile=profile,
                    plugin_id=printable(plugin_id),
                    enabled=bool(table[plugin_id]),
                    scope=scope,
                    project=project,
                    source=str(_source(documents, "enabledPlugins", plugin_id)),
                ))


def collect(
    salt: str,
    *,
    paths: InventoryPaths | None = None,
    environ: Mapping[str, str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    retry_delay: float = 0.05,
) -> Inventory:
    """MCP 등록을 읽어 판정한다. salt 는 명령·인자 해시에 쓴다."""
    collector = _Collector(
        salt,
        InventoryPaths.default() if paths is None else paths,
        os.environ if environ is None else environ,
        _Files(sleep, retry_delay),
    )
    collector.read_claude()
    return collector.inventory()
