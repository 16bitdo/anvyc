"""Codex·Cursor·Claude Desktop 의 MCP 등록 읽기와 수집 전체의 성질."""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest

from anvyc.core import mcp_facts, mcp_inventory, mcp_projects
from anvyc.core.mcp_inventory import InventoryPaths, collect
from anvyc.core.mcp_model import OFF_STATES, Inventory, McpEntry, ReadFailure, State
from tests.unit._mcp_env import (
    CODEX,
    OP_REF,
    PLANTED,
    block_exec,
    claude_profile,
    fake_home,
    full_fixture,
    make_worktree,
    spy_paths,
    tree_digest,
    write_json,
    write_text,
)

NODE: dict[str, Any] = {"command": "node"}
SERVER = '[mcp_servers.{}]\ncommand = "x"\n'
LOST = "cursor:-:project:"

needs_permissions = pytest.mark.skipif(
    os.geteuid() == 0, reason="root 는 권한과 무관하게 읽는다"
)


def _collect(home: Path, *, codex_home: Path | None = None, **options: Any) -> Inventory:
    options.setdefault("sleep", lambda _: None)
    paths = dataclasses.replace(InventoryPaths.for_home(home), codex_home=codex_home)
    return collect("s", paths=paths, **options)


def _ids(inv: Inventory) -> list[str]:
    return [e.entry_id for e in inv.entries]


def _by_id(inv: Inventory) -> dict[str, McpEntry]:
    return {e.entry_id: e for e in inv.entries}


def _trust(*paths: object) -> str:
    return "".join(f'[projects."{p}"]\ntrust_level = "trusted"\n' for p in paths)


def _codex(folder: Path, *names: str, trusted: tuple[object, ...] = ()) -> Path:
    body = "".join(SERVER.format(n) for n in names) + _trust(*trusted)
    return write_text(folder / "config.toml", body)


def _cursor(folder: Path, *names: str) -> Path:
    servers = {n: NODE for n in names}
    return write_json(folder / ".cursor" / "mcp.json", {"mcpServers": servers})


def _repo(home: Path, name: str = "repo") -> tuple[Path, str]:
    repo = home / "dev" / name
    (repo / ".git").mkdir(parents=True)
    return repo, str((repo / ".git").resolve())


# --- Codex


def test_codex_user_project_and_trust(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    trusted = home / "dev" / "t"
    untrusted = home / "dev" / "u"
    _codex(trusted / ".codex", "p")
    _codex(untrusted / ".codex", "q")
    write_text(
        home / ".codex" / "config.toml",
        CODEX + _trust(trusted) + f'[projects."{untrusted}"]\ntrust_level = "untrusted"\n',
    )
    by_id = _by_id(_collect(home))
    vanta = by_id["codex:codex:user:-:vanta"]
    assert (vanta.state, vanta.blocked_by, vanta.vanta_related) == (
        State.DISABLED,
        ("enabled=false",),
        True,
    )
    anvyc = by_id["codex:codex:user:-:anvyc"]
    assert (anvyc.state, anvyc.blocked_by, anvyc.env_passthrough) == (State.ACTIVE, (), ("A", "B"))
    assert "TOK" in by_id["codex:codex:user:-:remote"].header_keys
    project = by_id[f"codex:codex:project:{trusted}:p"]
    assert (project.state, project.project_paths, project.source) == (
        State.ACTIVE,
        (str(trusted),),
        str(trusted / ".codex" / "config.toml"),
    )
    assert not [i for i in by_id if i.endswith(":q")]


def test_codex_home_duplicate_is_read_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # Review Focus 4
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".codex" / "config.toml", CODEX)
    (home / "codex-link").symlink_to(home / ".codex")
    for target in (home / ".codex", home / "codex-link"):
        ids = _ids(_collect(home, codex_home=target))
        assert len(ids) == len(set(ids)) == 3


def test_every_codex_home_is_a_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    _codex(home / ".codex", "a")
    _codex(home / ".codex-work", "b")
    # config.toml 이 없는 폴더와 같은 이름의 파일은 Codex 홈이 아니다
    (home / ".codex-empty").mkdir()
    write_text(home / ".codex-note", "x")
    _codex(home / "not-codex", "c")
    inv = _collect(home)
    assert _ids(inv) == ["codex:codex-work:user:-:b", "codex:codex:user:-:a"]
    assert inv.failures == ()


def test_codex_home_variable_adds_a_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    _codex(home / ".codex", "a")
    outside = tmp_path / "opt" / "codex-ci"
    _codex(outside, "b")
    inv = _collect(home, codex_home=outside)
    assert _ids(inv) == ["codex:codex-ci:user:-:b", "codex:codex:user:-:a"]
    assert inv.skipped_paths == ()
    empty = tmp_path / "opt" / "empty"
    empty.mkdir()
    inv = _collect(home, codex_home=empty)
    assert (_ids(inv), inv.failures) == (["codex:codex:user:-:a"], ())


def test_same_codex_profile_name_uses_full_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    _codex(home / ".codex", "a")
    other = tmp_path / "opt" / "codex"
    _codex(other, "a")
    assert set(_ids(_collect(home, codex_home=other))) == {
        "codex:codex:user:-:a",
        f"codex:{other}:user:-:a",
    }


@pytest.mark.parametrize("relative", [False, True])
def test_protected_codex_home_is_not_opened(
    relative: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D17
    home = fake_home(tmp_path, monkeypatch)
    folder = home / "Documents" / "c"
    _codex(folder, "a")
    monkeypatch.chdir(folder.parent)
    seen = spy_paths(monkeypatch)
    inv = _collect(home, codex_home=Path("c") if relative else folder)
    assert inv.entries == ()
    # 상대 경로는 작업 폴더 기준의 절대 경로로 판정하고 남긴다
    assert inv.skipped_paths == (os.path.abspath(folder.name) if relative else str(folder),)
    assert not [p for p in seen if p.endswith(("config.toml", "/c")) or p == "c"]


def test_codex_skipped_and_missing_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    protected = home / "Documents" / "r"
    _codex(protected / ".codex", "p")
    _cursor(protected, "c")
    gone = home / "dev" / "gone"
    untrusted = "/nowhere/untrusted"
    claude_profile(home, settings={}, state={"projects": {"/nowhere/b": {}}})
    _codex(home / ".codex", trusted=(protected, "/nowhere/b", "/nowhere/a", gone))
    with (home / ".codex" / "config.toml").open("a") as handle:
        handle.write(f'[projects."{untrusted}"]\ntrust_level = "untrusted"\n')
    seen = spy_paths(monkeypatch)
    inv = _collect(home)
    assert inv.entries == ()
    assert inv.skipped_paths == tuple(sorted({str(protected), "/nowhere/a", "/nowhere/b"}))
    assert str(gone) in seen
    assert not [p for p in seen if "Documents" in p]


@pytest.mark.parametrize("value", ["true", '"false"', "0"])
def test_only_boolean_false_disables(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".codex" / "config.toml", SERVER.format("a") + f"enabled = {value}\n")
    (entry,) = _collect(home).entries
    assert (entry.state, entry.blocked_by) == (State.ACTIVE, ())


@pytest.mark.parametrize(
    ("body", "kept"),
    [
        ("mcp_servers = 3\n{trust}", ["project"]),
        ("projects = []\n{ok}", ["user"]),
        # 잘못된 원소는 정상 원소보다 먼저 온다
        ('[mcp_servers]\na = 3\n{ok}[projects]\n"/nowhere/x" = 3\n{trust}', ["project", "user"]),
        ('[projects."/nowhere/y"]\nother = true\n{trust}{ok}', ["project", "user"]),
    ],
    ids=["servers", "projects", "elements", "untrusted"],
)
def test_wrong_toml_shapes_are_skipped(
    body: str, kept: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, _ = _repo(home)
    _codex(repo / ".codex", "p")
    text = body.format(trust=_trust(repo), ok=SERVER.format("ok"))
    write_text(home / ".codex" / "config.toml", text)
    inv = _collect(home)
    assert sorted(e.scope for e in inv.entries) == kept
    assert (inv.failures, inv.skipped_paths) == ((), ())


@pytest.mark.parametrize(
    "body",
    [b"[mcp_servers.a\n", b'x = "\xff"\n', b"x = " + b"[" * 5000 + b"]" * 5000],
    ids=["syntax", "utf8", "nested"],
)
def test_broken_toml_is_a_source_failure(
    body: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    config = home / ".codex-work" / "config.toml"
    config.parent.mkdir()
    config.write_bytes(body)
    waits: list[float] = []
    inv = _collect(home, sleep=waits.append)
    assert inv.entries == ()
    assert inv.failures == (ReadFailure(str(config), "source", ("codex:codex-work:", LOST)),)
    assert len(waits) == 1


def test_toml_is_read_again_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    config = write_text(home / ".codex" / "config.toml", "[mcp_servers.a\n")

    def finish_writing(_: float) -> None:
        config.write_text(SERVER.format("a"))

    inv = _collect(home, sleep=finish_writing)
    assert (_ids(inv), inv.failures) == (["codex:codex:user:-:a"], ())


def test_toml_with_bom_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".codex" / "config.toml", "\ufeff" + SERVER.format("a"))
    assert _ids(_collect(home)) == ["codex:codex:user:-:a"]


def test_special_toml_file_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    config = home / ".codex" / "config.toml"
    config.parent.mkdir()
    os.mkfifo(config)
    original = Path.read_bytes

    def guarded(path: Path) -> bytes:
        assert path != config, "열면 안 되는 파일을 열었다"
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    inv = _collect(home)
    assert inv.failures == (ReadFailure(str(config), "source", ("codex:codex:", LOST)),)


def test_looping_codex_home_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    loop = home / ".codex-loop"
    loop.symlink_to(loop)
    inv = _collect(home)
    assert inv.failures == (
        ReadFailure(str(loop / "config.toml"), "source", ("codex:codex-loop:", LOST)),
    )


@needs_permissions
def test_closed_codex_home_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    config = _codex(home / ".codex", "a")
    config.parent.chmod(0)
    try:
        inv = _collect(home)
    finally:
        config.parent.chmod(0o700)
    assert inv.failures == (ReadFailure(str(config), "source", ("codex:codex:", LOST)),)


def test_missing_home_is_not_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch) / "gone"
    inv = _collect(home)
    assert (inv.entries, inv.failures) == ((), ())


@needs_permissions
def test_unlistable_home_hides_claude_and_codex_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"mcpServers": {"vanta": NODE}})
    _codex(home / ".codex", "a")
    outside = tmp_path / "opt" / "codex-ci"
    _codex(outside, "b")
    # 들어갈 수는 있고 목록만 못 본다. 프로필 찾기(glob)는 말없이 빈 결과를 낸다
    home.chmod(0o300)
    try:
        inv = _collect(home, codex_home=outside)
    finally:
        home.chmod(0o700)
    assert inv.failures == (ReadFailure(str(home), "source", ("claude:", "codex:", LOST)),)
    # CODEX_HOME 은 홈 목록과 무관하게 읽는다
    assert _ids(inv) == ["codex:codex-ci:user:-:b"]


@pytest.mark.parametrize("field", ["args = [{}]", "env = {{ A = {} }}"], ids=["args", "env"])
@pytest.mark.parametrize("layer", ["user", "project"])
def test_huge_number_is_a_source_failure(
    layer: str, field: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    # 16진수는 자릿수 제한 없이 읽히고, 글자로 바꿀 때 4300자리를 넘는다
    bad = SERVER.format("bad") + field.format("0x" + "f" * 4000) + "\n"
    repo, key = _repo(home)
    ok = SERVER.format("ok")
    user = write_text(
        home / ".codex" / "config.toml", (bad if layer == "user" else ok) + _trust(repo)
    )
    project = write_text(repo / ".codex" / "config.toml", bad if layer == "project" else ok)
    inv = _collect(home)
    if layer == "user":
        expected = ReadFailure(str(user), "source", ("codex:codex:",))
    else:
        expected = ReadFailure(str(project), "source", (f"codex:codex:project:{key}:",))
    assert inv.failures == (expected,)
    assert not [i for i in _ids(inv) if i.endswith(":bad")]
    assert len(inv.entries) == 1


def test_one_odd_server_does_not_hide_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    huge = "0x" + "f" * 4000
    config = write_text(
        home / ".codex" / "config.toml",
        SERVER.format("bad") + f"args = [{huge}]\n" + SERVER.format("vanta"),
    )
    inv = _collect(home)
    assert [(e.entry_id, e.state) for e in inv.entries] == [
        ("codex:codex:user:-:vanta", State.ACTIVE)
    ]
    assert inv.failures == (ReadFailure(str(config), "source", ("codex:codex:",)),)


def test_odd_server_in_a_shared_file_is_reported_for_every_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    shared = write_json(repo / ".mcp.json", {"mcpServers": {"bad": NODE, "vanta": NODE}})
    for dirname in (".claude", ".claude-team"):
        claude_profile(home, dirname, settings={}, state={"projects": {str(repo): {}}})
    real = mcp_facts.server_facts

    def refuse_bad(name: str, raw: Any, **options: Any) -> Any:
        if name == "bad":
            raise ValueError("too large")
        return real(name, raw, **options)

    monkeypatch.setattr(mcp_inventory, "server_facts", refuse_bad)
    inv = _collect(home)
    assert _ids(inv) == [
        f"claude:claude-team:project:{key}:vanta",
        f"claude:claude:project:{key}:vanta",
    ]
    (failure,) = inv.failures
    assert (failure.path, failure.role) == (str(shared), "source")
    assert set(failure.entry_prefixes) == {
        f"claude:claude:project:{key}:",
        f"claude:claude-team:project:{key}:",
    }


def test_relative_codex_home_with_a_taken_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    _codex(home / ".codex", "a")
    _codex(tmp_path / "codex", "a")
    monkeypatch.chdir(tmp_path)
    assert set(_ids(_collect(home, codex_home=Path("codex")))) == {
        "codex:codex:user:-:a",
        f"codex:{Path.cwd() / 'codex'}:user:-:a",
    }


@pytest.mark.parametrize("relative", [True, False], ids=["relative", "absolute"])
def test_codex_home_variable_with_a_removed_cwd(
    relative: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    _codex(home / ".codex", "a")
    outside = tmp_path / "opt" / "codex-ci"
    _codex(outside, "b")
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    inv = _collect(home, codex_home=Path("rel") if relative else outside)
    if relative:
        assert _ids(inv) == ["codex:codex:user:-:a"]
        assert inv.failures == (ReadFailure("rel", "source", ("codex:", LOST)),)
    else:
        assert _ids(inv) == ["codex:codex-ci:user:-:b", "codex:codex:user:-:a"]
        assert inv.failures == ()


def test_codex_folder_without_config_does_not_take_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    other = tmp_path / "opt" / "codex"
    _codex(other, "a")
    assert _ids(_collect(home, codex_home=other)) == ["codex:codex:user:-:a"]


@needs_permissions
def test_trusted_project_below_closed_folder_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, _ = _repo(home)
    for dirname in (".codex", ".codex-work"):
        _codex(home / dirname, "a", trusted=(repo,))
    repo.parent.chmod(0)
    try:
        inv = _collect(home)
    finally:
        repo.parent.chmod(0o700)
    assert _ids(inv) == ["codex:codex-work:user:-:a", "codex:codex:user:-:a"]
    assert inv.failures == (
        ReadFailure(
            str(repo),
            "source",
            ("codex:codex:project:", LOST, "codex:codex-work:project:"),
        ),
    )


# --- Codex 설정 층: 프로젝트 표는 사용자 표 위에 키 단위로 합쳐진다


def _layers(home: Path, user: str, project: str) -> tuple[Path, str]:
    """신뢰한 프로젝트 하나와 그 설정. 돌려주는 값은 프로젝트 파일과 식별자다."""
    repo, key = _repo(home)
    write_text(home / ".codex" / "config.toml", user + _trust(repo))
    return write_text(repo / ".codex" / "config.toml", project), key


def test_project_can_turn_a_user_server_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    user = '[mcp_servers.vanta]\ncommand = "vanta-bin"\nenabled = false\n' + SERVER.format("other")
    config, key = _layers(home, user, "[mcp_servers.vanta]\nenabled = true\n")
    by_id = _by_id(_collect(home))
    # 프로젝트 파일에 없는 이름은 project 항목이 없다
    assert set(by_id) == {
        "codex:codex:user:-:vanta",
        "codex:codex:user:-:other",
        f"codex:codex:project:{key}:vanta",
    }
    assert by_id["codex:codex:user:-:vanta"].state is State.DISABLED
    merged = by_id[f"codex:codex:project:{key}:vanta"]
    assert (merged.state, merged.blocked_by, merged.vanta_related, merged.command) == (
        State.ACTIVE,
        (),
        True,
        "vanta-bin",
    )
    assert merged.source == str(config)


def test_project_args_keep_the_user_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    user = '[mcp_servers.s]\ncommand = "x"\nargs = ["a", "b"]\nenabled = false\n'
    _, key = _layers(home, user, '[mcp_servers.s]\nargs = ["c"]\n')
    by_id = _by_id(_collect(home))
    mine = by_id["codex:codex:user:-:s"]
    theirs = by_id[f"codex:codex:project:{key}:s"]
    assert theirs.launch_fps != mine.launch_fps
    # 목록은 이어 붙이지 않고 대신한다
    assert (mine.n_args, theirs.n_args) == (2, 1)
    assert (theirs.state, theirs.blocked_by) == (State.DISABLED, ("enabled=false",))


def test_project_tables_merge_key_by_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    user = '[mcp_servers.s]\ncommand = "x"\nenv = { ONE = "1" }\n'
    _, key = _layers(home, user, '[mcp_servers.s]\nenv = { TWO = "2" }\n')
    by_id = _by_id(_collect(home))
    assert by_id["codex:codex:user:-:s"].env_keys == ("ONE",)
    assert by_id[f"codex:codex:project:{key}:s"].env_keys == ("ONE", "TWO")


def test_project_can_turn_a_user_server_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    _, key = _layers(home, SERVER.format("s"), "[mcp_servers.s]\nenabled = false\n")
    by_id = _by_id(_collect(home))
    assert by_id["codex:codex:user:-:s"].state is State.ACTIVE
    assert by_id[f"codex:codex:project:{key}:s"].state is State.DISABLED


def test_each_codex_home_merges_its_own_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    for dirname, command in ((".codex", "one"), (".codex-work", "two")):
        body = f'[mcp_servers.s]\ncommand = "{command}"\n'
        if command == "two":
            body += "enabled = false\n"
        write_text(home / dirname / "config.toml", body + _trust(repo))
    write_text(repo / ".codex" / "config.toml", '[mcp_servers.s]\nargs = ["p"]\n')
    by_id = _by_id(_collect(home))
    first = by_id[f"codex:codex:project:{key}:s"]
    second = by_id[f"codex:codex-work:project:{key}:s"]
    assert (first.command, first.state) == ("one", State.ACTIVE)
    assert (second.command, second.state) == ("two", State.DISABLED)


@pytest.mark.parametrize("user", ["mcp_servers = { s = 3 }\n", "mcp_servers = 3\n"])
def test_project_table_stands_alone_without_a_user_table(
    user: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    _, key = _layers(home, user, SERVER.format("s"))
    inv = _collect(home)
    assert _ids(inv) == [f"codex:codex:project:{key}:s"]
    assert inv.failures == ()


# --- 깊게 겹친 값


def _deep(pieces: int) -> str:
    return '[mcp_servers.s]\ncommand = "x"\n[mcp_servers.s.env' + ".a" * pieces + "]\n"


def test_deep_user_table_does_not_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    config = write_text(home / ".codex" / "config.toml", _deep(3000))
    inv = _collect(home)
    # 어느 깊이에서 넘치는지는 파이썬 버전마다 다르다. 넘치면 그 파일의 읽기 실패다
    if inv.entries:
        assert inv.failures == ()
    else:
        assert [(f.path, f.role) for f in inv.failures] == [(str(config), "source")]
        assert "codex:codex:" in inv.failures[0].entry_prefixes


def test_deep_project_table_does_not_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    config, key = _layers(home, SERVER.format("u"), _deep(3000))
    inv = _collect(home)
    assert "codex:codex:user:-:u" in _ids(inv)
    if f"codex:codex:project:{key}:s" in _ids(inv):
        assert inv.failures == ()
    else:
        assert [(f.path, f.role) for f in inv.failures] == [(str(config), "source")]


def test_overflow_while_merging_is_a_project_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    # 최근 tomllib 은 키 조각이 1000개를 넘으면 읽을 때 거절한다. 그 바로 아래 깊이는 읽기를
    # 통과하고, 두 층을 합칠 때 파이썬 호출 깊이를 넘는다
    config, key = _layers(home, _deep(990), _deep(990))
    inv = _collect(home)
    assert f"codex:codex:project:{key}:s" not in _ids(inv)
    prefix = f"codex:codex:project:{key}:"
    assert [f.entry_prefixes for f in inv.failures if f.path == str(config)] == [(prefix,)]


def test_overflow_in_any_server_list_is_a_source_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    managed = write_json(home / "_managed" / "managed-mcp.json", {"mcpServers": {"bad": NODE}})
    shared = write_json(repo / ".mcp.json", {"mcpServers": {"bad": NODE}})
    record = {"mcpServers": {"bad": NODE}}
    for dirname in (".claude", ".claude-team"):
        claude_profile(
            home,
            dirname,
            settings={},
            state={"mcpServers": {"bad": NODE}, "projects": {str(repo): record}},
        )
    codex = write_text(
        home / ".codex" / "config.toml", SERVER.format("bad") + _trust(repo)
    )
    codex_project = write_text(repo / ".codex" / "config.toml", SERVER.format("bad"))
    cursor = _cursor(home, "bad")
    cursor_project = _cursor(repo, "bad")
    desktop = write_json(home / "_desktop.json", {"mcpServers": {"bad": NODE}})

    def overflow(*args: object, **kwargs: object) -> None:
        raise RecursionError

    monkeypatch.setattr(mcp_inventory, "server_facts", overflow)
    inv = _collect(home)
    assert inv.entries == ()
    assert {f.role for f in inv.failures} == {"source"}
    lost = {f.path: set(f.entry_prefixes) for f in inv.failures}
    team = home / ".claude-team" / ".claude.json"
    assert lost == {
        str(managed): {"claude:-:managed:"},
        str(home / ".claude.json"): {
            "claude:claude:user:",
            f"claude:claude:local:{key}:",
        },
        str(team): {"claude:claude-team:user:", f"claude:claude-team:local:{key}:"},
        # 같은 파일을 보는 프로필이 모두 남아야 "사라짐" 이 되지 않는다
        str(shared): {f"claude:claude:project:{key}:", f"claude:claude-team:project:{key}:"},
        str(codex): {"codex:codex:"},
        str(codex_project): {f"codex:codex:project:{key}:"},
        str(cursor): {"cursor:-:user:"},
        str(cursor_project): {f"cursor:-:project:{key}:"},
        str(desktop): {"claude-desktop:"},
    }


# --- Cursor·Desktop


def test_cursor_and_desktop_have_unknown_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_repo, key = _repo(home, "r")
    codex_repo, codex_key = _repo(home, "c")
    untrusted, _ = _repo(home, "u")
    _cursor(home, "c")
    _cursor(claude_repo, "d")
    _cursor(codex_repo, "f")
    _cursor(untrusted, "g")
    write_json(home / "_desktop.json", {"mcpServers": {"e": NODE}})
    claude_profile(home, settings={}, state={"projects": {str(claude_repo): {}}})
    _codex(home / ".codex", trusted=(codex_repo,))
    inv = _collect(home)
    assert {(e.entry_id, e.state, e.blocked_by, e.source) for e in inv.entries} == {
        ("cursor:-:user:-:c", State.UNKNOWN, (), str(home / ".cursor" / "mcp.json")),
        (
            f"cursor:-:project:{key}:d",
            State.UNKNOWN,
            (),
            str(claude_repo / ".cursor" / "mcp.json"),
        ),
        (
            f"cursor:-:project:{codex_key}:f",
            State.UNKNOWN,
            (),
            str(codex_repo / ".cursor" / "mcp.json"),
        ),
        ("claude-desktop:-:user:-:e", State.UNKNOWN, (), str(home / "_desktop.json")),
    }


def test_machine_without_desktop_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_json(home / "_desktop.json", {"mcpServers": {"e": NODE}})
    paths = dataclasses.replace(InventoryPaths.for_home(home), desktop_config=None)
    assert collect("s", paths=paths).entries == ()


def test_cursor_does_not_touch_protected_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D17
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    protected = home / "Documents" / "r"
    _cursor(repo, "a")
    _cursor(protected, "b")
    claude_profile(
        home, settings={}, state={"projects": {str(protected): {}, str(repo): {}}}
    )
    seen = spy_paths(monkeypatch)
    inv = _collect(home)
    assert _ids(inv) == [f"cursor:-:project:{key}:a"]
    assert not [p for p in seen if "Documents" in p]


def test_cursor_and_desktop_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    claude_profile(home, settings={}, state={"projects": {str(repo): {}}})
    user = write_text(home / ".cursor" / "mcp.json", "{")
    project = write_text(repo / ".cursor" / "mcp.json", "{")
    desktop = write_text(home / "_desktop.json", "{")
    inv = _collect(home)
    assert set(inv.failures) == {
        ReadFailure(str(user), "source", ("cursor:-:user:",)),
        ReadFailure(str(project), "source", (f"cursor:-:project:{key}:",)),
        ReadFailure(str(desktop), "source", ("claude-desktop:",)),
    }


def test_codex_project_failure_covers_only_that_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    broken = write_text(repo / ".codex" / "config.toml", "[")
    _codex(home / ".codex", "a", trusted=(repo,))
    inv = _collect(home)
    assert _ids(inv) == ["codex:codex:user:-:a"]
    assert inv.failures == (
        ReadFailure(str(broken), "source", (f"codex:codex:project:{key}:",)),
    )


# --- 여러 클라이언트에 걸친 규칙


@pytest.mark.parametrize("source", ["claude", "codex"])
def test_lost_project_list_is_a_cursor_failure(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, key = _repo(home)
    _cursor(repo, "a")
    if source == "claude":
        claude_profile(home, settings={}, state={"projects": {str(repo): {}}})
        broken = home / ".claude.json"
        prefixes = ("claude:claude:", LOST)
    else:
        broken = _codex(home / ".codex", trusted=(repo,))
        prefixes = ("codex:codex:", LOST)
    assert _ids(_collect(home)) == [f"cursor:-:project:{key}:a"]
    broken.write_text("{[")
    inv = _collect(home)
    assert inv.entries == ()
    assert inv.failures == (ReadFailure(str(broken), "source", prefixes),)


def test_home_as_project_is_not_read_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    claude_profile(home, settings={}, state={"projects": {str(home): {}}})
    _codex(home / ".codex", "a", trusted=(home,))
    _cursor(home, "c")
    assert _ids(_collect(home)) == ["codex:codex:user:-:a", "cursor:-:user:-:c"]
    # 다른 Codex 홈에는 홈의 `.codex` 가 프로젝트 설정이다
    _codex(home / ".codex-work", trusted=(home,))
    assert _ids(_collect(home)) == [
        f"codex:codex-work:project:{home}:a",
        "codex:codex:user:-:a",
        "cursor:-:user:-:c",
    ]


def test_skipping_one_project_keeps_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    # 설정 폴더가 홈의 것을 가리키는 링크인 저장소는 같은 파일이다
    linked, _ = _repo(home, "a-linked")
    other, key = _repo(home, "b-other")
    _codex(home / ".codex", "a", trusted=(home, linked, other))
    _cursor(home, "c")
    (linked / ".codex").symlink_to(home / ".codex")
    (linked / ".cursor").symlink_to(home / ".cursor")
    _codex(other / ".codex", "p")
    _cursor(other, "q")
    assert _ids(_collect(home)) == [
        f"codex:codex:project:{key}:p",
        "codex:codex:user:-:a",
        f"cursor:-:project:{key}:q",
        "cursor:-:user:-:c",
    ]


def test_worktrees_merge_for_codex_and_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D12
    home = fake_home(tmp_path, monkeypatch)
    repo, wt = make_worktree(tmp_path)
    write_text(repo / ".codex" / "config.toml", SERVER.format("p") + "enabled = false\n")
    _codex(wt / ".codex", "p")
    for folder in (repo, wt):
        _cursor(folder, "c")
    _codex(home / ".codex", trusted=(repo, wt))
    key = (repo / ".git").resolve()
    inv = _collect(home)
    assert _ids(inv) == [f"codex:codex:project:{key}:p", f"cursor:-:project:{key}:c"]
    assert [e.project_paths for e in inv.entries] == [(str(repo), str(wt))] * 2
    assert inv.entries[0].state is State.ACTIVE


def test_shared_project_is_examined_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo, _ = _repo(home)
    for dirname in (".claude", ".claude-team"):
        claude_profile(home, dirname, settings={}, state={"projects": {str(repo): {}}})
    write_json(repo / ".mcp.json", {"mcpServers": {"m": NODE}})
    _codex(home / ".codex", trusted=(repo,))
    _codex(home / ".codex-work", trusted=(repo,))
    _codex(repo / ".codex", "p")
    keys: list[str] = []
    facts: list[str] = []
    real_key, real_facts = mcp_projects.project_key, mcp_facts.server_facts

    def count_key(path: str, base: Path) -> str:
        keys.append(path)
        return real_key(path, base)

    def count_facts(name: str, raw: Any, **options: Any) -> Any:
        facts.append(name)
        return real_facts(name, raw, **options)

    monkeypatch.setattr(mcp_inventory, "project_key", count_key)
    monkeypatch.setattr(mcp_inventory, "server_facts", count_facts)
    assert len(_collect(home).entries) == 4
    assert keys == [str(repo)]
    # `.mcp.json` 은 한 번만 조사한다. Codex 프로젝트 설정은 사용자 설정과 합친 결과라 홈마다 본다
    assert facts == ["m", "p", "p"]


# --- 수집 전체의 성질


def test_full_fixture_is_an_ordinary_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    inv = _collect(home)
    assert inv.failures == ()
    assert inv.plugins == ()
    assert inv.skipped_paths == ()
    assert {e.client for e in inv.entries} == {"claude", "codex", "cursor", "claude-desktop"}
    assert {(e.client, e.name) for e in inv.entries if e.scope == "project"} == {
        ("claude", "build"),
        ("codex", "check"),
        ("cursor", "lint"),
    }
    watched = [e for e in inv.entries if e.vanta_related or e.op_dependent]
    assert {(e.profile, e.name) for e in watched} >= {
        ("claude", "vanta"),
        ("claude-team", "vanta"),
        ("claude", "planted-stdio"),
        ("codex", "vanta"),
    }
    assert [e.entry_id for e in watched if e.state not in OFF_STATES] == []
    # 이름과 명령, 두 겹으로 막혀 있다
    for profile in ("claude", "claude-team"):
        vanta = _by_id(inv)[f"claude:{profile}:user:-:vanta"]
        assert vanta.blocked_by == ("deny:command", "deny:name")
    assert _ids(inv) == sorted(_ids(inv))


def test_collect_never_executes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    block_exec(monkeypatch)
    assert collect("s", paths=InventoryPaths.for_home(home)).entries


def test_collect_leaves_files_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    before = tree_digest(home)
    collect("s", paths=InventoryPaths.for_home(home))
    assert tree_digest(home) == before


def test_collect_output_has_no_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    inv = collect("s", paths=InventoryPaths.for_home(home))
    text = json.dumps([e.to_dict() for e in inv.entries]) + repr(inv)
    assert "planted-http" in text
    assert PLANTED not in text and OP_REF not in text
