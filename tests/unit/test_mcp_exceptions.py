"""승인 예외 로드·검증·지문·일치 시험."""
from __future__ import annotations

import hashlib
import os
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from anvyc.core.mcp_exceptions import (
    ExceptionError,
    ExceptionsLoad,
    McpException,
    applicable_exception,
    is_vanta_exception,
    load_exceptions,
)
from anvyc.core.mcp_inventory import InventoryPaths, collect
from anvyc.core.mcp_model import Inventory, McpEntry, PluginFact

from ._mcp_env import claude_profile, entry, fake_home, write_json, write_text

PLUGIN = "vanta@claude-plugins-official"
EXC: dict[str, Any] = {
    "client": "claude",
    "profile": "claude-work",
    "plugin": PLUGIN,
    "reason": "감사 대응",
    "approved_on": "2026-12-15",
    "expires_on": "2027-01-15",
}
TODAY = date(2026, 12, 20)


def home_cfg(home: Path, items: object, name: str = "anvyc.yaml") -> Path:
    return write_text(
        home / ".anvyc" / name, yaml.safe_dump({"doctor": {"mcp_exceptions": items}})
    )


def load_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, items: object) -> ExceptionsLoad:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, items)
    return load_exceptions(home=home, cwd=tmp_path)


def load_items_at(home: Path, cwd: Path, items: object) -> ExceptionsLoad:
    home_cfg(home, items)
    return load_exceptions(home=home, cwd=cwd)


def without(*keys: str) -> dict[str, Any]:
    return {k: v for k, v in EXC.items() if k not in keys}


def make_exc(**kw: Any) -> McpException:
    fields: dict[str, Any] = {
        "index": 1,
        "client": "claude",
        "profile": None,
        "scope": None,
        "project": None,
        "name": "srv",
        "plugin": None,
        "reason": "감사 대응",
        "approved_on": date(2026, 12, 15),
        "expires_on": date(2027, 1, 15),
    }
    fields.update(kw)
    return McpException(**fields)


def plugin_fact(**kw: Any) -> PluginFact:
    fields: dict[str, Any] = {
        "client": "claude",
        "profile": "claude-work",
        "plugin_id": PLUGIN,
        "enabled": True,
        "scope": "user",
        "project": None,
        "source": "test",
    }
    fields.update(kw)
    return PluginFact(**fields)


def inventory(*entries: Any) -> Inventory:
    return Inventory(
        entries=tuple(entries),
        registrations=tuple(entries),
        plugins=(),
        failures=(),
        skipped_paths=(),
        claude_project_paths={},
    )


def as_load(*excs: McpException) -> ExceptionsLoad:
    return ExceptionsLoad(valid=excs, errors=(), ignored_files=(), unreadable_files=())


# ── 읽기 ────────────────────────────────────────────────────────────────


def test_home_only_and_cwd_file_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D13
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])
    proj = tmp_path / "proj"
    write_text(
        proj / "anvyc.yaml",
        yaml.safe_dump({"doctor": {"mcp_exceptions": [dict(EXC, profile="claude")]}}),
    )
    load = load_exceptions(home=home, cwd=proj)
    assert [e.profile for e in load.valid] == ["claude-work"]
    assert load.ignored_files == (str(proj / "anvyc.yaml"),)


def test_loaded_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    item = {
        "client": "codex",
        "profile": "p",
        "scope": "project",
        "project": "/work/x",
        "name": "srv",
        "reason": "r",
        "approved_on": date(2026, 12, 15),
        "expires_on": "2027-01-15",
    }
    load = load_items(tmp_path, monkeypatch, [item])
    assert load == as_load(
        McpException(
            index=1,
            client="codex",
            profile="p",
            scope="project",
            project="/work/x",
            name="srv",
            plugin=None,
            reason="r",
            approved_on=date(2026, 12, 15),
            expires_on=date(2027, 1, 15),
        )
    )


def test_index_counts_every_item_from_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = load_items(tmp_path, monkeypatch, [EXC, "x", EXC, "y"])
    assert [e.index for e in load.valid] == [1, 3]
    assert [e.index for e in load.errors] == [2, 4]


def test_defaults_to_path_home_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])
    proj = tmp_path / "proj"
    home_cfg(proj, [EXC])
    monkeypatch.chdir(proj)
    load = load_exceptions()
    assert len(load.valid) == 1
    assert load.ignored_files == (str(Path.cwd() / ".anvyc" / "anvyc.yaml"),)


def test_removed_cwd_is_treated_as_no_cwd_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])

    def gone(cls: type[Path]) -> Path:
        raise FileNotFoundError

    monkeypatch.setattr(Path, "cwd", classmethod(gone))
    load = load_exceptions(home=home)
    assert len(load.valid) == 1
    assert load.ignored_files == ()


def test_no_config_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    assert load_exceptions(home=home, cwd=tmp_path) == as_load()


def test_config_dir_being_a_file_means_no_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".anvyc", "x")
    assert load_exceptions(home=home, cwd=tmp_path) == as_load()


def test_host_overlay_replaces_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC, dict(EXC, profile="claude-team")])
    home_cfg(home, [dict(EXC, profile="only-host")], "anvyc.testhost.yaml")
    home_cfg(home, [dict(EXC, profile="other-host")], "anvyc.otherhost.yaml")
    load = load_exceptions(home=home, cwd=tmp_path)
    assert [e.profile for e in load.valid] == ["only-host"]
    assert load.ignored_files == ()


def test_overlay_alone_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC], "anvyc.testhost.yaml")
    assert len(load_exceptions(home=home, cwd=tmp_path).valid) == 1


@pytest.mark.parametrize("overlay", ["", "other: 1\n", "doctor:\n  other: 1\n"])
def test_overlay_without_list_keeps_base(
    overlay: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])
    write_text(home / ".anvyc" / "anvyc.testhost.yaml", overlay)
    load = load_exceptions(home=home, cwd=tmp_path)
    assert (len(load.valid), load.unreadable_files) == (1, ())


@pytest.mark.parametrize("name", ["anvyc.yaml", "anvyc.testhost.yaml"])
@pytest.mark.parametrize(
    "text",
    [
        "doctor: [",
        "- a\n",
        "false\n",
        "d: 2026-02-30\n",  # ValueError
        "d: " + "[" * 100_000,  # RecursionError
        "d: !!timestamp x\n",  # AttributeError
        "d: !!bool x\n",  # KeyError
        "d: !!int ''\n",  # IndexError
        "d: !!timestamp {=: x}\n",  # TypeError
        "d: 1" + ":0" * 200 + ".0\n",  # OverflowError
        'd: "\\UFFFFFFFF"\n',  # 파이썬 버전에 따라 ValueError 나 OverflowError
    ],
    ids=[
        "syntax", "list", "false", "date", "deep", "timestamp", "bool", "int", "mapping",
        "sexagesimal", "codepoint",
    ],
)
def test_unreadable_home_config_drops_exceptions(
    name: str, text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # D23
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC, "bad"])
    before = load_exceptions(home=home, cwd=tmp_path)
    assert before.unreadable_files == ()
    assert (len(before.valid), len(before.errors)) == (1, 1)
    write_text(home / ".anvyc" / name, text)
    load = load_exceptions(home=home, cwd=tmp_path)
    assert (load.valid, load.errors) == ((), ())
    assert load.unreadable_files == (str(home / ".anvyc" / name),)


def test_both_unreadable_files_are_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    base = write_text(home / ".anvyc" / "anvyc.yaml", "- a\n")
    overlay = write_text(home / ".anvyc" / "anvyc.testhost.yaml", "- a\n")
    load = load_exceptions(home=home, cwd=tmp_path)
    assert load.unreadable_files == (str(base), str(overlay))


@pytest.mark.parametrize("name", ["anvyc.yaml", "anvyc.testhost.yaml"])
@pytest.mark.parametrize("kind", ["dir", "fifo", "dangling", "loop", "no-permission"])
def test_home_path_that_cannot_be_read(
    name: str, kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    other = "anvyc.testhost.yaml" if name == "anvyc.yaml" else "anvyc.yaml"
    home_cfg(home, [EXC], other)
    path = home / ".anvyc" / name
    if kind == "dir":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)  # 열면 멈춘다
    elif kind == "dangling":
        path.symlink_to(home / "nowhere")
    elif kind == "loop":
        path.symlink_to(path)
    else:
        home_cfg(home, [EXC], name)
        path.chmod(0)
    load = load_exceptions(home=home, cwd=tmp_path)
    assert load.valid == ()
    assert load.unreadable_files == (str(path),)


def test_config_dir_without_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])
    folder = home / ".anvyc"
    folder.chmod(0)
    try:
        load = load_exceptions(home=home, cwd=tmp_path)
    finally:
        folder.chmod(0o700)
    assert load.valid == ()
    assert load.unreadable_files == (
        str(folder / "anvyc.yaml"),
        str(folder / "anvyc.testhost.yaml"),
    )


def test_self_referencing_mappings_in_both_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    base = write_text(home / ".anvyc" / "anvyc.yaml", "x: &a {y: *a}\n")
    overlay = write_text(home / ".anvyc" / "anvyc.testhost.yaml", "x: &a {y: *a}\n")
    load = load_exceptions(home=home, cwd=tmp_path)
    assert load.valid == ()
    assert load.unreadable_files == (str(base), str(overlay))


@pytest.mark.parametrize(
    "text",
    ["", "doctor:\n", "doctor: 3\n", "doctor: [a]\n", "doctor:\n  mcp_exceptions:\n",
     "doctor:\n  mcp_exceptions: []\n"],
)
def test_no_exceptions_and_no_errors(
    text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(home / ".anvyc" / "anvyc.yaml", text)
    assert load_exceptions(home=home, cwd=tmp_path) == as_load()


@pytest.mark.parametrize("value", ["vanta", {}, {"a": EXC}, 0, False, ""])
def test_non_list_is_one_error(
    value: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = load_items(tmp_path, monkeypatch, value)
    assert load.valid == ()
    assert [(e.index, e.target, e.vanta) for e in load.errors] == [(0, "-", False)]


# ── 작업 폴더 쪽 ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rel",
    [
        "anvyc.yaml",
        "anvyc.testhost.yaml",
        ".anvyc/anvyc.yaml",
        ".anvyc/anvyc.testhost.yaml",
    ],
)
def test_each_cwd_file_is_reported_and_not_applied(
    rel: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    proj = tmp_path / "proj"
    path = write_text(proj / rel, yaml.safe_dump({"doctor": {"mcp_exceptions": [EXC]}}))
    load = load_exceptions(home=home, cwd=proj)
    assert load.valid == ()
    assert load.ignored_files == (str(path),)


def test_all_cwd_files_are_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    proj = tmp_path / "proj"
    first = home_cfg(proj, [EXC])
    second = write_text(proj / "anvyc.yaml", "doctor:\n  mcp_exceptions: oops\n")
    load = load_exceptions(home=home, cwd=proj)
    assert load.ignored_files == (str(second), str(first))
    assert load.errors == ()


@pytest.mark.parametrize(
    "text",
    [
        "doctor: [",
        "- a\n",
        "doctor: 3\n",
        "doctor:\n  mcp_exceptions: []\n",
        "doctor:\n  mcp_exceptions:\n",
        "other: 1\n",
    ],
)
def test_cwd_file_without_exceptions_is_silent(
    text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])
    proj = tmp_path / "proj"
    write_text(proj / "anvyc.yaml", text)
    load = load_exceptions(home=home, cwd=proj)
    assert len(load.valid) == 1
    assert (load.ignored_files, load.unreadable_files) == ((), ())


def test_cwd_file_with_overflowing_value_keeps_home_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])
    proj = tmp_path / "proj"
    write_text(proj / "anvyc.yaml", "d: 1" + ":0" * 200 + ".0\n")
    load = load_exceptions(home=home, cwd=proj)
    assert len(load.valid) == 1
    assert (load.ignored_files, load.unreadable_files) == ((), ())


@pytest.mark.parametrize("sub", [".", ".anvyc", "link"])
def test_home_files_seen_from_cwd_are_not_ignored_files(
    sub: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])
    home_cfg(home, [EXC], "anvyc.testhost.yaml")
    (home / "link").mkdir()
    (home / "link" / ".anvyc").symlink_to(home / ".anvyc")
    load = load_exceptions(home=home, cwd=home / sub)
    assert len(load.valid) == 1
    assert load.ignored_files == ()


def test_cwd_overlay_lookup_error_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 3.11·3.12 의 is_file 은 폴더 권한 오류를 그대로 낸다
    home = fake_home(tmp_path, monkeypatch)
    home_cfg(home, [EXC])
    proj = tmp_path / "proj"
    path = write_text(proj / "anvyc.yaml", "doctor:\n  mcp_exceptions: [a]\n")

    def refuse(base: Path) -> Path | None:
        raise PermissionError

    monkeypatch.setattr("anvyc.core.mcp_exceptions._resolve_overlay", refuse)
    load = load_exceptions(home=home, cwd=proj)
    assert len(load.valid) == 1
    assert load.ignored_files == (str(path),)


def test_printed_paths_are_printable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_home = fake_home(tmp_path, monkeypatch)
    write_text(real_home / ".anvyc" / "anvyc.yaml", "- a\n")
    proj = tmp_path / "p\x1bq"
    write_text(proj / "anvyc.yaml", "doctor:\n  mcp_exceptions: [a]\n")
    link = tmp_path / "h\x1bi"
    link.symlink_to(real_home)
    load = load_exceptions(home=link, cwd=proj)
    assert load.ignored_files == (str(tmp_path / "p\\x1bq" / "anvyc.yaml"),)
    assert load.unreadable_files == (str(tmp_path / "h\\x1bi" / ".anvyc" / "anvyc.yaml"),)


# ── 검증 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        without("reason"),
        dict(EXC, name="vanta"),
        without("plugin"),
        dict(EXC, expires_on="2027/01/15"),
        dict(EXC, expires_on="2026-12-01"),
        dict(EXC, expire_on="2027-01-15"),
        "vanta",
    ],
)
def test_validation_errors(
    bad: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = load_items(tmp_path, monkeypatch, [bad])
    assert load.valid == ()
    assert len(load.errors) == 1


NAMED = dict(without("plugin"), name="srv")
# 프로필이 저장되지 않는 등록(Cursor·Desktop·managed)에 쓰는 모양
ANY_PROFILE = dict(without("plugin", "profile"), name="srv")


@pytest.mark.parametrize(
    ("bad", "key"),
    [
        (without("client"), "client"),
        (dict(EXC, client="PLANTED"), "client"),
        (dict(EXC, client=["claude"]), "client"),
        (dict(NAMED, name=""), "name"),
        (dict(NAMED, name=3), "name"),
        (dict(EXC, plugin=None), "plugin"),
        (dict(EXC, client="codex"), "plugin"),
        (dict(EXC, reason="  "), "reason"),
        (dict(EXC, reason=3), "reason"),
        (dict(EXC, profile=None), "profile"),
        (dict(EXC, profile=""), "profile"),
        (dict(EXC, scope=None), "scope"),
        (dict(EXC, scope="PLANTED"), "scope"),
        (dict(EXC, project=None), "project"),
        (dict(EXC, project="PLANTED/x"), "project"),
        (dict(EXC, project="~/PLANTED"), "project"),
        (without("approved_on"), "approved_on"),
        (without("expires_on"), "expires_on"),
        (dict(EXC, approved_on="20261215"), "approved_on"),
        (dict(EXC, approved_on="2026-W51-2"), "approved_on"),
        (dict(EXC, approved_on="2026-02-30"), "approved_on"),
        (dict(EXC, approved_on="２０２６-12-15"), "approved_on"),
        (dict(EXC, approved_on=20261215), "approved_on"),
        (dict(EXC, expires_on="2027-01-15 "), "expires_on"),
        # 어떤 등록에도 맞을 수 없는 조합
        (dict(EXC, scope="local"), "scope"),
        (dict(NAMED, client="codex", scope="local"), "scope"),
        (dict(NAMED, client="codex", scope="managed"), "scope"),
        (dict(NAMED, client="cursor", scope="local"), "scope"),
        (dict(NAMED, client="claude-desktop", scope="project"), "scope"),
        (dict(NAMED, scope="user", project="/PLANTED"), "project"),
        (dict(ANY_PROFILE, scope="managed", project="/PLANTED"), "project"),
        (dict(ANY_PROFILE, client="claude-desktop", project="/PLANTED"), "project"),
        (dict(NAMED, client="cursor"), "profile"),
        (dict(NAMED, client="claude-desktop"), "profile"),
        (dict(NAMED, scope="managed"), "profile"),
    ],
)
def test_error_names_the_key_and_not_the_value(
    bad: dict[str, Any], key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = load_items(tmp_path, monkeypatch, [bad])
    assert load.valid == ()
    (error,) = load.errors
    assert error.problem.startswith(f"{key}:")
    assert "PLANTED" not in error.problem
    assert "감사" not in f"{error.problem} {error.target}"


def test_datetime_is_not_a_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(
        home / ".anvyc" / "anvyc.yaml",
        "doctor:\n  mcp_exceptions:\n    - {client: claude, name: s, reason: r,"
        " approved_on: 2026-12-15, expires_on: 2027-01-15 10:00:00}\n",
    )
    load = load_exceptions(home=home, cwd=tmp_path)
    assert load.valid == ()
    assert load.errors[0].problem.startswith("expires_on:")


@pytest.mark.parametrize(
    "good",
    [
        dict(EXC, expires_on=EXC["approved_on"]),
        NAMED,
        dict(NAMED, client="codex"),
        dict(ANY_PROFILE, client="cursor"),
        dict(ANY_PROFILE, client="claude-desktop"),
        dict(NAMED, client="cursor", profile="-"),
        dict(EXC, scope="user"),
        dict(EXC, scope="project"),
        dict(without("profile"), scope="managed"),
        dict(EXC, scope="managed", profile="-"),
        dict(EXC, project="/work/x"),
        dict(NAMED, scope="local", project="/work/x"),
    ],
)
def test_accepted_forms(
    good: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = load_items(tmp_path, monkeypatch, [good])
    assert (len(load.valid), load.errors) == (1, ())


def test_unknown_key_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load = load_items(tmp_path, monkeypatch, [dict(EXC, **{"exp\x1bire": "PLANTED"})])
    (error,) = load.errors
    assert "exp\\x1bire" in error.problem
    assert "PLANTED" not in error.problem


def test_missing_space_after_colon_does_not_show_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(
        home / ".anvyc" / "anvyc.yaml",
        "doctor:\n  mcp_exceptions:\n    - {client: claude, name: s, reason:감사 대응,"
        " approved_on: 2026-12-15, expires_on: 2027-01-15}\n",
    )
    load = load_exceptions(home=home, cwd=tmp_path)
    (error,) = load.errors
    assert "reason" in error.problem
    assert "감사" not in error.problem
    assert "대응" not in error.problem


@pytest.mark.parametrize(
    ("bad", "problem"),
    [
        (dict(EXC, scope="local"), "scope: 이 대상에는 user·project·managed 만 있다"),
        (
            dict(NAMED, client="codex", scope="local"),
            "scope: 이 대상에는 user·project 만 있다",
        ),
        (
            dict(ANY_PROFILE, client="claude-desktop", scope="local"),
            "scope: 이 대상에는 user 만 있다",
        ),
        (
            dict(NAMED, scope="user", project="/work/x"),
            "project: scope 가 local·project 인 등록에만 쓴다",
        ),
        (dict(NAMED, client="cursor"), "profile: 이 대상에는 프로필이 없다"),
    ],
)
def test_impossible_combination_message(
    bad: dict[str, Any], problem: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = load_items(tmp_path, monkeypatch, [bad])
    assert [e.problem for e in load.errors] == [problem]


def test_comma_in_an_unquoted_reason_is_not_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    write_text(
        home / ".anvyc" / "anvyc.yaml",
        "doctor:\n  mcp_exceptions:\n    - {client: claude, name: s, reason: 감사, 대응,"
        " approved_on: 2026-12-15, expires_on: 2027-01-15}\n",
    )
    (error,) = load_exceptions(home=home, cwd=tmp_path).errors
    assert error.problem == "값이 없는 모르는 키가 있다(사유에 쉼표가 있으면 따옴표로 감싼다)"
    assert "감사" not in error.problem and "대응" not in error.problem


def test_unknown_key_with_a_value_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = load_items(tmp_path, monkeypatch, [dict(EXC, expire_on="2027-01-15")])
    assert [e.problem for e in load.errors] == ["알 수 없는 키: expire_on"]


def test_scope_table_matches_what_the_collector_produces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    repo = home / "dev" / "repo"
    (repo / ".git").mkdir(parents=True)
    node = {"command": "node"}

    def table(name: str) -> dict[str, object]:
        return {"mcpServers": {name: node}}

    def toml(name: str) -> str:
        return f'[mcp_servers.{name}]\ncommand = "node"\n'

    enabled = {"enabledPlugins": {PLUGIN: True}}
    claude_profile(
        home,
        settings=enabled,
        state={**table("u"), "projects": {str(repo): table("l")}},
    )
    write_json(repo / ".mcp.json", table("p"))
    write_json(repo / ".claude" / "settings.json", enabled)
    paths = InventoryPaths.for_home(home)
    assert paths.managed_dir is not None
    write_json(paths.managed_dir / "managed-mcp.json", table("m"))
    write_json(paths.managed_dir / "managed-settings.json", enabled)
    trusted = f'[projects."{repo}"]\ntrust_level = "trusted"\n'
    write_text(home / ".codex" / "config.toml", toml("cu") + trusted)
    write_text(repo / ".codex" / "config.toml", toml("cp"))
    write_json(home / ".cursor" / "mcp.json", table("ru"))
    write_json(repo / ".cursor" / "mcp.json", table("rp"))
    assert paths.desktop_config is not None
    write_json(paths.desktop_config, table("d"))
    inv = collect("s", paths=paths, environ={})

    def written(item: McpEntry | PluginFact) -> dict[str, Any]:
        out = dict(without("plugin", "profile"), client=item.client, scope=item.scope)
        if item.profile != "-":
            out["profile"] = item.profile
        if isinstance(item, PluginFact):
            out["plugin"] = item.plugin_id
            project = item.project
        else:
            out["name"] = item.name
            project = item.project_paths[0] if item.project_paths else None
        if project is not None:
            out["project"] = project
        return out

    assert {(e.client, e.scope) for e in inv.entries} == {
        ("claude", "user"),
        ("claude", "local"),
        ("claude", "project"),
        ("claude", "managed"),
        ("codex", "user"),
        ("codex", "project"),
        ("cursor", "user"),
        ("cursor", "project"),
        ("claude-desktop", "user"),
    }
    assert {f.scope for f in inv.plugins} == {"user", "project", "managed"}
    items: list[McpEntry | PluginFact] = [*inv.entries, *inv.plugins]
    load = load_items_at(home, tmp_path, [written(item) for item in items])
    assert load.errors == ()
    for item, exc in zip(items, load.valid, strict=True):
        if isinstance(item, PluginFact):
            assert exc.matches_plugin(item)
        else:
            assert exc.matches_entry(item)


def test_huge_non_string_key_and_value_do_not_stop_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    huge = "0x" + "f" * 6000  # str() 하면 ValueError
    write_text(
        home / ".anvyc" / "anvyc.yaml",
        "doctor:\n  mcp_exceptions:\n"
        f"    - {{client: claude, name: s, ? {huge} : 1}}\n"
        f"    - {{client: claude, name: {huge}}}\n"
        f"    - {{client: claude, plugin: {huge}}}\n",
    )
    load = load_exceptions(home=home, cwd=tmp_path)
    assert load.valid == ()
    assert load.errors[0].problem == "문자열이 아닌 키"
    assert [e.target for e in load.errors] == ["s", "-", "-"]


@pytest.mark.parametrize(
    ("item", "target", "vanta"),
    [
        ({"plugin": "other@x"}, "other@x", True),
        ({"plugin": None}, "-", True),
        ({"name": "my-Vanta"}, "my-Vanta", True),
        ({"name": "vantage"}, "vantage", False),
        ({"name": "\x1bvanta"}, "\\x1bvanta", True),
        ({"name": "srv", "plugin": "p@x"}, "srv", True),
        ({"name": 3, "plugin": "p@x"}, "p@x", True),
        ({"name": ""}, "-", False),
        ({}, "-", False),
    ],
)
def test_error_target_and_vanta(
    item: dict[str, Any],
    target: str,
    vanta: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = load_items(tmp_path, monkeypatch, [item])
    (error,) = load.errors
    assert (error.target, error.vanta) == (target, vanta)


def test_non_mapping_item_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load = load_items(tmp_path, monkeypatch, ["vanta"])
    assert load.errors == (ExceptionError(1, "항목이 매핑이 아니다", "-", False),)


# ── 지문·만료·일치 ──────────────────────────────────────────────────────


def test_yaml_date_forms_share_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # Review Focus 2
    home = fake_home(tmp_path, monkeypatch)
    write_text(
        home / ".anvyc" / "anvyc.yaml",
        "doctor:\n  mcp_exceptions:\n"
        "    - {client: claude, plugin: vanta@x, reason: r,"
        " approved_on: 2026-12-15, expires_on: 2027-01-15}\n"
        "    - {client: claude, plugin: vanta@x, reason: r,"
        " approved_on: '2026-12-15', expires_on: '2027-01-15'}\n",
    )
    a, b = load_exceptions(home=home, cwd=tmp_path).valid
    assert a.fingerprint == b.fingerprint


def test_fingerprint_is_sha256_of_set_fields_without_index() -> None:
    exc = make_exc(index=7, reason="사유")
    expected = (
        '{"approved_on":"2026-12-15","client":"claude","expires_on":"2027-01-15",'
        '"name":"srv","reason":"사유"}'
    )
    assert exc.fingerprint == hashlib.sha256(expected.encode()).hexdigest()
    assert replace(exc, index=1).fingerprint == exc.fingerprint


def test_fingerprint_changes_when_expiry_extended() -> None:
    exc = make_exc()
    assert replace(exc, expires_on=date(2027, 2, 15)).fingerprint != exc.fingerprint


@pytest.mark.parametrize(
    "change",
    [
        {"client": "codex"},
        {"profile": "p"},
        {"scope": "user"},
        {"project": "/x"},
        {"name": "other"},
        {"name": None, "plugin": "srv"},
        {"reason": "다른 사유"},
        {"approved_on": date(2026, 12, 16)},
    ],
)
def test_fingerprint_covers_every_field(change: dict[str, Any]) -> None:
    exc = make_exc()
    assert replace(exc, **change).fingerprint != exc.fingerprint


def test_fingerprint_survives_lone_surrogate() -> None:
    assert len(make_exc(reason="\ud800").fingerprint) == 64


def test_expiry_boundary() -> None:
    exc = make_exc(expires_on=date(2027, 1, 15))
    assert not exc.is_expired(date(2027, 1, 14))
    assert not exc.is_expired(date(2027, 1, 15))
    assert exc.is_expired(date(2027, 1, 16))


def test_matching_keys() -> None:
    server = entry(
        "srv",
        profile="claude-work",
        scope="local",
        project_key="/repo/.git",
        project_paths=("/work/a", "/work/b"),
    )
    assert make_exc().matches_entry(server)
    assert make_exc(profile="claude-work", scope="local").matches_entry(server)
    assert not make_exc(client="codex").matches_entry(server)
    assert not make_exc(profile="claude-team").matches_entry(server)
    assert not make_exc(scope="user").matches_entry(server)
    assert not make_exc(name="other").matches_entry(server)
    for project in ("/repo/.git", "/work/a", "/work/b"):
        assert make_exc(project=project).matches_entry(server)
    assert not make_exc(project="/work").matches_entry(server)
    assert not make_exc(project="/work/a").matches_entry(entry("srv"))


def test_name_matches_the_shown_name() -> None:
    server = replace(entry("srv"), name="a\\x1bb")
    assert make_exc(name="a\\x1bb").matches_entry(server)
    assert not make_exc(name="a\x1bb").matches_entry(server)


def test_plugin_and_name_exceptions_do_not_cross() -> None:
    by_plugin = make_exc(name=None, plugin=PLUGIN)
    by_name = make_exc(name=PLUGIN)
    assert by_plugin.matches_plugin(plugin_fact())
    assert not by_plugin.matches_entry(entry(PLUGIN))
    assert by_name.matches_entry(entry(PLUGIN))
    assert not by_name.matches_plugin(plugin_fact())


def test_plugin_matching_keys() -> None:
    fact = plugin_fact(scope="project", project="/work/a")
    base = make_exc(name=None, plugin=PLUGIN)
    assert base.matches_plugin(fact)
    full = replace(base, profile="claude-work", scope="project", project="/work/a")
    assert full.matches_plugin(fact)
    assert not replace(base, client="codex").matches_plugin(fact)
    assert not replace(base, plugin="vanta@other").matches_plugin(fact)
    assert not replace(base, profile="claude-team").matches_plugin(fact)
    assert not replace(base, scope="user").matches_plugin(fact)
    assert not replace(base, project="/work/b").matches_plugin(fact)
    assert not replace(base, project="/work/a").matches_plugin(plugin_fact())


@pytest.mark.parametrize("kind", ["entry", "plugin"])
def test_applicable_needs_confirmed_and_unexpired(kind: str) -> None:
    if kind == "entry":
        target: Any = entry("srv")
        exc = make_exc()
    else:
        target = plugin_fact()
        exc = make_exc(name=None, plugin=PLUGIN)
    ok = frozenset({exc.fingerprint})
    load = as_load(exc)
    assert applicable_exception(target, load, confirmed=ok, today=TODAY) == exc
    assert applicable_exception(target, load, confirmed=frozenset(), today=TODAY) is None
    after = date(2027, 1, 16)
    assert applicable_exception(target, load, confirmed=ok, today=after) is None


def test_applicable_skips_to_first_usable_match() -> None:
    expired = make_exc(index=1, expires_on=date(2026, 12, 16))
    unconfirmed = make_exc(index=2, reason="미확인")
    unrelated = make_exc(index=3, name="other")
    first = make_exc(index=4)
    second = make_exc(index=5, profile="claude")
    confirmed = frozenset(e.fingerprint for e in (expired, unrelated, first, second))
    load = as_load(expired, unconfirmed, unrelated, first, second)
    found = applicable_exception(entry("srv"), load, confirmed=confirmed, today=TODAY)
    assert found == first


def test_vanta_exception_ownership() -> None:
    plain = entry("srv")
    hidden = entry("wrapper", vanta_related=True)
    inv = inventory(plain, hidden)
    assert is_vanta_exception(make_exc(name=None, plugin="other@x"), inventory())
    assert is_vanta_exception(make_exc(name="Vanta"), inventory())
    assert is_vanta_exception(make_exc(name="wrapper"), inv)
    assert not is_vanta_exception(make_exc(name="srv"), inv)
    assert not is_vanta_exception(make_exc(name="wrapper", client="codex"), inv)


def test_describe_shows_target_and_expiry_only() -> None:
    by_name = make_exc(reason="PLANTED")
    assert by_name.describe() == "claude name=srv (만료 2027-01-15)"
    full = make_exc(
        name=None,
        plugin="p\x1b@x",
        profile="claude-work",
        scope="user",
        project="/work/a",
        reason="PLANTED",
    )
    assert full.describe() == (
        "claude plugin=p\\x1b@x profile=claude-work scope=user project=/work/a"
        " (만료 2027-01-15)"
    )
