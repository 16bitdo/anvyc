"""터미널 앞의 사람에게 확인 코드를 입력받는다(설계 D19).

사람이 확인했다는 것이 분명하지 않으면 `CONFIRMED` 를 돌려주지 않는다. 확인을 건너뛰는 인자·
환경변수·전역 변수는 두지 않고, 파일도 쓰지 않는다.
"""

from __future__ import annotations

import os
import secrets
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TextIO

from anvyc.core.mcp_model import printable

# `CLAUDECODE` 는 IDE 통합 터미널에도 있어 넣지 않는다.
AGENT_ENV_MARKERS = (
    "CLAUDE_CODE_CHILD_SESSION",
    "CODEX_THREAD_ID",
    "CODEX_TOOL_CALL_ID",
    "CODEX_SANDBOX",
)
# 서로 헷갈리는 글자(0 O 1 I L 2 Z 5 S 8 B 6 G)는 뺀다.
CODE_ALPHABET = "ACDEFHJKMNPRTUVWXY3479"
CODE_LENGTH = 4

REFUSAL_MESSAGE = (
    "기록하지 않았습니다. 이 기록은 사람이 직접 확인해야 합니다: 사용자가 Claude·Codex 밖의 "
    "터미널에서 `anvyc mcp baseline --apply` 를 실행해야 합니다. 에이전트는 이 확인을 대신하거나 "
    "우회하지 말고 사용자에게 알리세요."
)


class ConfirmOutcome(StrEnum):
    CONFIRMED = "confirmed"
    NOT_TTY = "not_tty"
    AGENT_ENV = "agent_env"
    MISMATCH = "mismatch"
    ABORTED = "aborted"


@dataclass(frozen=True)
class ConfirmResult:
    outcome: ConfirmOutcome
    markers: tuple[str, ...] = ()


# 거부 이유만 적는다. 무엇을 바꾸면 통과하는지는 적지 않는다.
_REASONS = {
    ConfirmOutcome.CONFIRMED: "확인 코드가 일치했습니다.",
    ConfirmOutcome.NOT_TTY: "표준 입력과 표준 출력이 모두 터미널이어야 합니다.",
    ConfirmOutcome.AGENT_ENV: "에이전트 실행 표시 env 가 있습니다",
    ConfirmOutcome.MISMATCH: "확인 코드가 일치하지 않습니다.",
    ConfirmOutcome.ABORTED: "확인 코드 입력이 중단됐습니다.",
}


def agent_markers(environ: Mapping[str, str]) -> tuple[str, ...]:
    """있는 에이전트 표시 env 이름. 값이 비어 있어도 있는 것으로 본다."""
    return tuple(name for name in AGENT_ENV_MARKERS if name in environ)


def make_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def _is_tty(stream: TextIO | None) -> bool:
    # 창 없는 실행은 표준 스트림이 None 이고, 닫힌 스트림의 isatty() 는 ValueError 를 낸다.
    if stream is None:
        return False
    try:
        return stream.isatty()
    except ValueError:
        return False


def confirm_by_code(
    items: Sequence[str],
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
    read: Callable[[str], str] = input,
    code: str | None = None,
) -> ConfirmResult:
    """`items` 를 보여 주고 확인 코드를 한 번 입력받는다.

    `stdin`·`stdout`·`environ` 을 주지 않으면 부르는 시점의 프로세스 값을 쓴다.
    `read`·`code` 는 시험용이다. 실제 호출에서는 넘기지 않는다.
    """
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    environ = os.environ if environ is None else environ

    if not (_is_tty(stdin) and _is_tty(stdout)):
        return ConfirmResult(ConfirmOutcome.NOT_TTY)
    markers = agent_markers(environ)
    if markers:
        return ConfirmResult(ConfirmOutcome.AGENT_ENV, markers)

    expected = make_code() if code is None else code
    for item in items:
        # 항목의 이름은 남의 저장소가 정할 수 있다. 줄을 지우거나 가짜 줄을 만들지 못하게 한다.
        stdout.write(f"  {printable(item)}\n")
    stdout.write(f"확인 코드: {expected}\n")
    stdout.flush()
    try:
        answer = read("위 코드를 그대로 입력하세요: ")
    except (EOFError, KeyboardInterrupt, OSError):  # OSError: 터미널이 사라졌다
        return ConfirmResult(ConfirmOutcome.ABORTED)
    except UnicodeDecodeError:  # 예외 문구에는 입력 바이트가 있어 되풀이하지 않는다
        return ConfirmResult(ConfirmOutcome.MISMATCH)
    if answer.strip().upper() == expected:
        return ConfirmResult(ConfirmOutcome.CONFIRMED)
    return ConfirmResult(ConfirmOutcome.MISMATCH)


def refusal_text(result: ConfirmResult) -> str:
    """이유 한 줄과 `REFUSAL_MESSAGE`. 표시 env 는 이름만 적는다."""
    reason = _REASONS[result.outcome]
    if result.markers:
        reason = f"{reason}: {', '.join(result.markers)}"
    return f"{reason}\n{REFUSAL_MESSAGE}"
