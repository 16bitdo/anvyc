"""프로젝트 경로 판정 — 보호 폴더와 홈 밖."""
from __future__ import annotations

from pathlib import Path

import pytest

from anvyc.core.mcp_projects import is_protected_path, is_skipped_project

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


def test_prefix_lookalikes_are_not_protected() -> None:
    assert not is_skipped_project("/Users/u/Documents-old/r", HOME)
    assert not is_skipped_project("/Users/u/Desktop2/r", HOME)
    assert is_skipped_project("/Users/u2/r", HOME)  # 홈 밖
