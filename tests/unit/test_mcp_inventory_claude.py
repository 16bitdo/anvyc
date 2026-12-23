"""Claude Code 의 MCP 등록 읽기 — 범위, 차단·승인 판정, 플러그인, 읽기 실패."""
from __future__ import annotations

import dataclasses
import io
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from anvyc.core import mcp_inventory
from anvyc.core.mcp_inventory import InventoryPaths, _merge_settings, collect
from anvyc.core.mcp_model import Inventory, McpEntry, PluginFact, ReadFailure, State
from tests.unit._mcp_env import (
    claude_profile,
    fake_home,
    make_worktree,
    spy_paths,
    write_json,
    write_text,
)

NODE: dict[str, Any] = {"command": "node"}
VANTA_PLUGIN = "vanta@claude-plugins-official"

needs_permissions = pytest.mark.skipif(
    os.geteuid() == 0, reason="root 는 권한과 무관하게 읽는다"
)


def _collect(home: Path, **options: Any) -> Inventory:
    options.setdefault("sleep", lambda _: None)
    return collect("s", paths=InventoryPaths.for_home(home), **options)


def _states(inv: Inventory) -> dict[str, State]:
    return {e.entry_id: e.state for e in inv.entries}


def _entry(inv: Inventory, entry_id: str) -> McpEntry:
    return next(e for e in inv.entries if e.entry_id == entry_id)


def _repo(home: Path, name: str = "repo") -> tuple[Path, str]:
    """저장소 폴더와 그 식별자."""
    repo = home / "dev" / name
    (repo / ".git").mkdir(parents=True)
    return repo, str((repo / ".git").resolve())


def _refuse_open(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """target 을 열면 실패시킨다. FIFO 를 정말 열면 시험이 끝나지 않는다."""
    original = io.open

    def guarded(file: Any, *args: Any, **kwargs: Any) -> Any:
        assert str(file) != str(target), "열면 안 되는 파일을 열었다"
        return original(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", guarded)


# --- 읽을 위치


@pytest.mark.parametrize(
    ("platform", "managed", "desktop"),
    [
        (
            "darwin",
            "/Library/Application Support/ClaudeCode",
            "Library/Application Support/Claude/claude_desktop_config.json",
        ),
        ("linux", "/etc/claude-code", None),
    ],
)
def test_default_paths(
    platform: str,
    managed: str,
    desktop: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "platform", platform)
    seen = spy_paths(monkeypatch)
    paths = InventoryPaths.default()
    assert paths == InventoryPaths(
        home=home,
        managed_dir=Path(managed),
        desktop_config=None if desktop is None else home / desktop,
        codex_home=None,
    )
    monkeypatch.setenv("CODEX_HOME", "/opt/x/codex")
    assert InventoryPaths.default().codex_home == Path("/opt/x/codex")
    monkeypatch.setenv("CODEX_HOME", "")
    assert InventoryPaths.default().codex_home is None
    assert seen == []


def test_paths_for_home_stay_inside_it() -> None:
    home = Path("/Users/u")
    assert InventoryPaths.for_home(home) == InventoryPaths(
        home=home,
        managed_dir=home / "_managed",
        desktop_config=home / "_desktop.json",
        codex_home=None,
    )


# --- 범위와 프로필


def test_scopes_user_local_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    write_json(repo / ".mcp.json", {"mcpServers": {"p": NODE}})
    claude_profile(
        home,
        settings={},
        state={
            "mcpServers": {"u": NODE},
            "projects": {str(repo): {"mcpServers": {"l": NODE}, "enabledMcpjsonServers": ["p"]}},
        },
    )
    inv = _collect(home)
    assert _states(inv) == {
        "claude:claude:user:-:u": State.ACTIVE,
        f"claude:claude:local:{key}:l": State.ACTIVE,
        f"claude:claude:project:{key}:p": State.ACTIVE,
    }
    state_file = str(home / ".claude.json")
    assert {(e.scope, e.project_paths, e.source) for e in inv.entries} == {
        ("user", (), state_file),
        ("local", (str(repo),), state_file),
        ("project", (str(repo),), str(repo / ".mcp.json")),
    }


def test_profile_state_file_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"a": NODE}})
    claude_profile(home, ".claude-team", settings={}, state={"mcpServers": {"b": NODE}})
    # settings.json 이 없는 폴더는 프로필이 아니다
    claude_profile(home, ".claude-x", state={"mcpServers": {"c": NODE}})
    # 기본 프로필의 상태 파일은 폴더 안이 아니라 홈에 있다
    write_json(home / ".claude" / ".claude.json", {"mcpServers": {"wrong": NODE}})
    inv = _collect(home)
    assert {(e.entry_id, e.source) for e in inv.entries} == {
        ("claude:claude:user:-:a", str(home / ".claude.json")),
        ("claude:claude-team:user:-:b", str(home / ".claude-team" / ".claude.json")),
    }
    assert set(inv.claude_project_paths) == {"claude", "claude-team"}


def test_machine_without_claude_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    assert _collect(home) == Inventory(
        entries=(),
        registrations=(),
        plugins=(),
        failures=(),
        skipped_paths=(),
        claude_project_paths={},
    )


@pytest.mark.parametrize("named", [True, False])
def test_unlistable_profiles_are_a_failure(
    named: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    denied = home / ".claude-x" / "settings.json"

    def refuse(_: Path) -> list[Path]:
        # Path.is_file 은 권한 오류를 그대로 낸다
        raise PermissionError(13, "denied", str(denied)) if named else OSError("io")

    monkeypatch.setattr(mcp_inventory, "discover_claude_settings", refuse)
    inv = _collect(home)
    assert inv.entries == ()
    prefixes = ("claude:", "cursor:-:project:")
    assert inv.failures == (ReadFailure(str(denied if named else home), "source", prefixes),)


# --- 차단·허용


def test_profile_deny_blocks_with_all_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    denied = [{"serverName": "v"}, {"serverCommand": ["node", "srv.js", "1"]}]
    claude_profile(
        home,
        settings={"deniedMcpServers": denied},
        state={
            "mcpServers": {
                "v": {"command": "node", "args": ["srv.js", 1]},
                "other": {"command": "node", "args": ["srv.js"]},
            }
        },
    )
    assert {e.name: (e.state, e.blocked_by) for e in _collect(home).entries} == {
        "v": (State.BLOCKED, ("deny:command", "deny:name")),
        "other": (State.ACTIVE, ()),
    }


@pytest.mark.parametrize(
    ("raw", "denied", "reasons"),
    [
        (
            {"url": "https://api.x.example/mcp"},
            {"serverUrl": "https://*.x.example/*"},
            ("deny:url",),
        ),
        # transport 는 사실에서 정한 값을 쓴다. command 가 있어도 원격이면 URL 로 본다
        (
            {"type": "http", "command": "node", "url": "https://a.example/x"},
            {"serverUrl": "https://a.example/*"},
            ("deny:url",),
        ),
        ({"command": "node", "args": None}, {"serverCommand": ["node"]}, ("deny:command",)),
        # 문자열이 아닌 command·url 은 없는 것으로 본다
        (
            {"type": "http", "command": "node", "url": 3},
            {"serverUrl": "https://a.example/*"},
            (),
        ),
        (
            {"type": "stdio", "command": 3, "url": "https://a.example"},
            {"serverCommand": ["3"]},
            (),
        ),
    ],
)
def test_policy_sees_registered_values(
    raw: dict[str, Any],
    denied: dict[str, Any],
    reasons: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(
        home, settings={"deniedMcpServers": [denied]}, state={"mcpServers": {"u": raw}}
    )
    assert [e.blocked_by for e in _collect(home).entries] == [reasons]


def test_policy_variables_use_given_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(
        home,
        settings={"deniedMcpServers": [{"serverCommand": ["${MCP_TEST_BIN}"]}]},
        state={"mcpServers": {"u": NODE}},
    )
    monkeypatch.setenv("MCP_TEST_BIN", "node")
    assert _collect(home).entries[0].state is State.BLOCKED
    assert _collect(home, environ={}).entries[0].state is State.ACTIVE


def test_project_allowlist_applies_to_that_project_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    a, key_a = _repo(home, "a")
    b, key_b = _repo(home, "b")
    for repo in (a, b):
        write_json(repo / ".mcp.json", {"mcpServers": {"p": NODE, "q": NODE}})
    # 두 설정 파일의 목록은 합쳐진다
    write_json(a / ".claude" / "settings.json", {"allowedMcpServers": [{"serverName": "l"}]})
    write_json(a / ".claude" / "settings.local.json", {"allowedMcpServers": [{"serverName": "p"}]})
    record = {"mcpServers": {"l": NODE, "m": NODE}, "enableAllProjectMcpServers": True}
    claude_profile(
        home,
        settings={},
        state={"mcpServers": {"u": NODE}, "projects": {str(a): record, str(b): record}},
    )
    inv = _collect(home)
    assert {i for i, state in _states(inv).items() if state is State.ACTIVE} == {
        "claude:claude:user:-:u",
        f"claude:claude:local:{key_a}:l",
        f"claude:claude:project:{key_a}:p",
        f"claude:claude:local:{key_b}:l",
        f"claude:claude:local:{key_b}:m",
        f"claude:claude:project:{key_b}:p",
        f"claude:claude:project:{key_b}:q",
    }
    assert {e.entry_id: e.blocked_by for e in inv.entries if e.state is State.BLOCKED} == {
        f"claude:claude:local:{key_a}:m": ("allowlist",),
        f"claude:claude:project:{key_a}:q": ("allowlist",),
    }


def test_profile_and_project_allowlists_combine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    write_json(repo / ".claude" / "settings.json", {"allowedMcpServers": [{"serverName": "y"}]})
    servers = {"x": NODE, "y": NODE, "z": NODE}
    claude_profile(
        home,
        settings={"allowedMcpServers": [{"serverName": "x"}]},
        state={"mcpServers": servers, "projects": {str(repo): {"mcpServers": servers}}},
    )
    assert _states(_collect(home)) == {
        "claude:claude:user:-:x": State.ACTIVE,
        # 프로젝트가 허용한 이름은 user 등록을 풀지 않는다
        "claude:claude:user:-:y": State.BLOCKED,
        "claude:claude:user:-:z": State.BLOCKED,
        f"claude:claude:local:{key}:x": State.ACTIVE,
        f"claude:claude:local:{key}:y": State.ACTIVE,
        f"claude:claude:local:{key}:z": State.BLOCKED,
    }


def test_judgement_uses_original_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    name, shown = "v\x1b", "v\\x1b"
    write_json(repo / ".mcp.json", {"mcpServers": {name: NODE}})
    record = {
        "mcpServers": {name: NODE},
        "disabledMcpServers": [name],
        "enabledMcpjsonServers": [name],
    }
    state = {"mcpServers": {name: NODE}, "projects": {str(repo): record}}
    user = f"claude:claude:user:-:{shown}"
    local = f"claude:claude:local:{key}:{shown}"
    project = f"claude:claude:project:{key}:{shown}"

    claude_profile(home, settings={}, state=state)
    inv = _collect(home)
    assert _states(inv) == {
        user: State.ACTIVE,
        local: State.DISABLED,
        project: State.ACTIVE,
    }
    assert _entry(inv, user).disabled_in == (str(repo),)

    claude_profile(home, settings={"deniedMcpServers": [{"serverName": name}]})
    assert set(_states(_collect(home)).values()) == {State.BLOCKED}
    # 화면용으로 바꾼 이름은 정책의 이름이 아니다
    claude_profile(home, settings={"deniedMcpServers": [{"serverName": shown}]})
    assert State.BLOCKED not in _states(_collect(home)).values()


# --- 관리형 설정


def test_managed_lists_and_servers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    for dirname in (".claude", ".claude-team"):
        claude_profile(home, dirname, settings={}, state={"mcpServers": {"x": NODE, "y": NODE}})
    managed = home / "_managed"
    write_json(managed / "managed-settings.json", {"deniedMcpServers": [{"serverName": "x"}]})
    write_json(managed / "managed-mcp.json", {"mcpServers": {"m": NODE}})
    inv = _collect(home)
    assert _states(inv) == {
        "claude:claude:user:-:x": State.BLOCKED,
        "claude:claude:user:-:y": State.ACTIVE,
        "claude:claude-team:user:-:x": State.BLOCKED,
        "claude:claude-team:user:-:y": State.ACTIVE,
        "claude:-:managed:-:m": State.ACTIVE,
    }
    assert _entry(inv, "claude:-:managed:-:m").source == str(managed / "managed-mcp.json")

    without = dataclasses.replace(InventoryPaths.for_home(home), managed_dir=None)
    assert _states(collect("s", paths=without)) == {
        f"claude:{profile}:user:-:{name}": State.ACTIVE
        for profile in ("claude", "claude-team")
        for name in ("x", "y")
    }


def test_managed_drop_ins_are_merged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # P6
    home = fake_home(tmp_path, monkeypatch)
    drop_in = home / "_managed" / "managed-settings.d"
    claude_profile(home, settings={}, state={"mcpServers": {n: NODE for n in "abc"}})
    write_json(
        home / "_managed" / "managed-settings.json", {"deniedMcpServers": [{"serverName": "a"}]}
    )
    write_json(drop_in / "10-x.json", {"deniedMcpServers": [{"serverName": "b"}]})
    write_json(drop_in / ".hidden.json", {"deniedMcpServers": [{"serverName": "c"}]})
    write_text(drop_in / "note.txt", "{")
    inv = _collect(home)
    assert {e.name: e.state for e in inv.entries} == {
        "a": State.BLOCKED,
        "b": State.BLOCKED,
        "c": State.ACTIVE,
    }
    assert inv.failures == ()
    write_text(drop_in / "20-y.json", "{")
    inv = _collect(home)
    assert {e.state for e in inv.entries} == {State.UNREADABLE}
    assert inv.failures == (ReadFailure(str(drop_in / "20-y.json"), "state", ("claude:",)),)


def test_managed_merge_rules() -> None:
    base = {
        "list": [1, {"a": 1}],
        "table": {"x": 1, "deep": {"list": [1], "kept": 0}},
        "value": 1,
        "managedMcpServers": {"same": {"command": "a", "env": {"A": "1"}}, "first": {}},
    }
    extra = {
        "list": [{"a": 1}, 2, 2],
        "table": {"y": 2, "deep": {"list": [2]}},
        "value": 2,
        "managedMcpServers": {"same": {"command": "b"}, "second": {}},
        "new": [3],
    }
    before = json.dumps([base, extra])
    assert _merge_settings(base, extra) == {
        "list": [1, {"a": 1}, 2],
        "table": {"x": 1, "y": 2, "deep": {"list": [1, 2], "kept": 0}},
        "value": 2,
        # 같은 이름의 서버는 키별로 섞지 않는다
        "managedMcpServers": {"same": {"command": "b"}, "first": {}, "second": {}},
        "new": [3],
    }
    assert json.dumps([base, extra]) == before


def test_managed_settings_define_servers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    base = home / "_managed" / "managed-settings.json"
    drop_in = home / "_managed" / "managed-settings.d"
    both = {"command": "one", "env": {"A": "1"}}
    write_json(base, {"managedMcpServers": {"kept": NODE, "same": both}})
    write_json(drop_in / "10-x.json", {"managedMcpServers": {"same": {"command": "two"}}})
    write_json(drop_in / "20-y.json", {"managedMcpServers": {"same": {"command": "three"}}})
    original = os.listdir
    # 폴더가 돌려주는 순서에 기대지 않는다
    monkeypatch.setattr(os, "listdir", lambda path: sorted(original(path), reverse=True))
    inv = _collect(home)
    assert {e.entry_id: (e.command, e.env_keys, e.source) for e in inv.entries} == {
        "claude:-:managed:-:kept": ("node", (), str(base)),
        "claude:-:managed:-:same": ("three", (), str(drop_in / "20-y.json")),
    }


def test_managed_mcp_wins_over_provided_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    managed = home / "_managed"
    remote = {"type": "http", "url": "https://mcp.example.com/"}
    names = ("same", "odd", "kept")
    provided = write_json(
        managed / "managed-settings.json", {"managedMcpServers": {n: remote for n in names}}
    )
    # 등록으로 볼 수 없는 값은 같은 이름을 가리지 않는다
    fixed = write_json(managed / "managed-mcp.json", {"mcpServers": {"same": NODE, "odd": 1}})
    inv = _collect(home)
    assert {e.name: (e.transport, e.source, len(e.launch_fps)) for e in inv.entries} == {
        "same": ("stdio", str(fixed), 1),
        "odd": ("http", str(provided), 1),
        "kept": ("http", str(provided), 1),
    }


def test_managed_servers_follow_managed_lists_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    managed = home / "_managed"
    write_json(
        managed / "managed-settings.json",
        {
            "deniedMcpServers": [{"serverName": "bad"}],
            "allowedMcpServers": [],
            "managedMcpServers": {"defined": NODE},
        },
    )
    write_json(managed / "managed-mcp.json", {"mcpServers": {"bad": NODE, "good": NODE}})
    denied = [{"serverName": "good"}, {"serverName": "defined"}]
    claude_profile(
        home, settings={"deniedMcpServers": denied}, state={"mcpServers": {"u": NODE}}
    )
    assert {e.entry_id: (e.state, e.blocked_by) for e in _collect(home).entries} == {
        "claude:-:managed:-:bad": (State.BLOCKED, ("deny:name",)),
        # 허용 목록과 프로필의 차단은 관리형 서버에 쓰지 않는다
        "claude:-:managed:-:good": (State.ACTIVE, ()),
        "claude:-:managed:-:defined": (State.ACTIVE, ()),
        "claude:claude:user:-:u": (State.BLOCKED, ("allowlist",)),
    }


def test_managed_failure_covers_every_claude_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    write_json(repo / ".mcp.json", {"mcpServers": {"p": NODE}})
    claude_profile(
        home,
        settings={},
        state={"mcpServers": {"u": NODE}, "projects": {str(repo): {"mcpServers": {"l": NODE}}}},
    )
    managed = home / "_managed"
    base = write_text(managed / "managed-settings.json", "{")
    drop_in = write_json(managed / "managed-settings.d" / "10-x.json", [])
    good = {"managedMcpServers": {"defined": NODE}}
    write_json(managed / "managed-settings.d" / "20-y.json", good)
    write_json(managed / "managed-mcp.json", {"mcpServers": {"m": NODE}})
    inv = _collect(home)
    assert _states(inv) == {
        "claude:-:managed:-:defined": State.UNREADABLE,
        "claude:-:managed:-:m": State.UNREADABLE,
        "claude:claude:user:-:u": State.UNREADABLE,
        f"claude:claude:local:{key}:l": State.UNREADABLE,
        f"claude:claude:project:{key}:p": State.UNREADABLE,
    }
    assert set(inv.failures) == {
        ReadFailure(str(path), "state", ("claude:",)) for path in (base, drop_in)
    }


def test_unlistable_drop_in_folder_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    folder = write_text(home / "_managed" / "managed-settings.d", "")
    inv = _collect(home)
    assert _states(inv) == {"claude:claude:user:-:u": State.UNREADABLE}
    assert inv.failures == (ReadFailure(str(folder), "state", ("claude:",)),)


def test_self_referring_drop_in_link_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    folder = home / "_managed" / "managed-settings.d"
    folder.parent.mkdir()
    folder.symlink_to(folder)
    inv = _collect(home)
    assert _states(inv) == {"claude:claude:user:-:u": State.UNREADABLE}
    assert inv.failures == (ReadFailure(str(folder), "state", ("claude:",)),)


@needs_permissions
def test_drop_in_link_into_closed_folder_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    closed = home / "closed"
    (closed / "d").mkdir(parents=True)
    folder = home / "_managed" / "managed-settings.d"
    folder.parent.mkdir()
    folder.symlink_to(closed / "d")
    closed.chmod(0)
    try:
        inv = _collect(home)
    finally:
        closed.chmod(0o700)
    assert _states(inv) == {"claude:claude:user:-:u": State.UNREADABLE}
    assert inv.failures == (ReadFailure(str(folder), "state", ("claude:",)),)


def test_dangling_drop_in_link_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    folder = home / "_managed" / "managed-settings.d"
    folder.parent.mkdir()
    folder.symlink_to(home / "gone")
    inv = _collect(home)
    assert _states(inv) == {"claude:claude:user:-:u": State.ACTIVE}
    assert inv.failures == ()


def test_managed_mcp_failure_hides_only_its_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    managed = home / "_managed"
    write_json(managed / "managed-settings.json", {"managedMcpServers": {"defined": NODE}})
    broken = write_text(managed / "managed-mcp.json", "{")
    inv = _collect(home)
    assert _states(inv) == {
        "claude:-:managed:-:defined": State.ACTIVE,
        "claude:claude:user:-:u": State.ACTIVE,
    }
    assert inv.failures == (ReadFailure(str(broken), "source", ("claude:-:managed:",)),)


def test_deeply_nested_managed_settings_do_not_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    # 3.11 은 JSON 읽기에서, 3.12 부터는 두 파일을 합칠 때 호출 깊이가 넘친다
    nested = '{"a":' * 1200 + "1" + "}" * 1200
    write_text(home / "_managed" / "managed-settings.json", nested)
    second = write_text(home / "_managed" / "managed-settings.d" / "10-x.json", nested)
    inv = _collect(home)
    assert _states(inv) == {"claude:claude:user:-:u": State.UNREADABLE}
    assert ReadFailure(str(second), "state", ("claude:",)) in inv.failures


# --- 끔 기록과 .mcp.json 승인


def test_disabled_in_comes_from_toggle_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # P3
    home = fake_home(tmp_path, monkeypatch)
    a, _ = _repo(home, "a")
    b, key_b = _repo(home, "b")
    write_json(b / ".claude" / "settings.json", {"deniedMcpServers": [{"serverName": "v"}]})
    claude_profile(
        home,
        settings={},
        state={
            "mcpServers": {"v": NODE},
            "projects": {
                str(a): {"disabledMcpServers": ["v"]},
                str(b): {"mcpServers": {"v": NODE}},
            },
        },
    )
    inv = _collect(home)
    user = _entry(inv, "claude:claude:user:-:v")
    assert (user.state, user.disabled_in) == (State.ACTIVE, (str(a),))
    # 프로젝트 설정의 차단은 그 프로젝트의 등록에도 세지 않는다 (D22)
    assert _entry(inv, f"claude:claude:local:{key_b}:v").state is State.ACTIVE


def test_toggle_is_recorded_per_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D24
    home = fake_home(tmp_path, monkeypatch)
    repo, wt = make_worktree(tmp_path)
    claude_profile(
        home,
        settings={},
        state={
            "mcpServers": {"v": NODE},
            "projects": {str(repo): {}, str(wt): {"disabledMcpServers": ["v"]}},
        },
    )
    inv = _collect(home)
    assert inv.entries[0].disabled_in == (str(wt),)
    assert inv.claude_project_paths["claude"] == {str(repo), str(wt)}
    shutil.rmtree(wt)
    inv = _collect(home)
    assert inv.entries[0].disabled_in == ()
    assert inv.claude_project_paths["claude"] == {str(repo)}


@pytest.mark.parametrize(
    ("toggle", "hit"),
    [(["v"], True), ([1, None, ["v"], {"v": 1}, "v"], True), ("v", False), ({"v": True}, False)],
)
def test_toggle_reads_only_names_in_a_list(
    toggle: object, hit: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    record = {"mcpServers": {"v": NODE}, "disabledMcpServers": toggle}
    claude_profile(
        home, settings={}, state={"mcpServers": {"v": NODE}, "projects": {str(repo): record}}
    )
    inv = _collect(home)
    assert _entry(inv, "claude:claude:user:-:v").disabled_in == ((str(repo),) if hit else ())
    local = _entry(inv, f"claude:claude:local:{key}:v")
    assert local.state is (State.DISABLED if hit else State.ACTIVE)
    assert local.disabled_in == ()


def test_mcpjson_pending_rejected_active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, _ = _repo(home)
    names = ("waiting", "refused", "approved")
    write_json(repo / ".mcp.json", {"mcpServers": {n: NODE for n in names}})
    write_json(
        repo / ".claude" / "settings.local.json", {"disabledMcpjsonServers": ["refused"]}
    )
    claude_profile(
        home,
        settings={},
        state={"projects": {str(repo): {"enabledMcpjsonServers": ["approved"]}}},
    )
    assert {e.name: e.state for e in _collect(home).entries} == {
        "waiting": State.PENDING,
        "refused": State.REJECTED,
        "approved": State.ACTIVE,
    }


@pytest.mark.parametrize(
    ("record", "state"),
    [
        ({"enabledMcpjsonServers": ["p"]}, State.ACTIVE),
        ({"disabledMcpjsonServers": ["p"]}, State.REJECTED),
    ],
)
@pytest.mark.parametrize("place", ["profile", "settings.json", "settings.local.json", "state"])
def test_mcpjson_approval_is_read_from_every_place(
    place: str,
    record: dict[str, Any],
    state: State,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    write_json(repo / ".mcp.json", {"mcpServers": {"p": NODE}})
    if place.startswith("settings"):
        write_json(repo / ".claude" / place, record)
    claude_profile(
        home,
        settings=record if place == "profile" else {},
        state={"projects": {str(repo): record if place == "state" else {}}},
    )
    assert _states(_collect(home)) == {f"claude:claude:project:{key}:p": state}


# --- 플러그인


def test_vanta_plugin_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={"enabledPlugins": {VANTA_PLUGIN: True, "other@x": True}})
    assert _collect(home).plugins == (
        PluginFact(
            client="claude",
            profile="claude",
            plugin_id=VANTA_PLUGIN,
            enabled=True,
            scope="user",
            project=None,
            source=str(home / ".claude" / "settings.json"),
        ),
    )


def test_plugin_facts_by_scope_and_deciding_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, _ = _repo(home)
    managed = home / "_managed" / "managed-settings.json"
    drop_in = home / "_managed" / "managed-settings.d" / "10-x.json"
    write_json(managed, {"enabledPlugins": {"vanta@a": False, "vanta@b": True}})
    write_json(drop_in, {"enabledPlugins": {"vanta@a": True}})
    # 참·거짓이 아닌 값은 bool 로 바꿔 읽는다
    profile = {"Vanta@A": ["1.0"], "vanta@\x1b": None, "my-vanta@x": True, "vanta": True}
    shared = repo / ".claude" / "settings.json"
    local = repo / ".claude" / "settings.local.json"
    write_json(shared, {"enabledPlugins": {"vanta@a": True, "vanta@b": True}})
    write_json(local, {"enabledPlugins": {"vanta@a": False}})
    folder = claude_profile(
        home, settings={"enabledPlugins": profile}, state={"projects": {str(repo): {}}}
    )
    user = folder / "settings.json"
    found = [
        (p.profile, p.scope, p.project, p.plugin_id, p.enabled, p.source)
        for p in _collect(home).plugins
    ]
    assert found == [
        ("-", "managed", None, "vanta@a", True, str(drop_in)),
        ("-", "managed", None, "vanta@b", True, str(managed)),
        ("claude", "user", None, "Vanta@A", True, str(user)),
        ("claude", "user", None, "vanta@\\x1b", False, str(user)),
        # settings.local.json 이 settings.json 을 이긴다
        ("claude", "project", str(repo), "vanta@a", False, str(local)),
        ("claude", "project", str(repo), "vanta@b", True, str(shared)),
    ]


def test_home_as_project_does_not_repeat_user_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_json(home / ".mcp.json", {"mcpServers": {"p": NODE}})
    # 홈의 settings.local.json 은 두 프로필 모두에게 프로젝트 설정이다
    write_json(home / ".claude" / "settings.local.json", {"enabledMcpjsonServers": ["p"]})
    state: dict[str, Any] = {"projects": {str(home): {}}}
    folder = claude_profile(home, settings={"enabledPlugins": {VANTA_PLUGIN: True}}, state=state)
    claude_profile(home, ".claude-team", settings={}, state=state)
    inv = _collect(home)
    assert [(p.profile, p.scope, p.project) for p in inv.plugins] == [
        ("claude", "user", None),
        ("claude-team", "project", str(home)),
    ]
    assert _states(inv) == {
        f"claude:{profile}:project:{home}:p": State.ACTIVE for profile in ("claude", "claude-team")
    }

    broken = write_text(folder / "settings.json", "{")
    assert _collect(home).failures == (
        ReadFailure(
            str(broken),
            "state",
            (
                "claude:claude:",
                f"claude:claude-team:local:{home}:",
                f"claude:claude-team:project:{home}:",
            ),
        ),
    )


# --- 읽기 실패


def test_settings_retry_then_ok_and_then_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D11
    home = fake_home(tmp_path, monkeypatch)
    prof = claude_profile(home, settings={}, state={"mcpServers": {"vanta": {"command": "x"}}})
    (prof / "settings.json").write_text("{")

    def repair(_: float) -> None:
        write_json(prof / "settings.json", {})

    assert _collect(home, sleep=repair).entries[0].state is State.ACTIVE
    (prof / "settings.json").write_text("{")
    inv = _collect(home)
    assert inv.entries[0].state is State.UNREADABLE
    assert inv.failures == (
        ReadFailure(str(prof / "settings.json"), "state", ("claude:claude:",)),
    )


def test_truncated_claude_json_is_source_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # Review Focus 5
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={})
    (home / ".claude.json").write_text('{"mcpServers": {')
    inv = _collect(home)
    assert inv.entries == ()
    assert inv.failures == (
        ReadFailure(
            str(home / ".claude.json"), "source", ("claude:claude:", "cursor:-:project:")
        ),
    )
    assert inv.claude_project_paths == {"claude": frozenset()}


def test_profile_settings_failure_covers_only_that_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    write_json(repo / ".mcp.json", {"mcpServers": {"p": NODE}})
    state = {
        "mcpServers": {"u": NODE},
        "projects": {str(repo): {"mcpServers": {"l": NODE}, "disabledMcpServers": ["u"]}},
    }
    for dirname in (".claude", ".claude-team"):
        claude_profile(home, dirname, settings={}, state=state)
    # 관리형 차단에 맞더라도 판정을 보류하면 사유를 적지 않는다
    write_json(
        home / "_managed" / "managed-settings.json", {"deniedMcpServers": [{"serverName": "u"}]}
    )
    write_text(home / ".claude" / "settings.json", "{")
    inv = _collect(home)
    assert _states(inv) == {
        "claude:claude:user:-:u": State.UNREADABLE,
        f"claude:claude:local:{key}:l": State.UNREADABLE,
        f"claude:claude:project:{key}:p": State.UNREADABLE,
        "claude:claude-team:user:-:u": State.BLOCKED,
        f"claude:claude-team:local:{key}:l": State.ACTIVE,
        f"claude:claude-team:project:{key}:p": State.PENDING,
    }
    held = _entry(inv, "claude:claude:user:-:u")
    # 끔 기록은 .claude.json 에 있어 그대로 안다
    assert (held.blocked_by, held.disabled_in) == ((), (str(repo),))


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_project_settings_failure_covers_only_that_project(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    a, key_a = _repo(home, "a")
    b, key_b = _repo(home, "b")
    for repo in (a, b):
        write_json(repo / ".mcp.json", {"mcpServers": {"p": NODE}})
    broken = write_text(a / ".claude" / name, "{")
    record = {"mcpServers": {"l": NODE}, "enabledMcpjsonServers": ["p"]}
    claude_profile(
        home,
        settings={},
        state={"mcpServers": {"u": NODE}, "projects": {str(a): record, str(b): record}},
    )
    inv = _collect(home)
    local, project = f"claude:claude:local:{key_a}:", f"claude:claude:project:{key_a}:"
    assert _states(inv) == {
        "claude:claude:user:-:u": State.ACTIVE,
        f"{local}l": State.UNREADABLE,
        f"{project}p": State.UNREADABLE,
        f"claude:claude:local:{key_b}:l": State.ACTIVE,
        f"claude:claude:project:{key_b}:p": State.ACTIVE,
    }
    assert inv.failures == (ReadFailure(str(broken), "state", (local, project)),)


def test_failure_is_one_per_file_with_every_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    broken = write_text(repo / ".mcp.json", "{")
    # 같은 폴더를 다르게 적은 경로가 같은 접두사를 한 번 더 만든다
    state = {"projects": {str(repo): {"mcpServers": {"l": NODE}}, f"{repo}/": {}}}
    for dirname in (".claude", ".claude-team"):
        claude_profile(home, dirname, settings={}, state=state)
    sleeps: list[float] = []
    inv = _collect(home, sleep=sleeps.append)
    prefixes = (f"claude:claude:project:{key}:", f"claude:claude-team:project:{key}:")
    assert inv.failures == (ReadFailure(str(broken), "source", prefixes),)
    assert sleeps == [0.05]
    assert set(_states(inv).values()) == {State.ACTIVE}


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b'{"mcpServers": {"u": {"command": "\xff"}}}',
        b"[]",
        b"null",
        b'{"a":' * 100_000 + b"1" + b"}" * 100_000,
    ],
    ids=["empty", "utf-8", "list", "null", "nested"],
)
def test_unusable_content_is_read_again_once(
    content: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    path = home / ".claude.json"
    good = path.read_bytes()
    path.write_bytes(content)
    sleeps: list[float] = []
    inv = _collect(home, sleep=sleeps.append, retry_delay=0.2)
    assert (inv.entries, sleeps) == ((), [0.2])
    prefixes = ("claude:claude:", "cursor:-:project:")
    assert inv.failures == (ReadFailure(str(path), "source", prefixes),)

    def repair(_: float) -> None:
        path.write_bytes(good)

    inv = _collect(home, sleep=repair)
    assert (list(_states(inv)), inv.failures) == (["claude:claude:user:-:u"], ())


def test_bom_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"u": NODE}})
    path = home / ".claude.json"
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    inv = _collect(home)
    assert (list(_states(inv)), inv.failures) == (["claude:claude:user:-:u"], ())


@pytest.mark.parametrize("kind", ["folder", "fifo"])
def test_special_file_fails_without_opening(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    target = repo / ".mcp.json"
    if kind == "fifo":
        os.mkfifo(target)
    else:
        target.mkdir()
    claude_profile(home, settings={}, state={"projects": {str(repo): {}}})
    _refuse_open(monkeypatch, target)
    sleeps: list[float] = []
    inv = _collect(home, sleep=sleeps.append)
    assert inv.failures == (
        ReadFailure(str(target), "source", (f"claude:claude:project:{key}:",)),
    )
    assert sleeps == []


@needs_permissions
def test_permission_errors_are_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    claude_profile(home, settings={}, state={"projects": {str(repo): {}}})
    # 열 수 없는 파일, 안을 볼 수 없는 폴더(stat 부터 실패한다)
    closed = write_json(repo / ".mcp.json", {})
    closed.chmod(0)
    folders = [repo / ".claude", home / "_managed"]
    for folder in folders:
        folder.mkdir()
        folder.chmod(0)
    sleeps: list[float] = []
    try:
        inv = _collect(home, sleep=sleeps.append)
    finally:
        for folder in folders:
            folder.chmod(0o700)
    local, project = f"claude:claude:local:{key}:", f"claude:claude:project:{key}:"
    assert set(inv.failures) == {
        ReadFailure(str(home / "_managed" / "managed-settings.json"), "state", ("claude:",)),
        ReadFailure(
            str(home / "_managed" / "managed-mcp.json"), "source", ("claude:-:managed:",)
        ),
        ReadFailure(str(repo / ".claude" / "settings.json"), "state", (local, project)),
        ReadFailure(str(repo / ".claude" / "settings.local.json"), "state", (local, project)),
        ReadFailure(str(closed), "source", (project,)),
    }
    assert len(sleeps) == len(inv.failures)


def test_missing_files_are_not_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, _ = _repo(home)
    # 폴더 자리에 파일이 있으면 그 아래 설정은 없는 것이다
    write_text(repo / ".claude", "")
    write_text(home / "_managed", "")
    claude_profile(home, settings={}, state={"projects": {str(repo): {}}})
    claude_profile(home, ".claude-team", settings={"enabledPlugins": {VANTA_PLUGIN: True}})
    sleeps: list[float] = []
    inv = _collect(home, sleep=sleeps.append)
    assert (inv.entries, inv.failures, sleeps) == ((), (), [])
    assert inv.claude_project_paths == {
        "claude": frozenset({str(repo)}),
        "claude-team": frozenset(),
    }
    assert [p.profile for p in inv.plugins] == ["claude-team"]


def test_file_replaced_while_reading_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    folder = claude_profile(
        home, ".claude-team", settings={}, state={"mcpServers": {"u": NODE}}
    )
    path = folder / ".claude.json"
    content = path.read_bytes()
    original = os.stat
    removed: list[str] = []

    def stat_then_remove(target: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = original(target, *args, **kwargs)
        if str(target) == str(path) and not removed:
            removed.append(str(path))
            path.unlink()
        return result

    def restore(_: float) -> None:
        path.write_bytes(content)

    monkeypatch.setattr(os, "stat", stat_then_remove)
    inv = _collect(home, sleep=restore)
    assert removed == [str(path)]
    assert (list(_states(inv)), inv.failures) == (["claude:claude-team:user:-:u"], ())


def test_file_deleted_before_second_read_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={})
    path = write_text(home / ".claude.json", "{")

    def delete(_: float) -> None:
        path.unlink()

    inv = _collect(home, sleep=delete)
    assert (inv.entries, inv.failures) == ((), ())
    assert not path.exists()


def test_more_profiles_do_not_read_a_project_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, _ = _repo(home)
    script = write_text(repo / "bin" / "srv.sh", "echo\n")
    mcpjson = write_json(repo / ".mcp.json", {"mcpServers": {"p": {"command": str(script)}}})
    settings = [
        write_json(repo / ".claude" / name, {})
        for name in ("settings.json", "settings.local.json")
    ]
    state: dict[str, Any] = {"projects": {str(repo): {}}}
    claude_profile(home, settings={}, state=state)
    seen = spy_paths(monkeypatch)
    assert len(_collect(home).entries) == 1
    once = [p for p in seen if p.startswith(str(repo))]
    assert {str(p) for p in (repo, repo / ".git", script, mcpjson, *settings)} <= set(once)

    claude_profile(home, ".claude-team", settings={}, state=state)
    seen.clear()
    assert len(_collect(home).entries) == 2
    assert [p for p in seen if p.startswith(str(repo))] == once


# --- 프로젝트 경로


def test_protected_project_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D17
    home = fake_home(tmp_path, monkeypatch)
    repo, _ = _repo(home)
    protected = home / "Documents" / "r"
    (protected / ".git").mkdir(parents=True)
    write_json(protected / ".mcp.json", {"mcpServers": {"p": NODE}})
    write_json(protected / ".claude" / "settings.json", {"allowedMcpServers": []})
    claude_profile(
        home,
        settings={},
        state={"projects": {str(protected): {"mcpServers": {"l": NODE}}, str(repo): {}}},
    )
    seen = spy_paths(monkeypatch)
    inv = _collect(home)
    assert _states(inv) == {f"claude:claude:local:{protected}:l": State.ACTIVE}
    assert (inv.entries[0].project_key, inv.entries[0].project_paths) == (
        str(protected),
        (str(protected),),
    )
    assert inv.skipped_paths == (str(protected),)
    assert inv.claude_project_paths == {"claude": frozenset({str(protected), str(repo)})}
    assert str(repo / ".mcp.json") in seen
    assert not [p for p in seen if "Documents" in p]


def test_skipped_project_is_judged_without_its_own_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    outside = "/nowhere/r"
    record = {
        "mcpServers": {name: NODE for name in "abcd"},
        "disabledMcpServers": ["c", "u"],
    }
    claude_profile(
        home,
        settings={"deniedMcpServers": [{"serverName": "a"}]},
        state={"mcpServers": {"u": NODE}, "projects": {outside: record}},
    )
    write_json(
        home / "_managed" / "managed-settings.json", {"deniedMcpServers": [{"serverName": "b"}]}
    )
    inv = _collect(home)
    assert _states(inv) == {
        "claude:claude:user:-:u": State.ACTIVE,
        f"claude:claude:local:{outside}:a": State.BLOCKED,
        f"claude:claude:local:{outside}:b": State.BLOCKED,
        f"claude:claude:local:{outside}:c": State.DISABLED,
        f"claude:claude:local:{outside}:d": State.ACTIVE,
    }
    assert _entry(inv, "claude:claude:user:-:u").disabled_in == (outside,)


def test_skipped_paths_are_sorted_and_unique(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    known = {".claude": ("/nowhere/b", "/nowhere/c"), ".claude-team": ("/nowhere/a", "/nowhere/b")}
    for dirname, paths in known.items():
        claude_profile(home, dirname, settings={}, state={"projects": {p: {} for p in paths}})
    inv = _collect(home)
    assert inv.skipped_paths == ("/nowhere/a", "/nowhere/b", "/nowhere/c")
    assert inv.claude_project_paths == {
        "claude": frozenset(known[".claude"]),
        "claude-team": frozenset(known[".claude-team"]),
    }


def test_worktrees_merge_into_one_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D12
    home = fake_home(tmp_path, monkeypatch)
    repo, wt = make_worktree(tmp_path)
    for folder in (repo, wt):
        write_json(folder / ".mcp.json", {"mcpServers": {"p": NODE}})
    claude_profile(
        home,
        settings={},
        state={"projects": {str(repo): {}, str(wt): {"enabledMcpjsonServers": ["p"]}}},
    )
    (merged,) = _collect(home).entries
    assert merged.entry_id == f"claude:claude:project:{(repo / '.git').resolve()}:p"
    assert merged.project_paths == (str(repo), str(wt))
    # 한 경로에서라도 승인됐으면 켜진 것이다
    assert merged.state is State.ACTIVE


def test_missing_project_dir_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    gone = home / "dev" / "gone"
    not_folder = write_text(home / "dev" / "file", "")
    record = {"mcpServers": {"l": NODE}, "disabledMcpServers": ["u"]}
    claude_profile(
        home,
        settings={},
        state={
            "mcpServers": {"u": NODE},
            # 파일 아래 경로는 NotADirectoryError 다
            "projects": {str(gone): record, str(not_folder): record, f"{not_folder}/x": record},
        },
    )
    inv = _collect(home)
    # 없는 프로젝트는 읽기 실패가 아니다
    assert inv.failures == ()
    assert _states(inv) == {"claude:claude:user:-:u": State.ACTIVE}
    assert inv.entries[0].disabled_in == ()
    assert (inv.claude_project_paths, inv.skipped_paths) == ({"claude": frozenset()}, ())


@needs_permissions
def test_project_below_closed_folder_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    projects = {str(repo): {"mcpServers": {"l": NODE}}}
    for dirname in (".claude", ".claude-team"):
        claude_profile(
            home, dirname, settings={}, state={"mcpServers": {"u": NODE}, "projects": projects}
        )
    repo.parent.chmod(0)
    try:
        closed = _collect(home)
    finally:
        repo.parent.chmod(0o700)
    assert list(_states(closed)) == [
        "claude:claude-team:user:-:u",
        "claude:claude:user:-:u",
    ]
    assert closed.failures == (
        ReadFailure(
            str(repo),
            "source",
            (
                "claude:claude:local:",
                "claude:claude:project:",
                "cursor:-:project:",
                "claude:claude-team:local:",
                "claude:claude-team:project:",
            ),
        ),
    )
    assert closed.claude_project_paths == {"claude": frozenset(), "claude-team": frozenset()}
    assert f"claude:claude:local:{key}:l" in _states(_collect(home))


# --- 이상한 모양과 결과의 순서


@pytest.mark.parametrize("bad", [[], ["x"], "x", 1, True, None])
def test_wrong_shapes_are_skipped_one_by_one(
    bad: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home, "repo")
    other, key_other = _repo(home, "other")
    for folder in (repo, other):
        write_json(folder / ".mcp.json", {"mcpServers": {"p": NODE, "bad": bad}})
    write_json(other / ".claude" / "settings.json", {"enabledPlugins": bad})
    claude_profile(
        home,
        settings={"enabledPlugins": bad, "deniedMcpServers": bad},
        state={
            "mcpServers": {"u": NODE, "bad": bad, "empty": {}},
            "projects": {
                str(repo): bad,
                str(other): {
                    "mcpServers": bad,
                    "disabledMcpServers": bad,
                    "enabledMcpjsonServers": bad,
                },
            },
        },
    )
    claude_profile(home, ".claude-team", settings={}, state={"mcpServers": bad, "projects": bad})
    managed = home / "_managed"
    write_json(
        managed / "managed-settings.json", {"managedMcpServers": bad, "enabledPlugins": bad}
    )
    write_json(managed / "managed-mcp.json", {"mcpServers": bad})
    inv = _collect(home)
    assert _states(inv) == {
        "claude:claude:user:-:u": State.ACTIVE,
        f"claude:claude:project:{key}:p": State.PENDING,
        f"claude:claude:project:{key_other}:p": State.PENDING,
    }
    assert (inv.plugins, inv.failures) == ((), ())
    assert inv.claude_project_paths == {
        "claude": frozenset({str(repo), str(other)}),
        "claude-team": frozenset(),
    }


def test_odd_characters_do_not_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    odd = "a\x1b\ud800"
    raw = {
        "command": f"/nowhere/{odd}",
        "args": [odd, {"k": [odd]}],
        "env": {odd: odd},
        "url": odd,
        "headers": {odd: odd},
    }
    record = {"mcpServers": {"l": raw}}
    ignored = {f"{home}/a\0b": record, f"{home}/{odd}": record}
    claude_profile(
        home,
        settings={"deniedMcpServers": [{"serverCommand": [odd]}, {"serverUrl": odd}]},
        state={"mcpServers": {odd: raw}, "projects": {**ignored, "": record, "rel/r": record}},
    )
    inv = _collect(home)
    assert {(e.scope, e.name, e.state) for e in inv.entries} == {
        ("user", "a\\x1b\\ud800", State.ACTIVE),
        ("local", "l", State.ACTIVE),
    }
    assert inv.skipped_paths == ("", "rel/r")
    # NUL·서로게이트가 든 경로는 있을 수 없으므로 없는 프로젝트다
    assert inv.failures == ()


def _reversed_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _reversed_keys(value[key]) for key in reversed(value)}
    return value


def test_result_does_not_depend_on_key_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    projects: dict[str, Any] = {}
    for name in ("a", "b"):
        repo, _ = _repo(home, name)
        write_text(repo / ".mcp.json", "{")
        projects[str(repo)] = {
            "mcpServers": {"l1": NODE, "l2": NODE},
            "disabledMcpServers": ["u1"],
        }
        projects[f"/nowhere/{name}"] = {}
    settings = {"enabledPlugins": {"vanta@a": True, "vanta@b": True}}
    state = {"mcpServers": {"u1": NODE, "u2": NODE}, "projects": projects}
    for dirname in (".claude", ".claude-team"):
        claude_profile(home, dirname, settings=settings, state=state)
    first = _collect(home)
    ids = [e.entry_id for e in first.entries]
    assert len(ids) == 12 and ids == sorted(ids)
    assert first.skipped_paths == ("/nowhere/a", "/nowhere/b")
    toggled = _entry(first, "claude:claude:user:-:u1").disabled_in
    assert toggled == (str(home / "dev" / "a"), str(home / "dev" / "b"))

    for dirname in (".claude", ".claude-team"):
        claude_profile(
            home, dirname, settings=_reversed_keys(settings), state=_reversed_keys(state)
        )
    assert _collect(home) == first
