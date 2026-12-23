"""사람 확인(D19) 시험. 진짜 터미널 대신 가짜 스트림과 가짜 입력을 쓴다."""

from __future__ import annotations

import io
import secrets

import pytest

from anvyc.core import human_confirm
from anvyc.core.human_confirm import (
    AGENT_ENV_MARKERS,
    CODE_ALPHABET,
    CODE_LENGTH,
    REFUSAL_MESSAGE,
    ConfirmOutcome,
    ConfirmResult,
    agent_markers,
    confirm_by_code,
    make_code,
    refusal_text,
)


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def confirm(
    environ: dict[str, str] | None = None,
    answer: str | BaseException = "ABCD",
    stdin: io.StringIO | None = None,
    stdout: io.StringIO | None = None,
    code: str | None = "ABCD",
) -> ConfirmResult:
    def read(_: str) -> str:
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return confirm_by_code(
        ["claude:p:user:-:x"],
        stdin=stdin or Tty(),
        stdout=stdout or Tty(),
        environ=environ or {},
        read=read,
        code=code,
    )


def never_read(_: str) -> str:
    raise AssertionError("읽으면 안 된다")


def test_constants() -> None:
    assert AGENT_ENV_MARKERS == (
        "CLAUDE_CODE_CHILD_SESSION",
        "CODEX_THREAD_ID",
        "CODEX_TOOL_CALL_ID",
        "CODEX_SANDBOX",
    )
    assert CODE_ALPHABET == "ACDEFHJKMNPRTUVWXY3479"
    assert CODE_LENGTH == 4
    assert REFUSAL_MESSAGE == (
        "기록하지 않았습니다. 이 기록은 사람이 직접 확인해야 합니다: 사용자가 Claude·Codex 밖의 "
        "터미널에서 `anvyc mcp baseline --apply` 를 실행해야 합니다. 에이전트는 이 확인을 대신하거나 "
        "우회하지 말고 사용자에게 알리세요."
    )
    assert [o.name for o in ConfirmOutcome] == [
        "CONFIRMED",
        "NOT_TTY",
        "AGENT_ENV",
        "MISMATCH",
        "ABORTED",
    ]


def test_not_tty_is_refused() -> None:
    assert confirm(stdin=io.StringIO()).outcome is ConfirmOutcome.NOT_TTY
    assert confirm(stdout=io.StringIO()).outcome is ConfirmOutcome.NOT_TTY


@pytest.mark.parametrize("side", ["stdin", "stdout"])
def test_closed_stream_is_not_tty(side: str) -> None:
    closed = io.StringIO()  # Tty 는 isatty 를 덮어써서 닫혀도 예외를 내지 않는다
    closed.close()
    result = confirm(stdin=closed) if side == "stdin" else confirm(stdout=closed)
    assert result.outcome is ConfirmOutcome.NOT_TTY


@pytest.mark.parametrize("side", ["stdin", "stdout"])
def test_missing_stream_is_not_tty(side: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", Tty())
    monkeypatch.setattr("sys.stdout", Tty())
    monkeypatch.setattr(f"sys.{side}", None)
    result = confirm_by_code([], environ={}, read=never_read)
    assert result.outcome is ConfirmOutcome.NOT_TTY


def test_default_streams_and_environ_are_taken_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = Tty()
    monkeypatch.setattr("sys.stdin", Tty())
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("os.environ", {})
    result = confirm_by_code(["item-one"], read=lambda _: "ABCD", code="ABCD")
    assert result.outcome is ConfirmOutcome.CONFIRMED
    assert "item-one" in out.getvalue()

    monkeypatch.setattr("os.environ", {"CODEX_SANDBOX": "1"})
    result = confirm_by_code(["item-one"], read=never_read)
    assert result.outcome is ConfirmOutcome.AGENT_ENV


def test_empty_environ_argument_is_not_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("os.environ", {"CODEX_SANDBOX": "1"})
    assert confirm(environ={}).outcome is ConfirmOutcome.CONFIRMED


@pytest.mark.parametrize("name", AGENT_ENV_MARKERS)
def test_each_agent_marker_is_refused(name: str) -> None:
    r = confirm(environ={name: "seatbelt-value"})
    assert (r.outcome, r.markers) == (ConfirmOutcome.AGENT_ENV, (name,))
    text = refusal_text(r)
    assert name in text and "seatbelt-value" not in text


def test_empty_marker_value_still_counts() -> None:
    assert agent_markers({"CODEX_SANDBOX": ""}) == ("CODEX_SANDBOX",)
    assert agent_markers({"CLAUDECODE": "1"}) == ()


def test_every_present_marker_is_listed_in_order() -> None:
    environ = dict.fromkeys(reversed(AGENT_ENV_MARKERS), "v")
    assert agent_markers(environ) == AGENT_ENV_MARKERS
    text = refusal_text(confirm(environ=environ))
    first = text.splitlines()[0]
    assert all(name in first for name in AGENT_ENV_MARKERS)


def test_not_tty_wins_over_agent_marker() -> None:
    r = confirm(environ={"CODEX_SANDBOX": "1"}, stdin=io.StringIO())
    assert (r.outcome, r.markers) == (ConfirmOutcome.NOT_TTY, ())


@pytest.mark.parametrize(
    ("environ", "tty"), [({"CODEX_SANDBOX": "1"}, True), ({}, False)]
)
def test_refusal_neither_shows_nor_reads(environ: dict[str, str], tty: bool) -> None:
    out = Tty()
    result = confirm_by_code(
        ["item-one"],
        stdin=Tty() if tty else io.StringIO(),
        stdout=out,
        environ=environ,
        read=never_read,
        code="ABCD",
    )
    assert result.outcome is not ConfirmOutcome.CONFIRMED
    assert out.getvalue() == ""


def test_claudecode_alone_is_allowed() -> None:  # IDE 통합 터미널
    assert confirm(environ={"CLAUDECODE": "1"}, answer=" abcd ").outcome is ConfirmOutcome.CONFIRMED


def test_wrong_code_eof_and_interrupt() -> None:
    assert confirm(answer="ABCE").outcome is ConfirmOutcome.MISMATCH
    assert confirm(answer=EOFError()).outcome is ConfirmOutcome.ABORTED
    assert confirm(answer=KeyboardInterrupt()).outcome is ConfirmOutcome.ABORTED


@pytest.mark.parametrize(
    ("typed", "outcome"),
    [("ABCD\n", ConfirmOutcome.CONFIRMED), ("ABCE\n", ConfirmOutcome.MISMATCH)],
)
def test_default_read_takes_the_typed_line(
    typed: str, outcome: ConfirmOutcome, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", Tty(typed))
    monkeypatch.setattr("sys.stdout", Tty())
    assert confirm_by_code(["item-one"], environ={}, code="ABCD").outcome is outcome


def test_undecodable_input_is_mismatch_and_not_echoed() -> None:
    out = Tty()
    error = UnicodeDecodeError("utf-8", b"\xfe", 0, 1, "invalid start byte")
    result = confirm(answer=error, stdout=out)
    assert result.outcome is ConfirmOutcome.MISMATCH
    shown = out.getvalue() + refusal_text(result)
    assert "0xfe" not in shown and "\\xfe" not in shown and "invalid start byte" not in shown


def test_lost_terminal_is_aborted() -> None:
    assert confirm(answer=OSError("gone")).outcome is ConfirmOutcome.ABORTED


def test_other_read_errors_are_not_swallowed() -> None:
    with pytest.raises(RuntimeError):
        confirm(answer=RuntimeError("boom"))


@pytest.mark.parametrize("answer", ["", "ABC", "ABCDE", "AB CD", "AB-CD", "ABCD."])
def test_near_answers_are_mismatch(answer: str) -> None:
    assert confirm(answer=answer).outcome is ConfirmOutcome.MISMATCH


def test_code_is_asked_only_once_and_answer_is_not_echoed() -> None:
    answers = ["WRONG-INPUT", "ABCD"]
    out = Tty()
    result = confirm_by_code(
        ["item-one"],
        stdin=Tty(),
        stdout=out,
        environ={},
        read=lambda _: answers.pop(0),
        code="ABCD",
    )
    assert result.outcome is ConfirmOutcome.MISMATCH
    assert answers == ["ABCD"]
    assert "WRONG-INPUT" not in out.getvalue() + refusal_text(result)


def test_code_shape() -> None:
    code = make_code()
    assert len(code) == 4 and set(code) <= set(CODE_ALPHABET)
    assert not set("0O1IL2Z5S8B6G") & set(CODE_ALPHABET)


def test_make_code_draws_each_letter_with_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    pools: list[str] = []
    letters = iter("WXY3")

    def choice(pool: str) -> str:
        pools.append(pool)
        return next(letters)

    monkeypatch.setattr(secrets, "choice", choice)
    assert make_code() == "WXY3"
    assert pools == [CODE_ALPHABET] * 4


def test_generated_code_is_used_when_none_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(human_confirm, "make_code", lambda: "HJKM")
    out = Tty()
    assert confirm(answer="hjkm", stdout=out, code=None).outcome is ConfirmOutcome.CONFIRMED
    assert "HJKM" in out.getvalue()


def test_items_and_code_shown_before_reading() -> None:
    class Recorder(Tty):
        flushed = ""

        def flush(self) -> None:
            self.flushed = self.getvalue()

    out = Recorder()
    seen: list[str] = []

    def read(prompt: str) -> str:
        seen.append(out.flushed)
        return "ABCD"

    confirm_by_code(
        ["claude:p:user:-:x", "claude:p:user:-:y"],
        stdin=Tty(),
        stdout=out,
        environ={},
        read=read,
        code="ABCD",
    )
    assert "ABCD" in seen[0]
    lines = seen[0].splitlines()
    assert [line.strip() for line in lines if "claude:p" in line] == [
        "claude:p:user:-:x",
        "claude:p:user:-:y",
    ]


def test_empty_items_still_asks() -> None:
    result = confirm_by_code(
        [], stdin=Tty(), stdout=Tty(), environ={}, read=lambda _: "nope", code="ABCD"
    )
    assert result.outcome is ConfirmOutcome.MISMATCH


def test_control_characters_in_items_are_escaped() -> None:
    out = Tty()
    confirm_by_code(
        ["evil\x1b[2K\nfake-line"],
        stdin=Tty(),
        stdout=out,
        environ={},
        read=lambda _: "ABCD",
        code="ABCD",
    )
    shown = out.getvalue()
    assert "\x1b" not in shown
    assert "evil\\x1b[2K\\nfake-line" in shown


@pytest.mark.parametrize("outcome", list(ConfirmOutcome))
def test_refusal_is_reason_line_then_message(outcome: ConfirmOutcome) -> None:
    reason, message = refusal_text(ConfirmResult(outcome)).split("\n")
    assert reason and message == REFUSAL_MESSAGE


def test_refusal_reasons_differ_by_outcome() -> None:
    reasons = {refusal_text(ConfirmResult(o)).split("\n")[0] for o in ConfirmOutcome}
    assert len(reasons) == len(ConfirmOutcome)


def test_refusal_has_no_bypass_hint() -> None:
    for outcome in ConfirmOutcome:
        text = refusal_text(ConfirmResult(outcome))
        for word in ("unset", "expect", "script ", "env -u", "CLAUDECODE", "--yes", "--force"):
            assert word not in text
