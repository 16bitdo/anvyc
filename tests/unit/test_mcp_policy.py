"""Claude Code 의 MCP 차단·허용·승인 판정."""
from __future__ import annotations

from collections.abc import Mapping, Sequence

import pytest

from anvyc.core.mcp_model import State
from anvyc.core.mcp_policy import (
    AccessLists,
    McpjsonApproval,
    ServerRef,
    blocked_reasons,
    claude_state,
    expand_vars,
    merge_access_lists,
    merge_approvals,
    url_matches,
)

STDIO = ServerRef("vanta", "stdio", ("/h/.local/bin/start-vanta-mcp.sh",), None)
ENV = {"HOME": "/h"}


def lists(
    denied: Sequence[Mapping[str, object]] = (),
    allowed: Sequence[Mapping[str, object]] | None = None,
) -> AccessLists:
    return AccessLists(tuple(denied), None if allowed is None else tuple(allowed))


def test_deny_name_and_command_all_reasons() -> None:
    both = lists(
        [{"serverName": "vanta"}, {"serverCommand": ["${HOME}/.local/bin/start-vanta-mcp.sh"]}]
    )
    assert blocked_reasons(STDIO, both, environ=ENV) == ("deny:command", "deny:name")


def test_command_match_is_exact_per_argument() -> None:
    longer = lists([{"serverCommand": ["/h/.local/bin/start-vanta-mcp.sh", "--x"]}])
    assert blocked_reasons(STDIO, longer, environ=ENV) == ()
    with_args = ServerRef("n", "stdio", ("npx", "-y", "pkg"), None)
    assert blocked_reasons(with_args, lists([{"serverCommand": ["npx"]}]), environ={}) == ()


@pytest.mark.parametrize(
    ("pattern", "url", "hit"),
    [
        ("https://api.vanta.com/*", "https://api.vanta.com/mcp", True),
        ("https://*.vanta.com", "https://api.vanta.com/x/y", True),
        ("https://api.vanta.com", "https://api.vanta.com:8443/x", False),
        ("https://*.vanta.com", "https://api.vanta.com:8443/x", True),
        ("*://api.vanta.com", "http://api.vanta.com/", True),
        ("https://api.vanta.com/MCP", "https://API.VANTA.COM/MCP", True),
        ("https://api.vanta.com", "https://api.vanta.com./mcp", True),
        ("https://api.vanta.com/MCP", "https://api.vanta.com/mcp", False),
        # 포트
        ("https://h:8443/*", "https://h:8443/a", True),
        ("https://h:8443/*", "https://h/a", False),
        ("https://h:*/*", "https://h/a", True),
        ("https://h:*/*", "https://h:9/a", True),
        ("https://*.h.com:8443", "https://a.h.com/x", False),
        ("*://h", "https://h:443/a", True),
        ("h/*", "https://h/a", False),
        # 빈 경로·쿼리·조각
        ("https://h/", "https://h", True),
        ("https://h/a?x=1", "https://h/a?x=1", True),
        ("https://h/a?x=1", "https://h/a?x=2", False),
        ("https://h/a", "https://h/a#frag", True),
        ("HTTPS://H/a", "https://h/a", True),
        ("https://*.vanta.com", "https://evil.com/x.vanta.com", False),
        ("https://h/a*a", "https://h/a", False),
        ("https://[::1]:8080/*", "http://[::1]:8080/a", False),
        ("http://[::1]:8080/*", "http://[::1]:8080/a", True),
        # 별표 사이의 조각
        ("https://h/*mcp*", "https://h/a/mcp/x", True),
        ("https://h/*mcp*", "https://h/a/x", False),
        ("https://h/*a*b*", "https://h/b-a", False),
        # 패턴 호스트 끝의 점
        ("https://api.vanta.com./*", "https://api.vanta.com/mcp", True),
    ],
)
def test_url_matches(pattern: str, url: str, hit: bool) -> None:
    assert url_matches(pattern, url) is hit


@pytest.mark.parametrize("url", ["https://[::1", "https://h:bad/", "https://h:${PORT}/"])
def test_unparsable_url_does_not_match(url: str) -> None:
    assert url_matches("https://*", url) is False


def test_many_stars_do_not_backtrack() -> None:
    assert url_matches("https://h/" + "*a" * 30, "https://h/" + "a" * 60 + "b") is False
    # 끝이 `*` 이면 끝 조각에서 걸러지지 않고 가운데 조각 찾기까지 간다
    assert url_matches("https://h/" + "*a" * 30 + "*", "https://h/" + "a" * 29 + "b" * 30) is False


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("${HOME}/x", "/h/x"),
        ("${EMPTY:-d}", ""),
        ("${NONE:-d}", "d"),
        ("${NONE:-}", ""),
        ("${NONE}", "${NONE}"),
        ("$HOME", "$HOME"),
        ("${1X}", "${1X}"),
    ],
)
def test_expand_vars(text: str, expected: str) -> None:
    assert expand_vars(text, {"HOME": "/h", "EMPTY": ""}) == expected


def test_allowlist_rules() -> None:
    a = ServerRef("a", "stdio", ("x",), None)
    assert blocked_reasons(a, lists(), environ={}) == ()
    assert blocked_reasons(a, lists(allowed=[]), environ={}) == ("allowlist",)
    assert blocked_reasons(a, lists(allowed=[{"serverName": "a"}]), environ={}) == ()
    by_cmd: list[Mapping[str, object]] = [{"serverName": "a"}, {"serverCommand": ["y"]}]
    assert blocked_reasons(a, lists(allowed=by_cmd), environ={}) == ("allowlist",)
    remote = ServerRef("r", "http", None, "https://other/x")
    by_url: list[Mapping[str, object]] = [{"serverName": "r"}, {"serverUrl": "https://ok/*"}]
    assert blocked_reasons(remote, lists(allowed=by_url), environ={}) == ("allowlist",)
    assert blocked_reasons(a, lists(allowed=[]), environ={}, skip_allowlist=True) == ()


@pytest.mark.parametrize(
    ("environ", "reasons"),
    [({}, ()), ({"MCP_HOST": "bad"}, ("allowlist",)), ({"MCP_HOST": "ok"}, ())],
)
def test_allowlist_does_not_block_unexpanded_url(
    environ: dict[str, str], reasons: tuple[str, ...]
) -> None:
    remote = ServerRef("r", "http", None, "https://${MCP_HOST}/mcp")
    by_url = lists(allowed=[{"serverUrl": "https://ok/*"}])
    assert blocked_reasons(remote, by_url, environ=environ) == reasons


def test_allowlist_does_not_block_unexpanded_command() -> None:
    stdio = ServerRef("s", "stdio", ("run", "${X}"), None)
    by_cmd = lists(allowed=[{"serverCommand": ["run", "a"]}])
    assert blocked_reasons(stdio, by_cmd, environ={}) == ()
    assert blocked_reasons(stdio, by_cmd, environ={"X": "b"}) == ("allowlist",)


def test_unexpanded_variable_does_not_bypass_name_empty_or_deny_lists() -> None:
    stdio = ServerRef("s", "stdio", ("${X}",), None)
    remote = ServerRef("r", "http", None, "https://${X}/mcp")
    for server in (stdio, remote):
        by_name = lists(allowed=[{"serverName": "other"}])
        assert blocked_reasons(server, by_name, environ={}) == ("allowlist",)
        assert blocked_reasons(server, lists(allowed=[]), environ={}) == ("allowlist",)
        denied = lists([{"serverName": server.name}])
        assert blocked_reasons(server, denied, environ={}) == ("deny:name",)


@pytest.mark.parametrize(
    ("environ", "reasons"),
    [({}, ()), ({"TOOLS": "/opt"}, ()), ({"TOOLS": "/x"}, ("allowlist",))],
)
def test_allowlist_does_not_block_unexpanded_command_entry(
    environ: dict[str, str], reasons: tuple[str, ...]
) -> None:
    stdio = ServerRef("s", "stdio", ("/opt/run",), None)
    by_cmd = lists(allowed=[{"serverCommand": ["/other"]}, {"serverCommand": ["${TOOLS}/run"]}])
    assert blocked_reasons(stdio, by_cmd, environ=environ) == reasons


@pytest.mark.parametrize(
    ("environ", "reasons"),
    [({}, ()), ({"BASE": "https://h"}, ()), ({"BASE": "https://x"}, ("allowlist",))],
)
def test_allowlist_does_not_block_unexpanded_url_entry(
    environ: dict[str, str], reasons: tuple[str, ...]
) -> None:
    remote = ServerRef("r", "http", None, "https://h/mcp")
    by_url = lists(allowed=[{"serverUrl": "${BASE}/mcp"}])
    assert blocked_reasons(remote, by_url, environ=environ) == reasons


def test_unexpanded_entry_of_unrequired_kind_does_not_lift_the_block() -> None:
    stdio = ServerRef("s", "stdio", ("run",), None)
    mixed = lists(allowed=[{"serverCommand": ["other"]}, {"serverUrl": "${BASE}/mcp"}])
    assert blocked_reasons(stdio, mixed, environ={}) == ("allowlist",)
    by_name = lists(allowed=[{"serverName": "${N}"}])
    assert blocked_reasons(stdio, by_name, environ={}) == ("allowlist",)


def test_deny_beats_allow() -> None:
    both = lists([{"serverName": "vanta"}], [{"serverName": "vanta"}])
    assert blocked_reasons(STDIO, both, environ=ENV) == ("deny:name",)


def test_reasons_are_sorted_with_allowlist_first() -> None:
    both = lists([{"serverName": "vanta"}], [])
    assert blocked_reasons(STDIO, both, environ=ENV) == ("allowlist", "deny:name")


@pytest.mark.parametrize("transport", ["http", "sse", "unknown"])
def test_url_entries_apply_to_remote_only(transport: str) -> None:
    remote = ServerRef("r", transport, ("x",), "https://h/a")
    denied = lists([{"serverCommand": ["x"]}, {"serverUrl": "https://${H}/*"}])
    assert blocked_reasons(remote, denied, environ={"H": "h"}) == ("deny:url",)
    by_url: list[Mapping[str, object]] = [{"serverUrl": "https://h/*"}]
    assert blocked_reasons(remote, lists(allowed=by_url), environ={}) == ()


def test_url_entries_do_not_apply_to_stdio_or_missing_url() -> None:
    stdio = ServerRef("s", "stdio", ("x",), "https://h/a")
    assert blocked_reasons(stdio, lists([{"serverUrl": "https://h/*"}]), environ={}) == ()
    no_url = ServerRef("r", "http", None, None)
    assert blocked_reasons(no_url, lists([{"serverUrl": "*://*"}]), environ={}) == ()


def test_project_files_add_allow_but_not_deny() -> None:  # P3
    proj: dict[str, object] = {
        "deniedMcpServers": [{"serverName": "vanta"}],
        "allowedMcpServers": [{"serverName": "z"}],
    }
    merged = merge_access_lists(managed=None, user=[{}], project=[proj])
    assert merged.denied == () and merged.allowed == ({"serverName": "z"},)


def test_deny_from_managed_and_user() -> None:
    merged = merge_access_lists(
        managed={"deniedMcpServers": [{"serverName": "m"}]},
        user=[{"deniedMcpServers": [{"serverName": "u"}]}],
    )
    assert merged.denied == ({"serverName": "m"}, {"serverName": "u"})
    assert merged.allowed is None


def test_allowlists_from_all_sources_are_joined() -> None:
    merged = merge_access_lists(
        managed={"allowedMcpServers": [{"serverName": "m"}]},
        user=[{"allowedMcpServers": [{"serverName": "u"}]}],
        project=[{"allowedMcpServers": [{"serverName": "p"}]}],
    )
    assert merged.allowed == ({"serverName": "m"}, {"serverName": "u"}, {"serverName": "p"})


def test_managed_only_allowlist() -> None:  # P6
    managed: dict[str, object] = {
        "allowManagedMcpServersOnly": True,
        "allowedMcpServers": [{"serverName": "m"}],
    }
    merged = merge_access_lists(
        managed=managed,
        user=[{"allowedMcpServers": [{"serverName": "u"}]}],
        project=[{"allowedMcpServers": [{"serverName": "p"}]}],
    )
    assert merged.allowed == ({"serverName": "m"},)


def test_managed_only_without_managed_allowlist_blocks_nothing() -> None:
    merged = merge_access_lists(
        managed={"allowManagedMcpServersOnly": True}, user=[{"allowedMcpServers": []}]
    )
    assert merged.allowed is None


def test_managed_only_requires_true() -> None:
    merged = merge_access_lists(
        managed={"allowManagedMcpServersOnly": "true"},
        user=[{"allowedMcpServers": [{"serverName": "u"}]}],
    )
    assert merged.allowed == ({"serverName": "u"},)


BAD_ENTRIES: list[object] = [
    None,
    "vanta",
    [],
    {},
    {"serverName": ""},
    {"serverName": 1},
    {"serverCommand": []},
    {"serverCommand": "x"},
    {"serverCommand": ["x", 1]},
    {"serverUrl": None},
    {"other": "x"},
    {"serverName": "vanta", "serverUrl": "https://h"},
]


def test_bad_entries_are_dropped_one_by_one() -> None:
    mixed = [*BAD_ENTRIES, {"serverName": "ok"}]
    merged = merge_access_lists(
        managed=None, user=[{"deniedMcpServers": mixed, "allowedMcpServers": mixed}]
    )
    assert merged.denied == ({"serverName": "ok"},)
    assert merged.allowed == ({"serverName": "ok"},)


def test_allowlist_of_only_bad_entries_is_absent_but_empty_blocks() -> None:
    bad = merge_access_lists(managed=None, user=[{"allowedMcpServers": BAD_ENTRIES}])
    assert bad.allowed is None
    empty = merge_access_lists(managed=None, user=[{"allowedMcpServers": []}])
    assert empty.allowed == ()


@pytest.mark.parametrize("value", [None, 1, "x", {"serverName": "a"}, True])
def test_non_list_values_are_absent(value: object) -> None:
    merged = merge_access_lists(
        managed=None, user=[{"deniedMcpServers": value, "allowedMcpServers": value}]
    )
    assert merged == AccessLists((), None)


def test_non_mapping_sources_are_ignored() -> None:
    odd: list[Mapping[str, object]] = [None, 1, "x", []]  # type: ignore[list-item]
    merged = merge_access_lists(managed=odd[3], user=odd, project=odd)
    assert merged == AccessLists((), None)
    assert merge_approvals(*odd) == McpjsonApproval(frozenset(), frozenset(), False)


def test_approval_ignores_odd_values() -> None:
    ap = merge_approvals(
        {"enabledMcpjsonServers": "p", "disabledMcpjsonServers": ["q", 1, None, ["r"]]},
        {"enabledMcpjsonServers": ["p", {}], "enableAllProjectMcpServers": "true"},
    )
    assert ap == McpjsonApproval(frozenset({"p"}), frozenset({"q"}), False)


def test_mcpjson_approval_and_states() -> None:
    ap = merge_approvals({"enabledMcpjsonServers": ["p"]}, {"disabledMcpjsonServers": ["p"]})
    assert claude_state(scope="project", name="p", reasons=(), approval=ap) is State.REJECTED
    everything = merge_approvals({"enableAllProjectMcpServers": True})
    assert claude_state(scope="project", name="q", reasons=(), approval=everything) is State.ACTIVE
    one = merge_approvals({"enabledMcpjsonServers": ["p"]})
    assert claude_state(scope="project", name="p", reasons=(), approval=one) is State.ACTIVE
    off_wins = merge_approvals(
        {"disabledMcpjsonServers": ["p"], "enableAllProjectMcpServers": True}
    )
    assert claude_state(scope="project", name="p", reasons=(), approval=off_wins) is State.REJECTED
    none = merge_approvals()
    assert claude_state(scope="project", name="q", reasons=(), approval=none) is State.PENDING
    assert claude_state(scope="project", name="q", reasons=()) is State.PENDING
    off = frozenset({"l"})
    assert claude_state(scope="local", name="l", reasons=(), project_disabled=off) is State.DISABLED
    assert claude_state(scope="user", name="u", reasons=("deny:name",)) is State.BLOCKED
    assert claude_state(scope="user", name="u", reasons=()) is State.ACTIVE
