"""기준값 대비 MCP 등록 변화 판정 시험."""
from __future__ import annotations

from typing import Any

import pytest

from anvyc.core.mcp_baseline import (
    CHANGE_LABEL,
    WARNING_KINDS,
    ChangeKind,
    EntryChange,
    diff_inventory,
    is_attention,
)
from anvyc.core.mcp_model import OFF_STATES, McpEntry, ReadFailure, State

from ._mcp_env import baseline_of, entry, inventory


def _changes(before: McpEntry, after: McpEntry, **kw: Any) -> tuple[EntryChange, ...]:
    return diff_inventory(baseline_of(before), inventory(after, **kw)).changes


def _kinds(before: McpEntry, after: McpEntry, **kw: Any) -> list[tuple[ChangeKind, ...]]:
    return [c.kinds for c in _changes(before, after, **kw)]


def test_change_kinds_and_labels() -> None:
    assert [(k.value, CHANGE_LABEL[k]) for k in ChangeKind] == [
        ("first-seen", "최초 발견(미확인)"),
        ("new", "새 등록"),
        ("enabled", "켜짐 방향 변화"),
        ("launch-changed", "실행 정보 변경"),
        ("op-added", "op 의존 추가"),
        ("block-reduced", "차단 겹 줄어듦"),
        ("keys-changed", "env·헤더 키 변경"),
        ("removed", "사라짐"),
        ("disabled", "꺼짐 방향 변화"),
    ]
    expected = {
        ChangeKind.FIRST_SEEN,
        ChangeKind.NEW,
        ChangeKind.ENABLED,
        ChangeKind.LAUNCH_CHANGED,
        ChangeKind.OP_ADDED,
    }
    assert expected == WARNING_KINDS


@pytest.mark.parametrize("flag", ["op_dependent", "vanta_related"])
@pytest.mark.parametrize("state", list(State))
def test_is_attention(flag: str, state: State) -> None:
    on = state not in OFF_STATES and state is not State.UNREADABLE
    assert is_attention(entry("s", state=state, **{flag: True})) is on
    assert is_attention(entry("s", state=state)) is False


def test_no_baseline_marks_first_seen() -> None:
    inv = inventory(
        entry("op-srv", op_dependent=True),
        entry("plain"),
        entry("v", vanta_related=True, state=State.BLOCKED, blocked_by=("deny:name",)),
    )
    d = diff_inventory(None, inv)
    assert d.first_seen
    assert {c.kinds for c in d.changes} == {(ChangeKind.FIRST_SEEN,)}
    assert len(d.changes) == 3
    assert all(c.before is None for c in d.changes)
    assert [c.after.name for c in d.changes if c.attention and c.after] == ["op-srv"]


def test_first_seen_follows_missing_baseline_only() -> None:
    assert diff_inventory(None, inventory()).first_seen is True
    assert diff_inventory(baseline_of(), inventory()).first_seen is False
    # 빈 기준값은 "못 읽음" 이 아니라 "아무것도 없었음" 이다
    d = diff_inventory(baseline_of(), inventory(entry("a")))
    assert [c.kinds for c in d.changes] == [(ChangeKind.NEW,)]
    assert d.first_seen is False


def test_unreadable_current_entry_is_not_compared() -> None:
    hidden = entry("u", state=State.UNREADABLE, op_dependent=True, fp="fp-new")
    seen = entry("w")
    first = diff_inventory(None, inventory(hidden, seen))
    assert [c.entry_id for c in first.changes] == [seen.entry_id]
    # 기준값에 있든 없든 변화도 사라짐도 내지 않는다
    assert diff_inventory(baseline_of(), inventory(hidden)).changes == ()
    assert diff_inventory(baseline_of(entry("u")), inventory(hidden)).changes == ()


@pytest.mark.parametrize(
    ("kw", "attention"),
    [
        ({"op_dependent": True}, True),
        ({"vanta_related": True}, True),
        ({"op_dependent": True, "state": State.PENDING}, True),
        ({}, False),
        ({"op_dependent": True, "state": State.BLOCKED}, False),
        ({"op_dependent": True, "state": State.DISABLED}, False),
        ({"vanta_related": True, "state": State.REJECTED}, False),
    ],
)
def test_new_entry_attention_rules(kw: dict[str, Any], attention: bool) -> None:
    added = entry("added", **kw)
    (change,) = diff_inventory(baseline_of(), inventory(added)).changes
    assert change == EntryChange(added.entry_id, (ChangeKind.NEW,), None, added)
    assert change.attention is attention


@pytest.mark.parametrize(
    ("before", "after", "known"),
    [
        # 차단 항목 삭제
        ({"state": State.BLOCKED, "blocked_by": ("deny:name",)}, {}, ()),
        # codex enabled=false → true
        ({"client": "codex", "state": State.DISABLED}, {"client": "codex"}, ()),
        # /mcp 끔 기록에서 아직 있는 경로가 빠짐
        ({"scope": "user", "disabled_in": ("/r",)}, {"scope": "user"}, ("/r",)),
        # .mcp.json 거절 → 승인
        ({"state": State.REJECTED}, {}, ()),
    ],
    ids=["unblocked", "codex-enabled", "toggle-removed", "approved"],
)
def test_enabled_four_paths(
    before: dict[str, Any], after: dict[str, Any], known: tuple[str, ...]
) -> None:
    old = entry("s", op_dependent=True, **before)
    new = entry("s", op_dependent=True, **after)
    (change,) = _changes(old, new, claude_project_paths={"claude": frozenset(known)})
    assert change == EntryChange(new.entry_id, (ChangeKind.ENABLED,), old, new, enabled_in=known)
    assert change.attention


@pytest.mark.parametrize(
    ("before", "after", "enabled"),
    [
        (State.BLOCKED, State.PENDING, True),
        (State.DISABLED, State.UNKNOWN, True),
        (State.PENDING, State.ACTIVE, True),
        (State.UNKNOWN, State.ACTIVE, True),
        (State.PENDING, State.UNKNOWN, False),
        (State.BLOCKED, State.DISABLED, False),
        (State.ACTIVE, State.ACTIVE, False),
    ],
)
def test_enabled_is_rank_increase(before: State, after: State, enabled: bool) -> None:
    kinds = _kinds(entry("s", state=before), entry("s", state=after))
    assert kinds == ([(ChangeKind.ENABLED,)] if enabled else [])


@pytest.mark.parametrize(
    ("after", "enabled"),
    [(State.PENDING, True), (State.ACTIVE, True), (State.BLOCKED, False)],
)
def test_unreadable_in_baseline_counts_as_off(after: State, enabled: bool) -> None:
    kinds = _kinds(
        entry("s", state=State.UNREADABLE),
        entry("s", state=after, blocked_by=("deny:name",) if after is State.BLOCKED else ()),
    )
    assert kinds == ([(ChangeKind.ENABLED,)] if enabled else [])


@pytest.mark.parametrize(
    ("before", "after", "known", "kinds"),
    [
        (("/r", "/wt"), ("/wt",), {"/r", "/wt"}, [(ChangeKind.ENABLED,)]),  # 메인 클론에서만 다시 켬
        (("/wt",), (), {"/r"}, []),  # worktree 삭제, 메인 클론은 남음
        (("/r",), ("/r",), {"/r", "/wt"}, []),  # 끔 기록 없는 worktree 가 생김
        (("/gone", "/r"), (), {"/r"}, [(ChangeKind.ENABLED,)]),  # 하나만 아직 있어도 켠 것
    ],
)
def test_disabled_in_is_compared_per_path(
    before: tuple[str, ...],
    after: tuple[str, ...],
    known: set[str],
    kinds: list[tuple[ChangeKind, ...]],
) -> None:  # D24
    base = baseline_of(entry("u", scope="user", disabled_in=before))
    inv = inventory(
        entry("u", scope="user", disabled_in=after),
        claude_project_paths={"claude": frozenset(known)},
    )
    assert [c.kinds for c in diff_inventory(base, inv).changes] == kinds


@pytest.mark.parametrize(
    ("known", "enabled"),
    [
        ({"claude-work": frozenset({"/r"})}, True),
        ({"claude": frozenset({"/r"}), "claude-work": frozenset()}, False),
        ({"claude": frozenset({"/r"})}, False),
    ],
    ids=["own-profile", "other-profile-only", "profile-missing"],
)
def test_disabled_in_uses_own_profile_paths(
    known: dict[str, frozenset[str]], enabled: bool
) -> None:
    kinds = _kinds(
        entry("u", profile="claude-work", scope="user", disabled_in=("/r",)),
        entry("u", profile="claude-work", scope="user"),
        claude_project_paths=known,
    )
    assert kinds == ([(ChangeKind.ENABLED,)] if enabled else [])


def test_enabled_in_names_the_projects_turned_on_again() -> None:
    on = ("/a", "/b", "/c", "/d", "/e")
    old = entry("u", scope="user", disabled_in=("/gone", "/off", "/other", *on))
    new = entry("u", scope="user", disabled_in=("/new", "/off"))
    known = {"claude": frozenset({"/new", "/off", *on}), "claude-work": frozenset({"/other"})}
    (change,) = _changes(old, new, claude_project_paths=known)
    assert change.kinds == (ChangeKind.ENABLED, ChangeKind.DISABLED)
    assert change.enabled_in == on


@pytest.mark.parametrize(
    ("before", "after", "kind"),
    [
        # 상태 순위만 오르고, 빠진 경로는 이제 없는 프로젝트다
        (
            [entry("u", scope="user", state=State.BLOCKED, disabled_in=("/gone", "/r"))],
            [entry("u", scope="user", disabled_in=("/r",))],
            ChangeKind.ENABLED,
        ),
        (
            [entry("u", scope="user", disabled_in=("/gone",))],
            [entry("u", scope="user", fp="fp-1")],
            ChangeKind.LAUNCH_CHANGED,
        ),
        ([], [entry("u", scope="user", disabled_in=("/r",))], ChangeKind.NEW),
        ([entry("u", scope="user", disabled_in=("/r",))], [], ChangeKind.REMOVED),
    ],
)
def test_enabled_in_is_empty_for_other_changes(
    before: list[McpEntry], after: list[McpEntry], kind: ChangeKind
) -> None:
    inv = inventory(*after, claude_project_paths={"claude": frozenset({"/r"})})
    (change,) = diff_inventory(baseline_of(*before), inv).changes
    assert (change.kinds, change.enabled_in) == ((kind,), ())


@pytest.mark.parametrize(
    ("before", "after", "changed"),
    [
        (("a",), ("b",), True),
        (("a",), ("a", "b"), True),
        (("a", "b"), ("a",), False),  # worktree 삭제로 지문이 빠지기만 함
        (("a", "b"), ("b", "a"), False),
    ],
)
def test_launch_change_only_on_new_fingerprint(
    before: tuple[str, ...], after: tuple[str, ...], changed: bool
) -> None:
    old = entry("s", op_dependent=True, launch_fps=before)
    new = entry("s", op_dependent=True, launch_fps=after)
    changes = _changes(old, new)
    assert [c.kinds for c in changes] == ([(ChangeKind.LAUNCH_CHANGED,)] if changed else [])
    assert all(c.attention for c in changes)


def test_op_added() -> None:
    (change,) = _changes(entry("s"), entry("s", op_dependent=True))
    assert change.kinds == (ChangeKind.OP_ADDED,)
    assert change.attention
    assert _changes(entry("s", op_dependent=True), entry("s")) == ()


@pytest.mark.parametrize("field", ["env_keys", "env_passthrough", "header_keys"])
@pytest.mark.parametrize(
    ("before", "after"), [((), ("A",)), (("A",), ()), (("A",), ("B",))]
)
def test_keys_changed(field: str, before: tuple[str, ...], after: tuple[str, ...]) -> None:
    old = entry("s", op_dependent=True, **{field: before})
    new = entry("s", op_dependent=True, **{field: after})
    (change,) = _changes(old, new)
    assert change.kinds == (ChangeKind.KEYS_CHANGED,)
    assert change.attention is False


def test_removed() -> None:
    gone = entry("s", op_dependent=True)
    (change,) = diff_inventory(baseline_of(gone), inventory()).changes
    assert change == EntryChange(gone.entry_id, (ChangeKind.REMOVED,), gone, None)
    assert change.attention is False


@pytest.mark.parametrize(
    ("before", "after", "reduced"),
    [
        (("deny:command", "deny:name"), ("deny:name",), True),
        (("deny:name",), ("deny:command",), True),
        (("deny:name",), ("deny:command", "deny:name"), False),
        (("deny:name",), ("deny:name",), False),
    ],
)
def test_block_reduced(before: tuple[str, ...], after: tuple[str, ...], reduced: bool) -> None:
    old = entry("s", vanta_related=True, state=State.BLOCKED, blocked_by=before)
    new = entry("s", vanta_related=True, state=State.BLOCKED, blocked_by=after)
    changes = _changes(old, new)
    assert [c.kinds for c in changes] == ([(ChangeKind.BLOCK_REDUCED,)] if reduced else [])
    assert not any(c.attention for c in changes)


@pytest.mark.parametrize(
    ("before", "after", "kinds"),
    [
        (State.BLOCKED, State.DISABLED, [(ChangeKind.BLOCK_REDUCED,)]),
        # 켜짐 쪽으로 바뀌면 ENABLED 만 낸다
        (State.BLOCKED, State.ACTIVE, [(ChangeKind.ENABLED,)]),
        # 기준값 쪽이 꺼짐 계열이 아니면 줄어든 겹이 아니다
        (State.UNREADABLE, State.BLOCKED, []),
    ],
)
def test_block_reduced_needs_off_on_both_sides(
    before: State, after: State, kinds: list[tuple[ChangeKind, ...]]
) -> None:
    old = entry("s", state=before, blocked_by=("deny:name",))
    assert _kinds(old, entry("s", state=after)) == kinds


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({}, {"state": State.BLOCKED, "blocked_by": ("deny:name",)}),
        ({}, {"state": State.PENDING}),
        ({"state": State.PENDING}, {"state": State.REJECTED}),
        ({"scope": "user"}, {"scope": "user", "disabled_in": ("/r",)}),
        ({"scope": "user", "disabled_in": ("/r",)}, {"scope": "user", "disabled_in": ("/r", "/s")}),
    ],
)
def test_off_direction_is_disabled_kind_only(
    before: dict[str, Any], after: dict[str, Any]
) -> None:
    old = entry("s", op_dependent=True, **before)
    new = entry("s", op_dependent=True, **after)
    (change,) = _changes(old, new, claude_project_paths={"claude": frozenset({"/r", "/s"})})
    assert change.kinds == (ChangeKind.DISABLED,)
    assert change.attention is False


def test_all_kinds_of_one_entry_in_definition_order() -> None:
    old = entry("s", state=State.PENDING)
    new = entry("s", op_dependent=True, fp="fp-1", env_keys=("A",))
    assert _kinds(old, new) == [
        (
            ChangeKind.ENABLED,
            ChangeKind.LAUNCH_CHANGED,
            ChangeKind.OP_ADDED,
            ChangeKind.KEYS_CHANGED,
        )
    ]


def test_new_block_with_other_changes() -> None:
    new = entry("s", state=State.BLOCKED, blocked_by=("deny:name",), fp="fp-1")
    (change,) = _changes(entry("s", op_dependent=True), new)
    assert change.kinds == (ChangeKind.LAUNCH_CHANGED, ChangeKind.DISABLED)
    # 지금 꺼져 있으면 경고 종류가 있어도 주의 대상이 아니다
    assert change.attention is False


def test_enabled_in_one_project_and_disabled_in_another() -> None:
    old = entry("u", scope="user", disabled_in=("/r",))
    new = entry("u", scope="user", disabled_in=("/s",))
    known = {"claude": frozenset({"/r", "/s"})}
    assert _kinds(old, new, claude_project_paths=known) == [
        (ChangeKind.ENABLED, ChangeKind.DISABLED)
    ]


def test_failed_source_hides_removed() -> None:  # Review Focus 5
    base = baseline_of(entry("u", profile="claude"), entry("w", profile="claude-team"))
    inv = inventory(
        entry("w", profile="claude-team"),
        failures=(ReadFailure("/h/.claude.json", "source", ("claude:claude:",)),),
    )
    assert diff_inventory(base, inv).changes == ()


def test_failure_hides_only_its_prefixes() -> None:
    kept = entry("k", profile="claude-work")
    base = baseline_of(
        entry("a", profile="claude"),
        entry("b", client="codex", profile="codex"),
        entry("c", client="cursor", profile="-"),
        kept,
    )
    inv = inventory(
        failures=(
            ReadFailure("/h/exceptions", "exceptions", ()),
            ReadFailure("/h/a", "source", ("claude:claude:",)),
            ReadFailure("/h/b", "state", ("none:", "codex:codex:")),
            ReadFailure("/h/c", "source", ("cursor:-:",)),
        )
    )
    assert [(c.entry_id, c.kinds) for c in diff_inventory(base, inv).changes] == [
        (kept.entry_id, (ChangeKind.REMOVED,))
    ]


def test_changes_are_sorted_by_entry_id_and_repeatable() -> None:
    old = (entry("d"), entry("b"))
    now = (entry("c"), entry("a"), entry("d", fp="fp-1"))
    base = baseline_of(*old)
    inv = inventory(*now)
    first = diff_inventory(base, inv)
    assert [c.entry_id for c in first.changes] == [entry(n).entry_id for n in "abcd"]
    assert diff_inventory(base, inv) == first
    assert base == baseline_of(*old)
    assert inv == inventory(*now)
