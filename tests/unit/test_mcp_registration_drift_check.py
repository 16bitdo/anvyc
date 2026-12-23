"""mcp-registration-drift 점검과 두 MCP 점검이 함께 쓰는 스캔."""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from anvyc.checks.base import CheckContext, CheckResult, Severity
from anvyc.checks.mcp_registration_drift import McpRegistrationDriftCheck
from anvyc.core import mcp_scan
from anvyc.core.doctor import _REGISTRY, run_doctor
from anvyc.core.mcp_baseline import (
    BaselineLoad,
    BaselineStatus,
    baseline_path,
    load_baseline,
    save_baseline,
)
from anvyc.core.mcp_exceptions import ExceptionsLoad, load_exceptions
from anvyc.core.mcp_inventory import InventoryPaths
from anvyc.core.mcp_scan import SUGGEST_RECORD, McpScan

from ._mcp_env import (
    OP_REF,
    PLANTED,
    add_user_server,
    baseline_of,
    block_exec,
    claude_profile,
    count_calls,
    entry,
    fake_home,
    full_fixture,
    inventory,
    record_baseline,
    run_drift,
    tree_digest,
    use_test_paths,
    write_json,
    write_text,
)

OP = {"command": "op", "args": ["run"]}
PLAIN = {"command": "node"}
ID = "claude:claude:user:-:"


def _home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **servers: dict[str, Any]
) -> Path:
    """기본 프로필 하나와 user 서버만 있는 가짜 홈. 이름의 `_` 는 `-` 로 바꾼다."""
    home = fake_home(tmp_path, monkeypatch)
    _servers(home, **servers)
    return home


def _servers(home: Path, **servers: dict[str, Any]) -> None:
    named = {name.replace("_", "-"): raw for name, raw in servers.items()}
    claude_profile(home, settings={}, state={"mcpServers": named})


def _deny(home: Path, *names: str) -> None:
    claude_profile(home, settings={"deniedMcpServers": [{"serverName": n} for n in names]})


def _messages(results: list[CheckResult]) -> list[tuple[Severity, str]]:
    return [(r.severity, r.message) for r in results]


def _exception(name: str = "op-srv", expires_on: str = "2027-01-15", **kw: str) -> dict[str, str]:
    item = {
        "client": "claude",
        "name": name,
        "reason": "r",
        "approved_on": "2026-12-01",
        "expires_on": expires_on,
    }
    item.update(kw)
    return item


def _write_exceptions(home: Path, *items: object) -> frozenset[str]:
    """홈 설정에 예외를 적고, 형식이 맞는 것들의 지문을 돌려준다."""
    write_json(home / ".anvyc" / "anvyc.yaml", {"doctor": {"mcp_exceptions": list(items)}})
    return frozenset(e.fingerprint for e in load_exceptions(home=home, cwd=home).valid)


def test_registered() -> None:
    assert isinstance(_REGISTRY["mcp-registration-drift"], McpRegistrationDriftCheck)


def test_empty_home_has_no_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run_drift(fake_home(tmp_path, monkeypatch), monkeypatch) == []


def test_no_baseline_single_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    (r,) = run_drift(home, monkeypatch)
    assert r.severity is Severity.INFO and r.message.startswith("기준값 없음: 현재 ")


def test_no_baseline_counts_total_and_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(
        tmp_path,
        monkeypatch,
        one=PLAIN,
        two=PLAIN,
        web={"type": "http", "url": "https://h.example/mcp"},
    )
    (r,) = run_drift(home, monkeypatch)
    assert r.message == (
        "기준값 없음: 현재 3건(로컬 2건) 미확인, `anvyc mcp baseline` 으로 확인 후 `--apply`"
    )
    assert r.check_name == "mcp-registration-drift"
    assert r.location == baseline_path() and r.suggestion is None


def test_no_baseline_attention_warns_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    add_user_server(home, "op-srv", OP)
    warns = [r for r in run_drift(home, monkeypatch) if r.severity is Severity.WARNING]
    assert [r.message for r in warns] == ["최초 발견(미확인): claude:claude:user:-:op-srv"]


def test_attention_warnings_come_before_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, vanta={"command": "srv"}, op_srv=OP, plain=PLAIN)
    results = run_drift(home, monkeypatch)
    assert _messages(results) == [
        (Severity.WARNING, f"최초 발견(미확인): {ID}op-srv"),
        (Severity.WARNING, f"최초 발견(미확인): {ID}vanta — vanta-local-mcp 도 확인"),
        (
            Severity.INFO,
            "기준값 없음: 현재 1건(로컬 1건) 미확인, `anvyc mcp baseline` 으로 확인 후 `--apply`",
        ),
    ]
    assert results[0].suggestion == SUGGEST_RECORD
    assert results[0].location == home / ".claude.json"


def test_only_attention_entries_have_no_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP)
    assert [r.severity for r in run_drift(home, monkeypatch)] == [Severity.WARNING]


def test_vanished_and_corrupt_add_one_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN)
    record_baseline(home, monkeypatch)
    record_baseline(home, monkeypatch)
    batch = "기준값 없음: 현재 1건(로컬 1건) 미확인, `anvyc mcp baseline` 으로 확인 후 `--apply`"

    baseline_path().unlink()
    vanished = run_drift(home, monkeypatch)
    assert _messages(vanished) == [
        (Severity.WARNING, "기준값 사라짐 — 사용자가 확인 후 다시 기록"),
        (Severity.INFO, batch),
    ]
    assert vanished[0].location == baseline_path()
    assert vanished[0].suggestion == SUGGEST_RECORD

    write_text(baseline_path(), "{")
    corrupt = run_drift(home, monkeypatch)
    assert _messages(corrupt) == [
        (Severity.WARNING, "기준값 손상"),
        (Severity.INFO, batch),
    ]
    assert corrupt[0].location == baseline_path()


def test_unchanged_after_record_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    record_baseline(home, monkeypatch)
    assert run_drift(home, monkeypatch) == []


def test_changes_after_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, gone=PLAIN)
    record_baseline(home, monkeypatch)
    _servers(home, op_new=OP, plain_new=PLAIN)
    results = run_drift(home, monkeypatch)
    assert _messages(results) == [
        (Severity.INFO, f"사라짐: {ID}gone"),
        (Severity.WARNING, f"새 등록: {ID}op-new"),
        (Severity.INFO, f"새 등록: {ID}plain-new"),
    ]
    assert [r.suggestion for r in results] == [None, SUGGEST_RECORD, None]


def test_location_is_the_entry_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch, kept=PLAIN)
    use_test_paths(monkeypatch, home)
    scan = mcp_scan.build_scan(cwd=home)
    (kept,) = scan.inventory.entries
    old = {**kept.to_dict(), "source": "/before/kept", "args_hash": "x", "launch_fps": ["x"]}
    before = type(kept).from_dict(kept.entry_id, old)
    save_baseline(baseline_of(before, entry("gone", source="/before/gone")))
    results = run_drift(home, monkeypatch)
    # entry_id 순이라 project 범위의 gone 이 user 범위보다 앞이다
    assert [r.location for r in results] == [Path("/before/gone"), home / ".claude.json"]


def test_unblocked_vanta_points_to_the_other_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    record_baseline(home, monkeypatch)
    _deny(home, "planted-stdio", "planted-http")
    (r,) = run_drift(home, monkeypatch)
    assert (r.severity, r.message) == (
        Severity.WARNING,
        f"켜짐 방향 변화: {ID}vanta — vanta-local-mcp 도 확인",
    )
    assert r.suggestion == SUGGEST_RECORD


def test_one_block_layer_removed_is_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    record_baseline(home, monkeypatch)
    _deny(home, "vanta", "planted-stdio", "planted-http")
    (r,) = run_drift(home, monkeypatch)
    assert (r.severity, r.message) == (Severity.INFO, f"차단 겹 줄어듦: {ID}vanta")
    assert r.suggestion is None


def test_disabled_only_change_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN, op_srv=OP)
    record_baseline(home, monkeypatch)
    _deny(home, "plain", "op-srv")
    assert run_drift(home, monkeypatch) == []


def test_disabled_label_is_left_out_of_combined_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN)
    record_baseline(home, monkeypatch)
    add_user_server(home, "plain", {"command": "node", "args": ["a"], "env": {"ADDED": "1"}})
    _deny(home, "plain")
    assert _messages(run_drift(home, monkeypatch)) == [
        (Severity.INFO, f"실행 정보 변경 · env·헤더 키 변경: {ID}plain")
    ]


def test_confirmed_exception_downgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP, vanta={"command": "srv"})
    confirmed = _write_exceptions(home, _exception("op-srv"), _exception("vanta"))
    record_baseline(home, monkeypatch, confirmed=confirmed)
    add_user_server(home, "op-srv", {"command": "op", "args": ["run", "x"]})
    add_user_server(home, "vanta", {"command": "srv", "args": ["x"]})
    results = run_drift(home, monkeypatch)
    # vanta 예외의 안내는 다른 점검 몫이라, 두 건 모두 낮춰진 변화다
    assert _messages(results) == [
        (Severity.INFO, f"실행 정보 변경: {ID}op-srv — 승인 예외(만료 2027-01-15)"),
        (Severity.INFO, f"실행 정보 변경: {ID}vanta — 승인 예외(만료 2027-01-15)"),
    ]
    assert [r.suggestion for r in results] == [None, None]


@pytest.mark.parametrize(
    ("expires_on", "confirm"), [("2026-12-19", True), ("2027-01-15", False)]
)
def test_expired_or_unconfirmed_exception_keeps_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expires_on: str, confirm: bool
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP)
    confirmed = _write_exceptions(home, _exception(expires_on=expires_on))
    record_baseline(home, monkeypatch, confirmed=confirmed if confirm else frozenset())
    add_user_server(home, "op-srv", {"command": "op", "args": ["run", "x"]})
    first = run_drift(home, monkeypatch)[0]
    assert (first.severity, first.message) == (
        Severity.WARNING,
        f"실행 정보 변경: {ID}op-srv",
    )


def test_exception_does_not_mark_info_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN)
    confirmed = _write_exceptions(home, _exception("plain"))
    record_baseline(home, monkeypatch, confirmed=confirmed)
    add_user_server(home, "plain", {"command": "node", "args": ["x"]})
    assert _messages(run_drift(home, monkeypatch)) == [
        (Severity.INFO, f"실행 정보 변경: {ID}plain")
    ]


def test_non_vanta_exception_notices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = "/opt/bin/vanta-start"
    home = _home(tmp_path, monkeypatch, wrapped={"command": script})
    items = [
        # 형식 오류를 앞에 둬야 적힌 순서가 지켜지는지 보인다
        _exception("bad", scope="nowhere"),
        _exception("old", expires_on="2026-12-19"),
        _exception("fresh"),
        _exception("done"),
        # 아래는 Vanta 점검이 맡는다
        _exception("vanta", expires_on="2026-12-19"),
        _exception("wrapped"),
        _exception("vanta", scope="nowhere"),
    ]
    prints = _write_exceptions(home, *items)
    assert len(prints) == 5
    done = next(
        e.fingerprint for e in load_exceptions(home=home, cwd=home).valid if e.name == "done"
    )
    record_baseline(home, monkeypatch, confirmed=frozenset({done}))
    results = run_drift(home, monkeypatch)
    assert _messages(results) == [
        (
            Severity.INFO,
            "예외 형식 오류(#1): scope: user·local·project·managed 중 하나여야 한다",
        ),
        (Severity.INFO, "예외 만료, 설정에서 정리: claude name=old (만료 2026-12-19)"),
        (
            Severity.INFO,
            "예외 미확인: `anvyc mcp baseline` 미리보기 뒤 사용자가 터미널에서 `--apply` — "
            "claude name=fresh (만료 2027-01-15)",
        ),
    ]
    assert all(r.suggestion is None and r.location is None for r in results)


def test_notices_stay_when_baseline_is_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    _write_exceptions(home, _exception("fresh"))
    write_text(baseline_path(), "{")
    write_text(home / ".cursor" / "mcp.json", "{")
    messages = [r.message for r in run_drift(home, monkeypatch)]
    assert len(messages) == 3
    assert messages[0] == "기준값 손상"
    assert messages[1] == "미확인: 읽지 못함(원본)"
    assert messages[2].startswith("예외 미확인: ")


def test_read_failure_is_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    broken = write_text(home / ".cursor" / "mcp.json", "{")
    (r,) = run_drift(home, monkeypatch)
    assert (r.severity, r.message) == (Severity.INFO, "미확인: 읽지 못함(원본)")
    assert r.location == broken and r.suggestion is None


def test_each_read_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    cursor = write_text(home / ".cursor" / "mcp.json", "{")
    desktop = write_text(home / "_desktop.json", "{")
    assert [r.location for r in run_drift(home, monkeypatch)] == [cursor, desktop]


def test_state_file_failure_is_info_without_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, plain=PLAIN)
    broken = write_text(home / ".claude" / "settings.json", "{")
    # 판정을 보류한 항목은 "기준값 없음" 수에 들지 않는다
    (r,) = run_drift(home, monkeypatch)
    assert (r.severity, r.message) == (Severity.INFO, "미확인: 읽지 못함(상태 파일)")
    assert r.location == broken


def test_unprintable_baseline_text_is_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    save_baseline(baseline_of(entry("a\x1b[2K\ud800", source="/s/\x1b[2K\ud800")))
    (r,) = run_drift(home, monkeypatch)
    assert r.message.startswith("사라짐: ")
    text = json.dumps(r.to_dict(), ensure_ascii=False)
    text.encode("utf-8")
    assert "\x1b" not in r.message and "\x1b" not in str(r.location)


def test_scan_built_once_per_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    use_test_paths(monkeypatch, home)
    calls = count_calls(monkeypatch, mcp_scan, "collect")
    ctx = CheckContext()
    check = McpRegistrationDriftCheck()
    check.run(ctx)
    check.run(ctx)
    assert calls == [1]
    check.run(CheckContext())
    assert calls == [2]


def test_memo_is_not_part_of_context_identity() -> None:
    ctx = CheckContext()
    ctx.memo["k"] = "v"
    assert ctx == CheckContext()
    assert "memo" not in repr(ctx)


def test_scan_salt_and_confirmed_follow_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_home(tmp_path, monkeypatch)
    use_test_paths(monkeypatch, home)
    first, second = mcp_scan.build_scan(), mcp_scan.build_scan()
    assert re.fullmatch(r"[0-9a-f]{64}", first.salt) and first.salt != second.salt
    assert first.load.status is BaselineStatus.ABSENT and first.confirmed == frozenset()

    save_baseline(baseline_of(confirmed=frozenset({"abc"})))
    scan = mcp_scan.build_scan()
    assert scan.salt == "salt-0" and scan.confirmed == frozenset({"abc"})


def test_confirmed_is_empty_unless_status_is_ok() -> None:
    baseline = baseline_of(confirmed=frozenset({"abc"}))
    scan = McpScan(
        load=BaselineLoad(BaselineStatus.CORRUPT, baseline, Path("/b")),
        salt="s",
        inventory=inventory(),
        exceptions=ExceptionsLoad((), (), (), ()),
        today=date(2026, 12, 20),
    )
    assert scan.confirmed == frozenset()


def test_build_scan_honors_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = fake_home(tmp_path, monkeypatch)
    other = tmp_path / "other"
    _write_exceptions(other, _exception())
    write_text(other / ".cursor" / "mcp.json", "{")
    work = tmp_path / "work"
    write_json(work / "anvyc.yaml", {"doctor": {"mcp_exceptions": [_exception()]}})
    use_test_paths(monkeypatch, home)
    naps: list[float] = []

    scan = mcp_scan.build_scan(
        paths=InventoryPaths.for_home(other),
        cwd=work,
        today=date(2030, 1, 2),
        sleep=naps.append,
    )

    assert scan.today == date(2030, 1, 2)
    assert [f.path for f in scan.inventory.failures] == [str(other / ".cursor" / "mcp.json")]
    assert len(scan.exceptions.valid) == 1
    assert scan.exceptions.ignored_files == (str(work / "anvyc.yaml"),)
    assert naps == [0.05]
    assert mcp_scan.build_scan().today == date(2026, 12, 20)
    assert load_baseline().status is BaselineStatus.ABSENT


def test_today_is_the_local_date() -> None:
    before = date.today()
    assert before <= mcp_scan._today() <= date.today()


def test_run_doctor_matches_direct_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch, op_srv=OP, plain=PLAIN)
    direct = run_drift(home, monkeypatch)
    report = run_doctor(ctx=CheckContext(), only=["mcp-registration-drift"])
    assert direct and report.results == direct


def test_doctor_path_is_read_only_and_secret_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    before = tree_digest(home)
    block_exec(monkeypatch)
    results = run_drift(home, monkeypatch)
    assert tree_digest(home) == before
    text = json.dumps([r.to_dict() for r in results])
    assert PLANTED not in text and OP_REF not in text


def test_change_results_are_secret_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = full_fixture(tmp_path, monkeypatch)
    record_baseline(home, monkeypatch)
    _deny(home)
    block_exec(monkeypatch)
    before = tree_digest(home)
    results = run_drift(home, monkeypatch)
    assert tree_digest(home) == before
    assert any(r.severity is Severity.WARNING for r in results)
    text = json.dumps([r.to_dict() for r in results])
    assert PLANTED not in text and OP_REF not in text
