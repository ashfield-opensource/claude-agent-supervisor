"""Proving a saved sign-in, and logging in again without moving the agents
(#85): the whole program, in a made-up home with a made-up claude."""

from __future__ import annotations

import argparse
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROGRAM = Path(__file__).parents[1] / "claude-agents"
_spec = importlib.util.spec_from_loader("ca_prove", importlib.machinery.SourceFileLoader(
    "ca_prove", str(PROGRAM)))
ca = importlib.util.module_from_spec(_spec)
sys.modules["ca_prove"] = ca
_spec.loader.exec_module(ca)

NAME, OTHER = "secret-b@example.com", "secret-c@example.com"
TOKENS = ("tok-", "uuid-", "claude-says")
NAMES = ("secret-", "example.com")

# Renews the sign-in, or does what $home/mode says.
FAKE = """#!/usr/bin/env python3
import json, os, signal, sys, time
home = os.environ["HOME"]
real = os.path.dirname(home)
assert home == real + "/.claude-agents-sign-in" and os.getcwd() == home
assert not [k for k in os.environ if k.startswith(("CLAUDE", "ANTHROPIC", "AGENTS"))]
with open(real + "/ran", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
mode = open(real + "/mode").read()
path = home + "/.claude/.credentials.json"
assert os.stat(home).st_mode & 0o777 == 0o700
now = int(time.time() * 1000)
if sys.argv[1:] == ["auth", "login"]:
    assert not os.path.exists(path) and sys.stdin.isatty()
    if mode == "gives-up":
        sys.exit(1)
    uid = "uuid-c" if mode == "other-account" else "uuid-b"
    with open(home + "/.claude.json", "w") as f:
        json.dump({"oauthAccount": {"accountUuid": uid, "fresh": True}}, f)
    data = {"claudeAiOauth": {"accountUuid": uid, "scopes": ["x"]}}
else:
    args = sys.argv[1:]
    assert args[0] == "-p" and args[args.index("--tools") + 1] == ""
    assert {"--safe-mode", "--strict-mcp-config", "--no-session-persistence"} <= set(args)
    assert os.stat(path).st_mode & 0o777 == 0o600 and not sys.stdin.isatty()
    data = json.load(open(path))
    assert data["claudeAiOauth"]["expiresAt"] == 1  # so that it has to renew it
if mode == "asleep":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(60)
login = data["claudeAiOauth"]
new = "tok-newer" if login.get("accessToken") == "tok-new" else "tok-new"
login.update(accessToken=new, refreshToken=new + "-r", expiresAt=now + 28800000)
if mode == "emptied":
    login.update(accessToken="", refreshToken="", expiresAt=0)
if mode == "older":
    login.update(expiresAt=2)
if mode == "no-scopes":
    del login["scopes"]
if mode == "other-account":
    login["accountUuid"] = "uuid-c"
text = json.dumps(data)
if mode == "half-written":
    text = text[:50]
if mode != "not-renewed":
    with open(path, "w") as f:
        f.write(text)
if mode == "then-asleep":
    with open(real + "/pid", "w") as f:
        f.write(str(os.getpid()))
    os.rename(f.name, real + "/renewed")
    time.sleep(60)
print("claude-says something")
sys.exit(1)  # at a usage limit, say: the renewal is what counts
"""


def _parts(uid: str, token: str, **kw) -> dict:
    return {"oauthAccount": {"accountUuid": uid, "emailAddress": "secret-mail"},
            "claudeAiOauth": {"accessToken": token, "refreshToken": token + "-r",
                              "expiresAt": int((time.time() + 3600) * 1000),  # still valid
                              "refreshTokenExpiresAt": int((time.time() + 86400) * 1000),
                              "scopes": ["x"], "accountUuid": uid, **kw}}


def _saved(h: Path, name: str = NAME) -> Path:
    return h / f".claude/claude-agents-account-{name}.json"


def _config(h: Path, *more: str) -> None:
    (h / ".config/claude-agents/config.env").write_text("\n".join([
        f"AGENTS_ROOT={h}/agents", f"AGENTS_CLAUDE={h}/made-up-claude",
        f"AGENTS_ALERT_CMD=cat >> {h}/alerts; echo >> {h}/alerts",
        f"AGENTS_ROTATE=live {NAME} {OTHER}", *more]) + "\n")


@pytest.fixture
def h(tmp_path: Path, monkeypatch) -> Path:
    h = tmp_path / "home"
    for d in (".claude", ".config/claude-agents", "agents"):
        (h / d).mkdir(parents=True)
    _config(h, "AGENTS_ENCRYPTED_HOME=yes")
    live = _parts("uuid-a", "tok-a")
    (h / ".claude.json").write_text(json.dumps({"oauthAccount": live["oauthAccount"]}))
    (h / ".claude/.credentials.json").write_text(
        json.dumps({"claudeAiOauth": live["claudeAiOauth"]}))
    for name, parts in (("live", live), (NAME, _parts("uuid-b", "tok-b"))):
        _saved(h, name).write_text(json.dumps(parts))
        _saved(h, name).chmod(0o600)
    (h / "made-up-claude").write_text(FAKE)
    (h / "made-up-claude").chmod(0o755)
    (h / "mode").write_text("good")
    for k in ("CLAUDECODE", "CLAUDE_CONFIG_DIR", "CLAUDE_AGENTS_STATE", "CLAUDE_AGENTS_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    return h


def _run(h: Path, *args: str, tty: bool = False, names: bool = False, program: Path = PROGRAM):
    """Run it: no token, ID or word of Claude's ever comes out, nor, unless
    ``names``, an account's name; an alert never has one."""
    ours, theirs = os.openpty()
    try:
        r = subprocess.run([sys.executable, str(program), *args], capture_output=True, text=True,
                           stdin=theirs if tty else subprocess.DEVNULL, timeout=60)
    finally:
        os.close(ours)
        os.close(theirs)
    out = r.stdout + r.stderr
    if args[-1:] == ("login",):  # the made-up claude speaks to the person there
        out = out.replace("claude-says something\n", "")
    assert not [s for s in TOKENS if s in out], out
    assert names or not [s for s in NAMES if s in out], out
    assert not [s for s in (*TOKENS, *NAMES) if s in _alerts(h)]
    assert not list((h / ".claude").glob(".claude-agents-account*.tmp"))
    return argparse.Namespace(code=r.returncode, out=out)


def _alerts(h: Path) -> str:
    return (h / "alerts").read_text() if (h / "alerts").exists() else ""


def _ran(h: Path) -> int:
    return len((h / "ran").read_text().splitlines()) if (h / "ran").exists() else 0


def _token(h: Path, name: str = NAME) -> str:
    return json.loads(_saved(h, name).read_text())["claudeAiOauth"]["accessToken"]


def _live(h: Path) -> str:
    return json.loads((h / ".claude/.credentials.json").read_text())["claudeAiOauth"]["accessToken"]


def _left(h: Path) -> bool:
    return (h / ".claude-agents-sign-in").exists()


def test_a_switch_proves_the_sign_in_first_and_uses_the_renewed_one(h: Path) -> None:
    r = _run(h, "auth", NAME, names=True)
    assert r.code == 0, r.out
    assert _ran(h) == 1 and _live(h) == _token(h) == "tok-new" and not _left(h)
    assert _saved(h).stat().st_mode & 0o777 == 0o600


def _agent(h: Path) -> Path:
    sid = "11111111-2222-4333-8444-555555555555"
    (h / f"agents/{sid}.worktree").mkdir()
    (h / f"agents/{sid}.json").write_text('{"name": "one", "account": "uuid-a"}')
    return h / f"agents/{sid}.json"


def test_a_dead_sign_in_stops_nobody_and_is_said_once(h: Path) -> None:
    agent = _agent(h)
    before = agent.read_bytes(), agent.stat().st_mtime_ns, _saved(h).read_bytes()
    (h / "mode").write_text("emptied")
    for tty in (False, True):
        r = _run(h, "auth", NAME, tty=tty, names=True)
        assert r.code == ca.EXIT_DEAD and "no agent was stopped" in r.out
    assert before == (agent.read_bytes(), agent.stat().st_mtime_ns, _saved(h).read_bytes())
    assert _live(h) == "tok-a" and not _left(h)
    assert _alerts(h).count("no longer works") == 1
    assert f"{NAME}'s saved sign-in no longer works" in _run(h, "auth", names=True).out


def test_a_dead_one_counts_though_its_alert_failed(h: Path) -> None:
    (h / "mode").write_text("emptied")
    _config(h, "AGENTS_ENCRYPTED_HOME=yes", "AGENTS_ALERT_CMD=false")
    _run(h, "prove", names=True)
    assert _alerts(h) == ""
    assert "no longer works" in _run(h, "auth", names=True).out
    _config(h, "AGENTS_ENCRYPTED_HOME=yes")
    for _ in range(2):
        _run(h, "prove")
    assert _alerts(h).count("no longer works") == 1


def test_one_that_cant_be_told_stops_the_supervisors_switch_not_a_persons(h: Path) -> None:
    (h / "mode").write_text("not-renewed")
    r = _run(h, "auth", NAME, names=True)
    assert r.code == ca.EXIT_UNPROVED and _live(h) == "tok-a"
    r = _run(h, "auth", NAME, tty=True, names=True)
    assert r.code == 0 and "switching all the same" in r.out and _live(h) == "tok-b"


@pytest.mark.parametrize("kw", [{"refreshTokenExpiresAt": 1000}, {"refreshToken": ""},
                                {"expiresAt": "tok-x"}, {"scopes": []}])
def test_one_that_has_ended_or_isnt_whole_is_dead_without_a_try(h: Path, kw) -> None:
    _saved(h).write_text(json.dumps(_parts("uuid-b", "tok-b", **kw)))
    assert _run(h, "auth", NAME, names=True).code == ca.EXIT_DEAD and _ran(h) == 0


def test_the_daily_proof_leaves_out_the_account_in_use(h: Path) -> None:
    r = _run(h, "prove")
    assert r.code == 0 and "1 work, 0 no longer do" in r.out
    assert _ran(h) == 1 and _token(h) == "tok-new"
    assert _token(h, "live") == _live(h) == "tok-a"
    (h / "mode").write_text("emptied")
    _saved(h, OTHER).write_text(json.dumps(_parts("uuid-c", "tok-c")))
    for _ in range(2):
        r = _run(h, "prove")
        assert r.code == 0 and "0 work, 2 no longer do" in r.out
    assert _alerts(h).count("no longer works") == 2  # one each, not one a day


def test_not_in_use_is_asked_under_the_lock(h: Path, monkeypatch) -> None:
    """An account that came into use while `prove` waited for the lock."""
    @contextlib.contextmanager
    def one_change():
        (h / ".claude.json").write_text('{"oauthAccount": {"accountUuid": "uuid-b"}}')
        yield
    monkeypatch.setattr(ca, "one_change", one_change)
    _saved(h, "live").unlink()
    ca.cmd_prove(ca.load_config(), None)
    assert _ran(h) == 0 and _token(h) == "tok-b"
    with pytest.raises(ca.Undecided, match="in use"):
        ca.prove(ca.load_config(), NAME)
    assert _ran(h) == 0
    (h / ".claude.json").write_text("{")            # can't tell
    with pytest.raises(ca.Undecided, match="can't tell"):
        ca.prove(ca.load_config(), NAME)
    assert _ran(h) == 0


@pytest.mark.parametrize("mode", ["half-written", "older", "no-scopes", "other-account"])
def test_a_doubtful_one_is_left_to_a_person(h: Path, mode) -> None:
    (h / "mode").write_text(mode)
    r = _run(h, "prove")
    assert r.code == ca.EXIT_UNPROVED and str(h / ".claude-agents-sign-in") in r.out
    assert _token(h) == "tok-b" and _left(h) and "stays" in _alerts(h)
    (h / "mode").write_text("good")
    for _ in range(3):
        assert _run(h, "prove").code == ca.EXIT_UNPROVED  # and no other is begun over it
    assert _alerts(h).count("stays") == 1           # once for each that is left
    assert time.time() - ca._proofs()["daily"] < 60  # so not tried again before tomorrow
    assert _ran(h) == 1 and _token(h) == "tok-b" and _left(h)


def _killed(h: Path) -> None:
    """A proof killed after Claude Code has renewed the sign-in."""
    (h / "mode").write_text("then-asleep")
    p = _begin(h)
    p.kill()
    p.communicate(timeout=30)
    assert _token(h) == "tok-b" and _left(h)


def _begin(h: Path) -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, str(PROGRAM), "prove"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    end = time.monotonic() + 30
    while not (h / "renewed").exists():
        assert time.monotonic() < end and p.poll() is None
        time.sleep(0.02)
    (h / "mode").write_text("good")
    return p


def _end_claude(h: Path) -> None:
    os.kill(int((h / "renewed").read_text()), signal.SIGKILL)


def test_the_next_start_finishes_a_killed_proof(h: Path) -> None:
    _killed(h)
    r = _run(h, "prove")                            # its Claude Code still runs
    assert r.code == ca.EXIT_UNPROVED and _token(h) == "tok-b"
    _end_claude(h)
    _config(h, "AGENTS_ENCRYPTED_HOME=yes", "AGENTS_ROTATE=")
    r = _run(h, "prove")
    assert r.code == 0 and "in its saved file now" in r.out
    assert _token(h) == "tok-new" and not _left(h) and _ran(h) == 1


def test_a_switch_finishes_a_killed_proof_first(h: Path) -> None:
    _killed(h)
    _end_claude(h)
    r = _run(h, "auth", NAME, names=True)
    assert r.code == 0 and "in its saved file now" in r.out
    assert _ran(h) == 2 and _live(h) == "tok-newer" and not _left(h)


def test_a_persons_switch_waits_for_the_accounts_own_leftover(h: Path) -> None:
    _killed(h)                                      # its Claude Code still runs
    r = _run(h, "auth", NAME, tty=True, names=True)
    assert r.code == ca.EXIT_UNPROVED and "newer sign-in may be in" in r.out
    assert _live(h) == "tok-a"
    _saved(h, OTHER).write_text(json.dumps(_parts("uuid-c", "tok-c")))
    r = _run(h, "auth", OTHER, tty=True, names=True)  # another's doesn't hold it up
    assert r.code == 0 and _live(h) == "tok-c"
    _end_claude(h)
    began = h / ".claude-agents-sign-in/began.json"
    began.write_text("{")                           # whose it is can't be told
    assert _run(h, "auth", NAME, tty=True, names=True).code == ca.EXIT_UNPROVED
    assert _live(h) == "tok-c"


def test_killed_while_the_folder_is_deleted_leaves_nothing_to_settle(
        h: Path, monkeypatch) -> None:
    monkeypatch.setattr(ca.shutil, "rmtree", lambda *a, **kw: None)  # killed just then
    with pytest.raises(ca.Undecided):
        ca.prove(ca.load_config(), NAME)
    (h / ".claude-agents-sign-in/began.json").unlink()
    r = _run(h, "prove")
    assert r.code == 0 and "nothing new" in r.out and not _left(h)
    assert _alerts(h) == ""


def test_the_stop_signal_is_ignored_outside_a_proof(h: Path, tmp_path: Path) -> None:
    """A switch past its proof isn't cut short."""
    late = tmp_path / "late"
    text, line = PROGRAM.read_text(), "    agents_ok, cleared, prev = True, False, None\n"
    assert text.count(line) == 1
    late.write_text(text.replace(line, "    os.kill(os.getpid(), STOP_PROOF)\n" + line))
    r = _run(h, "auth", NAME, names=True, program=late)
    assert r.code == 0 and _live(h) == "tok-new"


def test_a_newer_saved_sign_in_is_never_replaced_by_a_leftover(h: Path) -> None:
    _killed(h)
    _end_claude(h)
    _saved(h).write_text(json.dumps(_parts("uuid-b", "tok-person")))
    _config(h, "AGENTS_ENCRYPTED_HOME=yes", "AGENTS_ROTATE=")
    r = _run(h, "prove")
    assert r.code == 0 and "the saved one is newer" in r.out
    assert _token(h) == "tok-person" and not _left(h)


def test_a_leftover_of_the_account_now_in_use_is_left_to_a_person(h: Path) -> None:
    _killed(h)
    _end_claude(h)
    (h / ".claude.json").write_text('{"oauthAccount": {"accountUuid": "uuid-b"}}')
    assert _run(h, "prove").code == ca.EXIT_UNPROVED
    assert _token(h) == "tok-b" and _left(h)


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM,
                                 ca.STOP_PROOF])
def test_a_signal_still_puts_it_back(h: Path, sig) -> None:
    (h / "mode").write_text("then-asleep")
    p = _begin(h)
    p.send_signal(sig)
    p.communicate(timeout=30)
    assert p.returncode == 128 + sig and _token(h) == "tok-new" and not _left(h)


def test_it_ends_after_its_time(h: Path, tmp_path: Path) -> None:
    (h / "mode").write_text("asleep")
    short = tmp_path / "short"
    short.write_text(PROGRAM.read_text().replace("PROVE_S = 120.0", "PROVE_S = 1.0")
                     .replace("PROVE_GRACE_S = 10.0", "PROVE_GRACE_S = 1.0"))
    began = time.monotonic()
    r = _run(h, "prove", program=short)
    assert time.monotonic() - began < 30
    assert r.code == 0 and "1 couldn't be told" in r.out and _token(h) == "tok-b" and not _left(h)


def test_without_an_encrypted_home_nothing_is_copied(h: Path) -> None:
    for more in ((), ("AGENTS_ENCRYPTED_HOME=no",)):
        _config(h, *more)
        assert _run(h, "prove").code == 1
        r = _run(h, "auth", NAME, "login", tty=True)
        assert r.code == 1 and "AGENTS_ENCRYPTED_HOME" in r.out
    assert _run(h, "auth", NAME, names=True).code == 0  # as before there was a proof
    assert _ran(h) == 0 and _live(h) == "tok-b"


def test_a_login_again_moves_nobody(h: Path) -> None:
    agent = _agent(h)
    before = agent.read_bytes(), (h / ".claude/.credentials.json").read_bytes(), \
        (h / ".claude.json").read_bytes()
    r = _run(h, "auth", NAME, "login", tty=True, names=True)
    assert r.code == 0 and "no agent was moved" in r.out
    got = json.loads(_saved(h).read_text())
    assert got["claudeAiOauth"]["accessToken"] == "tok-new" and got["oauthAccount"]["fresh"]
    assert before == (agent.read_bytes(), (h / ".claude/.credentials.json").read_bytes(),
                      (h / ".claude.json").read_bytes())
    assert not _left(h) and _saved(h).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("mode", "said"), [
    ("gives-up", "no login was made"), ("emptied", "no login was made"),
    ("no-scopes", "no login was made"), ("half-written", "no login was made"),
    ("other-account", "another account's")])
def test_a_login_that_isnt_right_leaves_the_saved_one(h: Path, mode, said) -> None:
    (h / "mode").write_text(mode)
    r = _run(h, "auth", NAME, "login", tty=True, names=True)
    assert r.code == 1 and said in r.out and _token(h) == "tok-b" and not _left(h)


def test_a_login_is_for_a_person_and_an_account_not_in_use(h: Path, monkeypatch) -> None:
    r = _run(h, "auth", NAME, "login")
    assert r.code == 1 and "for a person" in r.out
    r = _run(h, "auth", "live", "login", tty=True)
    assert r.code == 1 and "reauth" in r.out
    assert _run(h, "auth", "nobody", "login", tty=True).code == 1
    monkeypatch.setenv("CLAUDECODE", "1")
    r = _run(h, "auth", NAME, "login", tty=True)
    assert r.code == 1 and "for a person" in r.out
    assert _ran(h) == 0
