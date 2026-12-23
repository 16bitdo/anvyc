"""이 머신의 MCP 등록을 설정 파일에서 읽어 Inventory 로 모은다.

읽기만 하고 외부 명령을 실행하지 않는다. 켜진 등록을 없음·차단됨으로 숨기는 것이 가장 나쁘므로,
못 읽은 파일은 없는 것으로 넘기지 않고 ReadFailure 와 UNREADABLE 로 드러낸다.
"""
from __future__ import annotations

import os
import stat
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from anvyc.checks.hook_integrity import discover_claude_settings
from anvyc.core.config import _deep_merge
from anvyc.core.mcp_facts import server_facts
from anvyc.core.mcp_files import Document, Files, present
from anvyc.core.mcp_model import (
    Inventory,
    LaunchFacts,
    McpEntry,
    PluginFact,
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
from anvyc.core.mcp_projects import (
    is_protected_path,
    is_skipped_project,
    merge_by_project,
    project_key,
)

# 프로젝트 목록을 알려 주던 파일을 못 읽으면 Cursor 의 프로젝트 항목이 통째로 안 보인다
_CURSOR_PROJECTS = "cursor:-:project:"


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


def _source(documents: Sequence[Document], table: str, name: str) -> Path:
    """표에서 이 이름의 값을 정한 파일. 이름이 든 마지막 파일이다."""
    return next(d.path for d in reversed(documents) if name in _table(d.data, table))


@dataclass(frozen=True)
class _Server:
    ref: ServerRef
    facts: LaunchFacts
    source: Path
    # Codex 만 본다
    enabled: bool


@dataclass(frozen=True)
class _Project:
    """설정에 적힌 프로젝트 경로. skipped 면 폴더를 열지 않는다."""

    path: str
    key: str
    skipped: bool


class _Collector:
    """수집 한 번의 입력과 결과. 프로필들이 함께 아는 프로젝트는 한 번만 조사한다."""

    def __init__(
        self, salt: str, paths: InventoryPaths, environ: Mapping[str, str], files: Files
    ) -> None:
        self._salt = salt
        self._paths = paths
        self._environ = environ
        self._files = files
        # 합친 관리형 설정
        self._managed = Document(Path())
        self._projects: dict[str, _Project | None] = {}
        # 있는지조차 볼 수 없는 프로젝트 경로
        self._closed: set[str] = set()
        self._file_servers: dict[Path, tuple[_Server, ...]] = {}
        # 프로젝트가 아닌데 열지 않은 폴더
        self._skipped: set[str] = set()
        self._claude_project_paths: dict[str, frozenset[str]] = {}
        self._entries: list[McpEntry] = []
        self._plugins: list[PluginFact] = []

    def inventory(self) -> Inventory:
        return Inventory(
            entries=tuple(sorted(merge_by_project(self._entries), key=lambda e: e.entry_id)),
            registrations=tuple(sorted(self._entries, key=lambda e: e.entry_id)),
            plugins=tuple(self._plugins),
            failures=self._files.failures(),
            skipped_paths=tuple(sorted(
                self._skipped | {p.path for p in self._projects.values() if p and p.skipped}
            )),
            claude_project_paths=self._claude_project_paths,
        )

    def read_claude(self) -> None:
        if self._paths.managed_dir is not None:
            self._read_managed(self._paths.managed_dir)
        try:
            profiles = discover_claude_settings(self._paths.home)
        except OSError as error:
            # 들어갈 수 없는 프로필 폴더가 하나라도 있으면 찾기 전체가 권한 오류로 끝난다
            path = error.filename or self._paths.home
            self._files.fail(path, "source", "claude:", _CURSOR_PROJECTS)
            return
        for settings_path in profiles:
            self._read_profile(settings_path)

    def read_codex(self) -> None:
        names: set[str] = set()
        seen: set[str] = set()
        for folder in self._codex_homes():
            # resolve 와 달리 링크가 순환해도 예외를 내지 않는다
            real = os.path.realpath(folder)
            if real in seen or not present(folder / "config.toml"):
                continue
            seen.add(real)
            profile = folder.name.removeprefix(".")
            # id 가 겹치면 한쪽이 비교에서 가려진다
            if profile in names:
                profile = str(folder)
            names.add(profile)
            self._read_codex_profile(folder, profile, real)

    def _codex_homes(self) -> list[Path]:
        home = self._paths.home
        names: list[str] = []
        try:
            names = os.listdir(home)
        except FileNotFoundError:
            pass
        except OSError:
            # Claude 프로필 찾기(glob)는 말없이 빈 결과를 내므로 여기서 함께 남긴다
            self._files.fail(home, "source", "claude:", "codex:", _CURSOR_PROJECTS)
        folders = [home / n for n in sorted(names) if n.startswith(".codex")]
        extra = self._paths.codex_home
        if extra is not None:
            try:
                full = os.path.abspath(extra)
            except OSError:  # 상대 경로인데 작업 폴더가 지워졌다
                self._files.fail(extra, "source", "codex:", _CURSOR_PROJECTS)
                return folders
            if is_protected_path(full, home):
                self._skipped.add(full)
            else:
                # 상대 경로면 폴더 이름이 겹칠 때 쓰는 전체 경로가 `.codex` 의 이름과 같아진다
                folders.append(extra.absolute())
        return folders

    def _read_codex_profile(self, folder: Path, profile: str, real: str) -> None:
        """Codex 홈 하나의 user 등록과, 그 홈이 신뢰한 프로젝트의 등록."""
        config = self._files.read_toml(
            folder / "config.toml", "source", f"codex:{profile}:", _CURSOR_PROJECTS
        )
        user = _table(config.data, "mcp_servers")
        servers = self._servers(user, config.path, f"codex:{profile}:")
        self._add_codex(servers, profile=profile, scope="user")
        records = _table(config.data, "projects")
        for path in sorted(records):
            if _table(records, path).get("trust_level") != "trusted":
                continue
            project = self._project(path, f"codex:{profile}:project:", _CURSOR_PROJECTS)
            if project is None or project.skipped:
                continue
            settings = Path(project.path) / ".codex"
            # 홈이 프로젝트면 이 프로필의 사용자 설정과 같은 파일이다
            if os.path.realpath(settings) == real:
                continue
            prefix = make_entry_id("codex", profile, "project", project.key, "")
            document = self._files.read_toml(settings / "config.toml", "source", prefix)
            # 합친 결과는 홈마다 달라 파일 경로로 기억하지 않는다
            table = _table(document.data, "mcp_servers")
            servers = self._servers(table, document.path, prefix, below=user)
            self._add_codex(servers, profile=profile, scope="project", project=project)

    def read_cursor(self) -> None:
        """Claude·Codex 가 알려 준 프로젝트를 보므로 둘을 읽은 뒤에 부른다."""
        user = self._paths.home / ".cursor"
        document = self._files.read_json(user / "mcp.json", "source", "cursor:-:user:")
        servers = self._cached_servers(document, "cursor:-:user:")
        self._add_unknown(servers, client="cursor", scope="user")
        known = [p for p in self._projects.values() if p and not p.skipped]
        for project in sorted(known, key=lambda p: p.path):
            folder = Path(project.path) / ".cursor"
            # 홈이 프로젝트면 사용자 설정과 같은 파일이다
            if os.path.realpath(folder) == os.path.realpath(user):
                continue
            prefix = make_entry_id("cursor", "-", "project", project.key, "")
            document = self._files.read_json(folder / "mcp.json", "source", prefix)
            servers = self._cached_servers(document, prefix)
            self._add_unknown(servers, client="cursor", scope="project", project=project)

    def read_desktop(self) -> None:
        path = self._paths.desktop_config
        if path is None:
            return
        document = self._files.read_json(path, "source", "claude-desktop:")
        servers = self._cached_servers(document, "claude-desktop:")
        self._add_unknown(servers, client="claude-desktop", scope="user")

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
        self._managed = Document(folder, settings, failed or any(d.failed for d in documents))

        managed = "claude:-:managed:"
        mcp = self._files.read_json(folder / "managed-mcp.json", "source", managed)
        servers = [*self._servers(_table(mcp.data, "mcpServers"), mcp.path, managed)]
        fixed = {s.ref.name for s in servers}
        for name, raw in _table(settings, "managedMcpServers").items():
            # 두 곳에 같은 이름이 있으면 Claude 는 managed-mcp.json 의 것만 켠다
            if name not in fixed:
                source = _source(documents, "managedMcpServers", name)
                servers += self._servers({name: raw}, source, managed)
        self._add_claude(servers, self._lists(), profile="-", scope="managed")
        plugins = _table(settings, "enabledPlugins")
        self._add_plugins(plugins, documents, profile="-", scope="managed")

    def _read_profile(self, settings_path: Path) -> None:
        folder = settings_path.parent
        profile = folder.name.removeprefix(".")
        prefix = f"claude:{profile}:"
        # 기본 프로필만 상태 파일이 프로필 폴더 밖(홈)에 있다
        state_folder = self._paths.home if folder.name == ".claude" else folder
        settings = self._files.read_json(settings_path, "state", prefix)
        state = self._files.read_json(
            state_folder / ".claude.json", "source", prefix, _CURSOR_PROJECTS
        )
        plugins = _table(settings.data, "enabledPlugins")
        self._add_plugins(plugins, [settings], profile=profile, scope="user")

        records = _table(state.data, "projects")
        # Claude 가 파일을 다시 쓰며 키 순서를 바꿔도 결과가 같게 정렬한다
        scopes = (f"{prefix}local:", f"{prefix}project:", _CURSOR_PROJECTS)
        projects = [p for path in sorted(records) if (p := self._project(path, *scopes))]
        self._claude_project_paths[profile] = frozenset(p.path for p in projects)
        toggled = {p.path: _names(_table(records, p.path), "disabledMcpServers") for p in projects}
        servers = self._servers(_table(state.data, "mcpServers"), state.path, f"{prefix}user:")
        lists = self._lists(settings)
        self._add_claude(servers, lists, profile=profile, scope="user", toggled=toggled)
        for project in projects:
            self._read_project(project, profile, settings, state)

    def _read_project(
        self, project: _Project, profile: str, settings: Document, state: Document
    ) -> None:
        """프로필이 아는 프로젝트 하나의 local·project 등록."""
        local_prefix = make_entry_id("claude", profile, "local", project.key, "")
        project_prefix = make_entry_id("claude", profile, "project", project.key, "")
        documents: list[Document] = []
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
            mcpjson = self._files.read_json(folder / ".mcp.json", "source", project_prefix)
            shared = self._cached_servers(mcpjson, project_prefix)

        # settings.local.json 이 settings.json 을 이긴다
        plugins = {k: v for d in documents for k, v in _table(d.data, "enabledPlugins").items()}
        self._add_plugins(
            plugins, documents, profile=profile, scope="project", project=project.path
        )

        record = _table(_table(state.data, "projects"), project.path)
        lists = self._lists(settings, project=documents)
        local = self._servers(_table(record, "mcpServers"), state.path, local_prefix)
        disabled = frozenset(_names(record, "disabledMcpServers"))
        self._add_claude(
            local, lists, profile=profile, scope="local", project=project, disabled=disabled
        )
        approval = merge_approvals(settings.data, *(d.data for d in documents), record)
        self._add_claude(
            shared, lists, profile=profile, scope="project", project=project, approval=approval
        )

    def _project(self, path: str, *prefixes: str) -> _Project | None:
        """프로젝트 경로와 식별자. 디스크에 없거나 볼 수 없으면 None 이다.

        볼 수 없는 것은 없는 것이 아니므로, 물어본 쪽의 prefixes 를 실패에 남긴다.
        """
        if path not in self._projects:
            home = self._paths.home
            skipped = is_skipped_project(path, home)
            known = skipped
            if not skipped:
                try:
                    known = stat.S_ISDIR(os.stat(path).st_mode)
                # ValueError 는 NUL·서로게이트가 든, 있을 수 없는 경로
                except (FileNotFoundError, NotADirectoryError, ValueError):
                    pass
                except OSError:
                    self._closed.add(path)
            self._projects[path] = (
                _Project(path, project_key(path, home), skipped) if known else None
            )
        if path in self._closed:
            self._files.fail(path, "source", *prefixes)
        return self._projects[path]

    def _cached_servers(self, document: Document, prefix: str) -> tuple[_Server, ...]:
        """설정 파일의 서버. 프로필이 여럿이어도 실행 스크립트는 한 번만 조사한다."""
        path = document.path
        servers = self._file_servers.get(path)
        if servers is None:
            servers = self._servers(_table(document.data, "mcpServers"), path, prefix)
            # 실패가 있던 결과를 기억하면 뒤 프로필의 접두사가 실패에서 빠진다
            if not self._files.has_source_failure(path):
                self._file_servers[path] = servers
        return servers

    def _servers(
        self,
        table: Mapping[str, object],
        source: Path,
        prefix: str,
        *,
        below: Mapping[str, object] | None = None,
    ) -> tuple[_Server, ...]:
        """이름→설정 표에서 등록으로 볼 수 있는 것만 뽑는다.

        below 는 아래 설정 층의 같은 표다. Codex 처럼 표를 키 단위로 재귀해 합친다.
        """
        servers: list[_Server] = []
        for name, raw in table.items():
            if not isinstance(raw, dict):
                continue
            # 이상한 서버 하나가 같은 파일의 다른 서버를 가리지 않게 서버마다 잡는다
            try:
                under = None if below is None else below.get(name)
                if isinstance(under, dict):
                    raw = _deep_merge(under, raw)
                facts = server_facts(name, raw, salt=self._salt, home=self._paths.home)
                if facts is None:
                    continue
                command, args, url = raw.get("command"), raw.get("args"), raw.get("url")
                line = (command, *map(str, args or ())) if isinstance(command, str) else None
                ref = ServerRef(
                    name=name,
                    transport=facts.transport,
                    command_line=line,
                    url=url if isinstance(url, str) else None,
                )
                # "false" 나 0 은 끈 것으로 보지 않는다
                servers.append(_Server(ref, facts, source, raw.get("enabled") is not False))
            # 읽기를 통과해도 합치거나 글자로 바꿀 때 넘친다(깊은 표, 4300자리를 넘는 정수)
            except (RecursionError, ValueError):
                self._files.fail(source, "source", prefix)
        return tuple(servers)

    def _lists(self, *user: Document, project: Sequence[Document] = ()) -> AccessLists | None:
        """판정에 쓸 차단·허용 목록. 설정을 하나라도 못 읽었으면 None 이다."""
        if any(d.failed for d in (self._managed, *user, *project)):
            return None
        return merge_access_lists(
            managed=self._managed.data,
            user=[d.data for d in user],
            project=[d.data for d in project],
        )

    def _add_claude(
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
        """Claude 규칙으로 판정해 더한다. toggled 는 프로젝트 경로마다 끈 서버 이름이다."""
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
            self._append(
                server,
                client="claude",
                profile=profile,
                scope=scope,
                project=project,
                state=state,
                blocked_by=reasons,
                disabled_in=tuple(p for p, names in (toggled or {}).items() if name in names),
            )

    def _add_codex(
        self,
        servers: Iterable[_Server],
        *,
        profile: str,
        scope: str,
        project: _Project | None = None,
    ) -> None:
        for server in servers:
            self._append(
                server,
                client="codex",
                profile=profile,
                scope=scope,
                project=project,
                state=State.ACTIVE if server.enabled else State.DISABLED,
                blocked_by=() if server.enabled else ("enabled=false",),
            )

    def _add_unknown(
        self,
        servers: Iterable[_Server],
        *,
        client: str,
        scope: str,
        project: _Project | None = None,
    ) -> None:
        """켜고 끄기가 파일에 없는 클라이언트의 등록. 프로필 구분도 없다."""
        for server in servers:
            self._append(
                server,
                client=client,
                profile="-",
                scope=scope,
                project=project,
                state=State.UNKNOWN,
            )

    def _append(
        self,
        server: _Server,
        *,
        client: str,
        profile: str,
        scope: str,
        project: _Project | None,
        state: State,
        blocked_by: tuple[str, ...] = (),
        disabled_in: tuple[str, ...] = (),
    ) -> None:
        """판정이 끝난 등록을 항목으로 만든다."""
        self._entries.append(McpEntry.from_facts(
            client=client,
            profile=profile,
            scope=scope,
            project_key=project.key if project else None,
            project_path=project.path if project else None,
            name=server.ref.name,
            facts=server.facts,
            state=state,
            blocked_by=blocked_by,
            disabled_in=disabled_in,
            source=str(server.source),
        ))

    def _add_plugins(
        self,
        table: Mapping[str, object],
        documents: Sequence[Document],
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
        Files(sleep, retry_delay),
    )
    collector.read_claude()
    collector.read_codex()
    collector.read_cursor()
    collector.read_desktop()
    return collector.inventory()
