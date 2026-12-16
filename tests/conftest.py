"""Keep every test away from the login, state and settings of the machine it
runs on, which may be running real agents: a test that forgot to redirect them
once wrote a made-up login over the real one and signed out a whole host.

Two layers, for both test files:
- HOME and every variable the paths come from point into a temporary folder,
  from before any test is collected, and afresh for each test;
- whatever a test does to those variables, an audit hook refuses to open,
  move or delete the real files or a folder that holds them, and one attempt
  stops the whole run. (A child process isn't covered by the hook; it gets the
  redirected variables.)
"""

from __future__ import annotations

import os
import pwd
import sys
import tempfile
from pathlib import Path

import pytest

_REAL_HOMES = {Path(pwd.getpwuid(os.getuid()).pw_dir), Path(os.environ.get("HOME", "/"))}
_REAL_CLAUDE = {h / ".claude" for h in _REAL_HOMES}
_REAL_STATE = {h / ".local/state/claude-agents" for h in _REAL_HOMES}
if os.environ.get("CLAUDE_CONFIG_DIR"):
    _REAL_CLAUDE.add(Path(os.environ["CLAUDE_CONFIG_DIR"]))
if os.environ.get("CLAUDE_AGENTS_STATE"):
    _REAL_STATE.add(Path(os.environ["CLAUDE_AGENTS_STATE"]))
_FILES = {os.path.realpath(p) for p in
          [h / ".claude.json" for h in _REAL_HOMES]
          + [c / ".credentials.json" for c in _REAL_CLAUDE]
          + [c / ".claude.json" for c in _REAL_CLAUDE]}
_DIRS = tuple(os.path.realpath(d) + os.sep for d in
              [*_REAL_STATE, *(h / ".config/claude-agents" for h in _REAL_HOMES)])
_ACCOUNTS = tuple(os.path.join(os.path.realpath(c), "claude-agents-account-")
                  for c in _REAL_CLAUDE)
if os.environ.get("CLAUDE_AGENTS_CONFIG"):
    _FILES.add(os.path.realpath(os.environ["CLAUDE_AGENTS_CONFIG"]))
_touched: list[str] = []


class RealLoginTouched(BaseException):
    """Not an Exception, so no `except Exception` or `except OSError` hides it."""


# Events that take a whole folder along, so a folder above a real file counts.
_WHOLE = ("os.rename", "os.rmdir", "shutil.rmtree", "shutil.move")
# Each event's paths, as (path's place, its dir_fd's place or None) in the args.
_EVENTS = {"open": [(0, None)], "os.truncate": [(0, None)], "os.chmod": [(0, 2)],
           "os.chown": [(0, 3)], "os.utime": [(0, 3)],
           "os.mkdir": [(0, 2)], "os.remove": [(0, 1)], "os.rmdir": [(0, 1)],
           "os.rename": [(0, 2), (1, 3)], "os.link": [(0, 2), (1, 3)], "os.symlink": [(1, 2)],
           "shutil.rmtree": [(0, 1)], "shutil.move": [(0, None), (1, None)]}


def is_real(path, dir_fd=None, whole: bool = False) -> bool:
    """Whether ``path`` is one of this machine's real files, or, with
    ``whole``, a folder that holds one."""
    try:
        name = (os.readlink(f"/proc/self/fd/{path}") if isinstance(path, int)
                else os.fsdecode(path))
        if isinstance(dir_fd, int) and dir_fd >= 0:
            name = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), name)
        # The folder is resolved, not the last part: a rename replaces a link.
        p = Path(os.path.abspath(name))
        full = os.path.join(os.path.realpath(p.parent), p.name)
    except (TypeError, ValueError, OSError):  # not a path (a pipe, a closed descriptor)
        return False
    if (full in _FILES or os.path.realpath(full) in _FILES
            or (full + os.sep).startswith(_DIRS) or full.startswith(_ACCOUNTS)):
        return True
    return whole and any(real.startswith(full.rstrip(os.sep) + os.sep)
                         for real in (*_FILES, *_DIRS, *_ACCOUNTS))


def _hook(event: str, args: tuple) -> None:
    if event in _EVENTS:
        for at, fd_at in _EVENTS[event]:
            fd = args[fd_at] if fd_at is not None and fd_at < len(args) else None
            if at < len(args) and is_real(args[at], fd, event in _WHOLE):
                _touched.append(event)
                raise RealLoginTouched(f"a test tried to {event} a real login, state or "
                                       "settings file of this machine")


sys.addaudithook(_hook)

_ROOT = Path(tempfile.mkdtemp(prefix="claude-agents-tests-"))


def _redirect(root: Path, setenv) -> None:
    for name, value in {"HOME": root, "CLAUDE_CONFIG_DIR": root / "claude",
                        "CLAUDE_AGENTS_STATE": root / "state",
                        "XDG_CONFIG_HOME": root / "config",
                        "XDG_STATE_HOME": root / "xdg-state",
                        # With no ~/.gitconfig, `git commit` needs a name.
                        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
                        "GIT_COMMITTER_NAME": "Test",
                        "GIT_COMMITTER_EMAIL": "test@example.com"}.items():
        setenv(name, str(value))


_redirect(_ROOT, os.environ.__setitem__)
os.environ.pop("CLAUDE_AGENTS_CONFIG", None)


@pytest.fixture(autouse=True)
def _never_the_real_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _redirect(tmp_path, monkeypatch.setenv)
    monkeypatch.delenv("CLAUDE_AGENTS_CONFIG", raising=False)
    from test_claude_agents import ca
    for p in (*ca._live_files(), ca.account_file("a"), ca.state_dir(), ca.config_path()):
        if not Path(os.path.realpath(p)).is_relative_to(os.path.realpath(tmp_path)):
            pytest.exit(f"{Path(p).name} is outside the test's temporary folder; "
                        "refusing to run any test", returncode=3)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    try:
        result = yield
    except RealLoginTouched:
        result = None
    if _touched:
        pytest.exit(f"{item.nodeid} tried to reach this machine's real login or state "
                    f"({_touched[0]}, refused); stopping the run", returncode=3)
    return result
