"""Tests for conftest's guard. They only ask it about the real paths; none
touches one."""
from __future__ import annotations

import os
from pathlib import Path

import conftest
import pytest

HOME = Path(conftest.pwd.getpwuid(os.getuid()).pw_dir)


@pytest.mark.parametrize("name", [".claude.json", ".claude/.credentials.json",
                                  ".claude/claude-agents-account-x.json",
                                  ".local/state/claude-agents/accounts.json",
                                  ".config/claude-agents/config.env"])
def test_the_real_files_are_refused(name: str) -> None:
    assert conftest.is_real(HOME / name)


@pytest.mark.parametrize("name", [".claude", ".local", ""])
def test_so_is_moving_or_deleting_a_folder_that_holds_one(name: str) -> None:
    assert conftest.is_real(HOME / name, whole=True)
    assert not conftest.is_real(HOME / name)  # reading the folder is fine


def test_a_path_relative_to_an_open_folder_is_resolved() -> None:
    fd = os.open(HOME, os.O_RDONLY)
    try:
        assert conftest.is_real(".claude.json", fd)
        assert not conftest.is_real("other", fd)
    finally:
        os.close(fd)


def test_a_tests_own_files_are_not(tmp_path: Path) -> None:
    assert not conftest.is_real(tmp_path / ".claude.json")
    assert not conftest.is_real(tmp_path, whole=True)
