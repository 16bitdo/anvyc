"""프로젝트 경로 판정, worktree 식별자, 경로별 항목 합치기."""
from __future__ import annotations

import itertools
import os
from pathlib import Path

import pytest

from anvyc.core.mcp_model import ScriptInfo, State
from anvyc.core.mcp_projects import (
    is_protected_path,
    is_skipped_project,
    merge_by_project,
    project_key,
)
from tests.unit._mcp_env import (
    entry,
    fake_home,
    make_worktree,
    spy_paths,
    write_text,
)

HOME = Path("/Users/u")


@pytest.mark.parametrize(
    ("rel", "skipped"),
    [
        ("Desktop/r", True),
        ("Documents", True),
        ("Downloads/a/b", True),
        ("Library/Mobile Documents/x", True),
        ("dev/r", False),
        ("Library/Other", False),
        ("dev/../Documents/r", True),
    ],
)
def test_skip_rules_under_home(rel: str, skipped: bool) -> None:
    assert is_skipped_project(str(HOME / rel), HOME) is skipped


def test_outside_home_and_volumes() -> None:
    assert is_skipped_project("/tmp/r", HOME)
    assert is_skipped_project("/Volumes/ext/r", HOME)
    assert is_protected_path("/Volumes/ext/r", HOME)
    assert not is_protected_path("/tmp/r", HOME)


@pytest.mark.parametrize(
    ("path", "protected"),
    [
        ("//Volumes/ext/r", True),
        ("//Users/u/Documents/r", True),
        ("//Users/u/dev/r", False),
    ],
)
def test_double_leading_slash_is_one_slash(path: str, protected: bool) -> None:
    assert is_protected_path(path, HOME) is protected
    assert is_skipped_project(path, HOME) is protected


def test_prefix_lookalikes_are_not_protected() -> None:
    assert not is_skipped_project("/Users/u/Documents-old/r", HOME)
    assert not is_skipped_project("/Users/u/Desktop2/r", HOME)
    assert is_skipped_project("/Users/u2/r", HOME)  # 홈 밖


def test_main_and_linked_worktree_share_key(tmp_path: Path) -> None:
    repo, wt = make_worktree(tmp_path)
    _, other = make_worktree(tmp_path, "wt2")
    home = tmp_path / "home"
    expected = str((repo / ".git").resolve())
    assert project_key(str(repo), home) == expected == project_key(str(wt), home)
    assert project_key(str(other), home) == expected


def test_key_is_the_real_path_of_git_folder(tmp_path: Path) -> None:
    repo, wt = make_worktree(tmp_path)
    home = tmp_path / "home"
    link = home / "link"
    link.symlink_to(repo, target_is_directory=True)
    expected = str((repo / ".git").resolve())
    assert project_key(str(link), home) == expected == project_key(str(wt), home)


def test_relative_gitdir_and_absolute_commondir(tmp_path: Path) -> None:
    repo, wt = make_worktree(tmp_path)
    home = tmp_path / "home"
    expected = str((repo / ".git").resolve())
    # gitdir 의 상대경로는 `.git` 파일이 있는 폴더가 기준이다
    write_text(wt / ".git", "gitdir: ../../dev/repo/.git/worktrees/wt\n")
    assert project_key(str(wt), home) == expected
    write_text(repo / ".git" / "worktrees" / "wt" / "commondir", f"{repo / '.git'}\n")
    assert project_key(str(wt), home) == expected


def test_key_fallbacks(tmp_path: Path) -> None:
    home = tmp_path / "home"

    def project(name: str) -> Path:
        folder = home / name
        folder.mkdir(parents=True)
        return folder

    # .git 없음 → 경로 그대로. `..` 를 접지 않은 입력도 바꾸지 않는다
    plain = f"{project('plain')}/../plain"
    assert project_key(plain, home) == plain
    assert project_key(str(home / "gone"), home) == str(home / "gone")

    # .git 파일에 "gitdir:" 없음 또는 값이 빔 → 경로 그대로
    for name, text in (("nomark", "../x\n"), ("empty", "gitdir:\n")):
        folder = project(name)
        write_text(folder / ".git", text)
        # 값이 빈 gitdir 를 프로젝트 폴더로 풀면 이 commondir 를 따라가게 된다
        write_text(folder / "commondir", "../elsewhere\n")
        assert project_key(str(folder), home) == str(folder), name

    # 여러 줄짜리 `.git`·commondir 는 git 도 저장소로 보지 않는다 → 경로 그대로
    inner = home / "gitdirs" / "multi"
    inner.mkdir(parents=True)
    folder = project("multigit")
    write_text(folder / ".git", f"gitdir: {inner}\nextra\n")
    assert project_key(str(folder), home) == str(folder)
    folder = project("multicommon")
    write_text(folder / ".git", f"gitdir: {inner}\n")
    write_text(inner / "commondir", "../..\nextra\n")
    assert project_key(str(folder), home) == str(folder)

    # commondir 없음(submodule) → gitdir 실제 경로. 부모 저장소와 합치지 않는다
    gitdir = home / "parent" / ".git" / "modules" / "sub"
    gitdir.mkdir(parents=True)
    sub = project("parent/sub")
    write_text(sub / ".git", "gitdir: ../.git/modules/sub\n")
    assert project_key(str(sub), home) == str(gitdir.resolve())

    # commondir 가 비었거나 UTF-8 이 아니거나 일반 파일이 아님 → 경로 그대로
    for name in ("blank", "binary", "folder", "fifo", "loop"):
        folder = project(name)
        inner = home / "gitdirs" / name
        inner.mkdir(parents=True)
        write_text(folder / ".git", f"gitdir: {inner}\n")
        common = inner / "commondir"
        if name == "blank":
            common.write_text("\n")
        elif name == "binary":
            common.write_bytes(b"\xff\xfe")
        elif name == "folder":
            common.mkdir()
        elif name == "fifo":
            os.mkfifo(common)
        else:
            common.symlink_to(common)
        assert project_key(str(folder), home) == str(folder), name

    # commondir 가 순환 링크를 가리킴 → 경로 그대로
    folder = project("looptarget")
    inner = home / "gitdirs" / "looptarget"
    inner.mkdir(parents=True)
    (inner / "self").symlink_to(inner / "self")
    write_text(inner / "commondir", "self\n")
    write_text(folder / ".git", f"gitdir: {inner}\n")
    assert project_key(str(folder), home) == str(folder)

    # 깨진 UTF-8 `.git`
    folder = project("badutf")
    (folder / ".git").write_bytes(b"gitdir: \xff\n")
    assert project_key(str(folder), home) == str(folder)

    # `.git` 이 FIFO(열면 멈춘다) 또는 자기를 가리키는 링크
    folder = project("pipe")
    os.mkfifo(folder / ".git")
    assert project_key(str(folder), home) == str(folder)
    folder = project("selflink")
    (folder / ".git").symlink_to(folder / ".git")
    assert project_key(str(folder), home) == str(folder)

    # NUL 문자: 입력 경로와 gitdir 값
    nul = f"{home}/a\x00b"
    assert project_key(nul, home) == nul
    folder = project("nulgitdir")
    write_text(folder / ".git", "gitdir: a\x00b\n")
    assert project_key(str(folder), home) == str(folder)


@pytest.mark.skipif(os.geteuid() == 0, reason="root 는 권한과 무관하게 읽는다")
def test_unreadable_git_file_falls_back(tmp_path: Path) -> None:
    _, wt = make_worktree(tmp_path)
    home = tmp_path / "home"
    assert project_key(str(wt), home) != str(wt)
    (wt / ".git").chmod(0)
    assert project_key(str(wt), home) == str(wt)


def test_skipped_path_is_not_touched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    (home / "Documents" / "r" / ".git").mkdir(parents=True)
    seen = spy_paths(monkeypatch)
    p = str(home / "Documents" / "r")
    assert project_key(p, home) == p
    assert not [s for s in seen if "Documents" in s]


def test_gitdir_in_protected_folder_is_computed_from_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    common = home / "Documents" / "repo" / ".git"
    keys = []
    for name in ("a", "b"):
        write_text(common / "worktrees" / name / "commondir", "../..\n")
        write_text(home / "dev" / name / ".git", f"gitdir: {common / 'worktrees' / name}\n")
    # worktrees 아래가 아닌 gitdir 는 그 자체가 식별자다
    write_text(home / "dev" / "c" / ".git", "gitdir: ../../Documents/repo/.git/modules/c\n")
    seen = spy_paths(monkeypatch)
    for name in ("a", "b"):
        keys.append(project_key(str(home / "dev" / name), home))
    assert keys == [str(common), str(common)]
    assert project_key(str(home / "dev" / "c"), home) == str(common / "modules" / "c")
    assert str(home / "dev" / "a" / ".git") in seen
    assert not [s for s in seen if "Documents" in s]


def test_commondir_into_protected_folder_is_not_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    common = home / "Documents" / "repo" / ".git"
    common.mkdir(parents=True)
    gitdir = home / "dev" / "gitdir"
    write_text(gitdir / "commondir", f"{common}\n")
    write_text(home / "dev" / "wt" / ".git", f"gitdir: {gitdir}\n")
    seen = spy_paths(monkeypatch)
    assert project_key(str(home / "dev" / "wt"), home) == str(common)
    assert str(gitdir / "commondir") in seen
    assert not [s for s in seen if "Documents" in s]


def test_merge_takes_most_exposed_member() -> None:
    a = entry(
        "p",
        project_key="K",
        path="/a",
        state=State.BLOCKED,
        blocked_by=("deny:name",),
        fp="f1",
    )
    b = entry("p", project_key="K", path="/b", state=State.ACTIVE, fp="f2", op_dependent=True)
    (m,) = merge_by_project([a, b])
    assert (m.state, m.project_paths, m.launch_fps, m.op_dependent) == (
        State.ACTIVE,
        ("/a", "/b"),
        ("f1", "f2"),
        True,
    )


def test_merge_unions_lists_and_flags_but_keeps_representative_fields() -> None:
    top = entry(
        "p",
        project_key="K",
        path="/b",
        fp="f2",
        command="top",
        args_hash="args-top",
        transport="http",
        script=ScriptInfo(status="ok"),
        source="top.json",
        env_keys=("B", "A"),
        env_passthrough=("P2",),
        header_keys=("H2",),
        disabled_in=("/y",),
    )
    low = entry(
        "p",
        project_key="K",
        path="/a",
        fp="f2",
        state=State.BLOCKED,
        blocked_by=("deny:name",),
        command="low",
        env_keys=("C", "A"),
        env_passthrough=("P1", "P2"),
        header_keys=("H1",),
        disabled_in=("/x", "/y"),
        op_dependent=True,
        vanta_related=True,
    )
    for members in ([top, low], [low, top]):
        (m,) = merge_by_project(members)
        assert m.entry_id == top.entry_id
        assert m.env_keys == ("A", "B", "C")
        assert m.env_passthrough == ("P1", "P2")
        assert m.header_keys == ("H1", "H2")
        assert m.disabled_in == ("/x", "/y")
        assert m.project_paths == ("/a", "/b")
        assert m.launch_fps == ("f2",)
        assert (m.op_dependent, m.vanta_related) == (True, True)
        assert (m.command, m.args_hash, m.transport, m.script, m.source, m.blocked_by) == (
            "top",
            "args-top",
            "http",
            ScriptInfo(status="ok"),
            "top.json",
            (),
        )


def test_merge_unreadable_beats_only_off_states() -> None:
    off = entry("p", project_key="K", path="/a", state=State.BLOCKED)
    unr = entry("p", project_key="K", path="/b", state=State.UNREADABLE)
    act = entry("p", project_key="K", path="/c", state=State.ACTIVE)
    assert merge_by_project([off, unr])[0].state is State.UNREADABLE
    assert merge_by_project([off, unr, act])[0].state is State.ACTIVE
    for state in (State.PENDING, State.UNKNOWN):
        mid = entry("p", project_key="K", path="/c", state=state)
        assert merge_by_project([unr, mid])[0].state is state
    for state in (State.DISABLED, State.REJECTED):
        low = entry("p", project_key="K", path="/a", state=state)
        assert merge_by_project([low, unr])[0].state is State.UNREADABLE


@pytest.mark.parametrize("state", [State.PENDING, State.UNKNOWN])
def test_merge_active_beats_pending_and_unknown(state: State) -> None:
    # 앞선 경로를 낮은 상태에 둬야 경로 순서로 우연히 맞지 않는다
    mid = entry("p", project_key="K", path="/a", state=state)
    act = entry("p", project_key="K", path="/b", state=State.ACTIVE)
    assert merge_by_project([mid, act])[0].state is State.ACTIVE
    assert merge_by_project([act, mid])[0].state is State.ACTIVE


def test_merge_exposure_outranks_reason_count() -> None:
    act = entry("p", project_key="K", path="/b", blocked_by=("deny:command", "deny:name"))
    off = entry("p", project_key="K", path="/a", state=State.BLOCKED, blocked_by=("deny:name",))
    assert merge_by_project([off, act])[0].state is State.ACTIVE


def test_merge_tie_takes_first_path_in_string_order() -> None:
    # repr 순서로는 "/a b" 가 앞서므로 마지막 키에 기대면 틀린다
    short = entry("p", project_key="K", path="/a", command="short")
    spaced = entry("p", project_key="K", path="/a b", command="spaced")
    assert merge_by_project([spaced, short])[0].command == "short"
    assert merge_by_project([short, spaced])[0].command == "short"


@pytest.mark.parametrize(
    ("first", "second"),
    [(State.PENDING, State.UNKNOWN), (State.UNKNOWN, State.PENDING)],
)
def test_merge_pending_and_unknown_tie_goes_to_first_path(first: State, second: State) -> None:
    a = entry("p", project_key="K", path="/a", state=first)
    b = entry("p", project_key="K", path="/b", state=second)
    assert merge_by_project([a, b])[0].state is first
    assert merge_by_project([b, a])[0].state is first


def test_merge_tie_prefers_fewest_reasons() -> None:
    two = entry(
        "p",
        project_key="K",
        path="/a",
        state=State.BLOCKED,
        blocked_by=("deny:command", "deny:name"),
    )
    one = entry("p", project_key="K", path="/b", state=State.BLOCKED, blocked_by=("deny:name",))
    assert merge_by_project([two, one])[0].blocked_by == ("deny:name",)


def test_merge_result_does_not_depend_on_input_order() -> None:
    # 상태·사유 수가 같으면 앞선 경로, 경로까지 같거나 없으면 남은 값으로 정한다
    by_path = [
        entry("p", project_key="K", path=path, state=state, command=path)
        for path, state in (("/b", State.PENDING), ("/a", State.UNKNOWN), ("/c", State.PENDING))
    ]
    for members in itertools.permutations(by_path):
        (m,) = merge_by_project(members)
        assert (m.command, m.state) == ("/a", State.UNKNOWN)

    managed = [
        entry("p", scope="managed", command=c, source=c) for c in ("two.json", "one.json")
    ]
    assert merge_by_project(managed) == merge_by_project(managed[::-1])
    assert len(merge_by_project(managed)) == 1


def test_merge_keeps_distinct_entries_and_first_seen_order() -> None:
    z = entry("z", path="/a")
    k1 = entry("p", project_key="K", path="/a")
    other_profile = entry("p", profile="claude-work", project_key="K", path="/a")
    k2 = entry("p", project_key="K", path="/b")
    a = entry("a", path="/a")
    merged = merge_by_project(iter([z, k1, other_profile, k2, a]))
    assert [(e.name, e.profile) for e in merged] == [
        ("z", "claude"),
        ("p", "claude"),
        ("p", "claude-work"),
        ("a", "claude"),
    ]
    # 합칠 것이 없으면 원래 항목 그대로다
    assert merged[0] is z and merged[2] is other_profile and merged[3] is a
    assert merged[1].project_paths == ("/a", "/b")
