"""trials/saved-sign-in.py, whole, in a made-up home with a made-up claude."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "trials/saved-sign-in.py"
NAME = "secret-name@example.com"
# None of these may ever be printed.
SECRETS = ("tok-old-access", "tok-old-refresh", "tok-new-access", "tok-new-refresh",
           "secret-name", "uuid-saved", "uuid-live", "claude-says")

# Renews the sign-in, or does what MODE says.
FAKE = """#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
mode = MODE
home = os.environ["HOME"]
assert home.endswith("/switch-back-trial") and os.getcwd() == home
assert sys.argv[1:] == ["-p", "Reply with the word ok."]
assert not [k for k in os.environ if k.startswith(("CLAUDE", "ANTHROPIC"))]
path = home + "/.claude/.credentials.json"
for p, m in ((home, 0o700), (home + "/.claude", 0o700), (path, 0o600),
             (home + "/.claude.json", 0o600)):
    assert os.stat(p).st_mode & 0o777 == m
if mode in ("asleep", "deaf"):
    if mode == "deaf":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(60)
data = json.load(open(path))
login = data["claudeAiOauth"]
assert login["refreshToken"] == "tok-old-refresh"
login.update(accessToken="tok-new-access", refreshToken="tok-new-refresh",
             expiresAt=int((time.time() + 28800) * 1000))
if mode == "emptied":
    login.update(accessToken="", refreshToken="", expiresAt=0)
if mode == "no-expiry":
    del login["expiresAt"]
if mode == "text-expiry":
    login["expiresAt"] = "tok-new-access"
if mode == "no-scopes":
    login["scopes"] = []
if mode == "other-account":
    login["accountUuid"] = "uuid-live"
if mode == "drops-id":
    login.pop("accountUuid", None)
if mode == "adds-id":
    assert "accountUuid" not in login
    login["accountUuid"] = "uuid-saved"
if mode in ("other-beside", "none-beside"):
    with open(home + "/.claude.json", "w") as f:
        json.dump({"oauthAccount": {"accountUuid": "uuid-live"}} if mode == "other-beside"
                  else {}, f)
text = json.dumps(data)
if mode == "half-written":
    text = text[:60]
if mode != "not-renewed":
    with open(path, "w") as f:
        f.write(text)
saved = os.path.dirname(home) + "/.claude/claude-agents-account-secret-name@example.com.json"
if mode == "saved-changed":
    with open(saved, "a") as f:
        f.write(" ")
if mode == "came-into-use":
    with open(os.path.dirname(home) + "/.claude.json", "w") as f:
        json.dump({"oauthAccount": {"accountUuid": "uuid-saved"}}, f)
if mode == "unwritable":
    os.chmod(os.path.dirname(saved), 0o500)
if mode == "renewed-then-asleep":
    with open(os.path.dirname(home) + "/renewing", "w") as f:
        f.write(str(os.getpid()))
    os.rename(f.name, os.path.dirname(home) + "/renewed")
    time.sleep(60)
if mode == "emptied":
    sys.exit("claude-says it failed")
print("claude-says a limit was reached" if mode == "limit" else "Ok.")
"""


def _login(**kw) -> dict:
    return {"accessToken": "tok-old-access", "refreshToken": "tok-old-refresh",
            "expiresAt": int((time.time() - 86400) * 1000),
            "refreshTokenExpiresAt": int((time.time() + 86400) * 1000),
            "scopes": ["user:inference"], "accountUuid": "uuid-saved", **kw}


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    (h / ".local/bin").mkdir(parents=True)
    (h / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "uuid-live"}}))
    (h / ".claude/.credentials.json").write_text('{"claudeAiOauth": "the one in use"}')
    _save(h, _login())
    _fake(h, "good")
    return h


def _saved(h: Path) -> Path:
    return h / f".claude/claude-agents-account-{NAME}.json"


def _save(h: Path, login) -> None:
    _saved(h).write_text(json.dumps(
        {"oauthAccount": {"accountUuid": "uuid-saved", "emailAddress": NAME},
         "claudeAiOauth": login}))
    _saved(h).chmod(0o600)


def _fake(h: Path, mode: str) -> None:
    claude = h / ".local/bin/claude"
    claude.write_text(FAKE.replace("MODE", repr(mode), 1))
    claude.chmod(0o755)


def _env(h: Path) -> dict:
    return dict(os.environ, HOME=str(h), ANTHROPIC_API_KEY="x", CLAUDE_CODE_OAUTH_TOKEN="x")


def _trial(h: Path, mode: str = "run", name: str = NAME, script: Path = SCRIPT):
    """Run it; whatever happens, nothing secret comes out and the account in
    use and the saved file's mode are as they were."""
    live = (h / ".claude/.credentials.json").read_bytes()
    r = subprocess.run([sys.executable, "-I", str(script), mode, name], env=_env(h),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    _clean(r.stdout + r.stderr)
    assert r.stderr == ""
    assert (h / ".claude/.credentials.json").read_bytes() == live
    if _saved(h).exists():
        assert _saved(h).stat().st_mode & 0o777 == 0o600
    assert not list((h / ".claude").glob(".*.tmp"))
    return r


def _clean(text: str) -> None:
    assert not [s for s in SECRETS if s in text], text


def _tokens(h: Path) -> tuple[str, str]:
    got = json.loads(_saved(h).read_text())
    assert got["oauthAccount"] == {"accountUuid": "uuid-saved", "emailAddress": NAME}
    return got["claudeAiOauth"]["accessToken"], got["claudeAiOauth"]["refreshToken"]


NEW, OLD = ("tok-new-access", "tok-new-refresh"), ("tok-old-access", "tok-old-refresh")


def test_a_renewed_sign_in_passes_and_goes_back(home: Path) -> None:
    r = _trial(home)
    assert r.returncode == 0, r.stdout
    assert r.stdout.splitlines()[-1].endswith(" PASS")
    assert _tokens(home) == NEW
    assert not (home / "switch-back-trial").exists()


@pytest.mark.parametrize(("mode", "tokens", "said"), [
    ("limit", NEW, 'FAIL: renewed, but the answer wasn\'t "ok"'),
    ("not-renewed", OLD, "FAIL: an answer, but no renewed access token"),
    ("emptied", OLD, "FAIL: no answer and no renewed access token")])
def test_a_failed_trial_keeps_the_best_sign_in_there_is(home: Path, mode, tokens, said) -> None:
    _fake(home, mode)
    r = _trial(home)
    assert r.returncode == 1
    assert said in r.stdout.splitlines()[-1]
    assert _tokens(home) == tokens
    assert not (home / "switch-back-trial").exists()


@pytest.mark.parametrize("mode", [
    "half-written", "no-expiry", "text-expiry", "no-scopes", "other-account",
    "saved-changed", "came-into-use", "unwritable"])
def test_a_doubtful_sign_in_never_replaces_the_saved_one(home: Path, mode) -> None:
    _fake(home, mode)
    try:
        r = _trial(home)
    finally:
        (home / ".claude").chmod(0o700)
    assert r.returncode == 3, r.stdout
    assert "NOT PUT BACK" in r.stdout and str(home / "switch-back-trial") in r.stdout
    assert _tokens(home) == OLD
    assert (home / "switch-back-trial").is_dir()
    # The next start says so instead of beginning anew.
    r = _trial(home)
    assert r.returncode == 2 and "left by an earlier trial" in r.stdout
    assert (home / "switch-back-trial").is_dir()


@pytest.mark.parametrize(("saved_id", "mode", "code"), [
    (False, "adds-id", 0), (False, "good", 0), (True, "drops-id", 0), (True, "none-beside", 0),
    (False, "other-account", 3), (False, "other-beside", 3), (True, "other-beside", 3),
    (False, "none-beside", 3)])
def test_the_account_is_told_by_every_id_there_is(home: Path, saved_id, mode, code) -> None:
    """The ID in the sign-in itself is optional."""
    login = _login()
    if not saved_id:
        del login["accountUuid"]
    _save(home, login)
    _fake(home, mode)
    r = _trial(home)
    assert r.returncode == code, r.stdout
    assert _tokens(home) == (NEW if code == 0 else OLD)
    assert (home / "switch-back-trial").exists() == (code == 3)


def test_write_back_after_a_kill_between_the_write_and_the_clean_up(home: Path,
                                                                    tmp_path: Path) -> None:
    line = "        shutil.rmtree(scratch())\n"
    text = SCRIPT.read_text()
    assert text.count(line) == 1
    killed = tmp_path / "killed.py"
    killed.write_text(text.replace(line, "        os.kill(os.getpid(), signal.SIGKILL)\n"))
    assert _trial(home, script=killed).returncode == -signal.SIGKILL
    assert _tokens(home) == NEW and (home / "switch-back-trial").exists()
    r = _trial(home, "write-back")
    assert r.returncode == 0 and "already" in r.stdout
    assert _tokens(home) == NEW and not (home / "switch-back-trial").exists()


def test_write_back_finishes_what_a_run_could_not(home: Path) -> None:
    _fake(home, "unwritable")
    try:
        assert _trial(home).returncode == 3
    finally:
        (home / ".claude").chmod(0o700)
    r = _trial(home, "write-back")
    assert r.returncode == 0, r.stdout
    assert _tokens(home) == NEW
    assert not (home / "switch-back-trial").exists()
    assert _trial(home, "write-back").returncode == 2


def _begin(h: Path, ready) -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, "-I", str(SCRIPT), "run", NAME], env=_env(h),
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    end = time.monotonic() + 30
    while not ready():
        assert time.monotonic() < end and p.poll() is None
        time.sleep(0.02)
    return p


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_a_signal_after_the_renewal_still_puts_it_back(home: Path, sig) -> None:
    _fake(home, "renewed-then-asleep")
    p = _begin(home, (home / "renewed").exists)
    p.send_signal(sig)
    out = p.communicate(timeout=30)[0]
    _clean(out)
    assert p.returncode == 1 and "stopped by a signal" in out
    assert _tokens(home) == NEW
    assert not (home / "switch-back-trial").exists()


def test_a_reader_that_went_away_still_gets_it_put_back(home: Path) -> None:
    _fake(home, "renewed-then-asleep")
    p = _begin(home, (home / "renewed").exists)
    p.stdout.close()
    p.terminate()
    p.wait(timeout=30)
    assert _tokens(home) == NEW
    assert not (home / "switch-back-trial").exists()


def test_a_killed_run_is_finished_by_write_back(home: Path) -> None:
    _fake(home, "renewed-then-asleep")
    p = _begin(home, (home / "renewed").exists)
    p.kill()
    p.communicate(timeout=30)
    assert _tokens(home) == OLD
    assert _trial(home).returncode == 2
    try:  # its Claude Code still runs, and could renew the sign-in again
        r = _trial(home, "write-back")
        assert r.returncode == 3 and "still runs" in r.stdout
    finally:
        os.kill(int((home / "renewed").read_text()), signal.SIGKILL)
    assert _tokens(home) == OLD
    assert _trial(home, "write-back").returncode == 0
    assert _tokens(home) == NEW


@pytest.mark.parametrize("mode", ["asleep", "deaf"])
def test_no_answer_in_time_is_a_failure(home: Path, tmp_path: Path, mode) -> None:
    _fake(home, mode)
    short = tmp_path / "short.py"
    short.write_text(SCRIPT.read_text().replace("ANSWER_S = 120.0", "ANSWER_S = 1.0")
                     .replace("GRACE_S = 10.0", "GRACE_S = 1.0"))
    r = _trial(home, script=short)
    assert r.returncode == 1 and "no answer in 1 s" in r.stdout
    assert _tokens(home) == OLD


@pytest.mark.parametrize("line", ["    set_up(name)\n", "    at = put_back(name)\n",
                                  "            ok = answers()\n"])
def test_an_unforeseen_error_gives_its_type_only(home: Path, tmp_path: Path, line) -> None:
    text = SCRIPT.read_text()
    assert text.count(line) == 1
    pad = line[:len(line) - len(line.lstrip())]
    bad = tmp_path / "bad.py"
    bad.write_text(text.replace(line, pad + 'raise RuntimeError("tok-old-access")\n'))
    r = _trial(home, script=bad)
    assert r.returncode in (1, 3) and "(RuntimeError)" in r.stdout
    assert _tokens(home) == OLD


def _no_field(h: Path) -> None:
    login = _login()
    del login["expiresAt"]
    _save(h, login)


REFUSALS = {
    "the field missing": (_no_field, "isn't whole"),
    "the field a text": (lambda h: _save(h, _login(expiresAt="tok-old-access")), "isn't whole"),
    "the field true": (lambda h: _save(h, _login(expiresAt=True)), "isn't whole"),
    "the field NaN": (lambda h: _save(h, _login(expiresAt=float("nan"))), "isn't whole"),
    "a broken file": (lambda h: _saved(h).write_text('{"claudeAiOauth": {"tok-old-access'),
                      "isn't whole"),
    "not UTF-8": (lambda h: _saved(h).write_bytes(b'{"tok-old-access": "\xff'), "isn't whole"),
    "no refresh token": (lambda h: _save(h, _login(refreshToken="")), "isn't whole"),
    "not expired": (lambda h: _save(h, _login(expiresAt=int((time.time() + 60) * 1000))),
                    "would prove nothing"),
    "ended": (lambda h: _save(h, _login(refreshTokenExpiresAt=1000)), "reached its end"),
    "not saved": (lambda h: _saved(h).unlink(), "no account is saved"),
    "in use": (lambda h: (h / ".claude.json").write_text(
        '{"oauthAccount": {"accountUuid": "uuid-saved"}}'), "the one in use"),
    "in use unknown": (lambda h: (h / ".claude.json").write_text("{"), "can't tell"),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_it_refuses_with_nothing_changed(home: Path, case) -> None:
    spoil, said = REFUSALS[case]
    spoil(home)
    _fake(home, "no claude may run")
    before = _saved(home).read_bytes() if _saved(home).exists() else None
    r = _trial(home)
    assert r.returncode == 2 and "REFUSED" in r.stdout and said in r.stdout
    assert before == (_saved(home).read_bytes() if _saved(home).exists() else None)
    assert not (home / "switch-back-trial").exists()


def test_it_refuses_while_auth_changes_the_account(home: Path) -> None:
    state = home / ".local/state/claude-agents"
    state.mkdir(parents=True)
    with open(state / "change.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        r = _trial(home)
    assert r.returncode == 2 and "under way" in r.stdout
    assert _tokens(home) == OLD


def test_fields_a_sign_in_can_do_without_may_change(home: Path) -> None:
    _save(home, _login(subscriptionType=None))
    assert _trial(home).returncode == 0
    assert _tokens(home) == NEW


@pytest.mark.parametrize("name", ["../secret-name", "", "-x"])
def test_it_refuses_a_name_that_is_no_account_name(home: Path, name) -> None:
    r = _trial(home, name=name)
    assert r.returncode == 2 and "give `run`" in r.stdout
