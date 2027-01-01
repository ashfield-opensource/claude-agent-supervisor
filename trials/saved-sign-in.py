#!/usr/bin/env python3
"""Does a saved sign-in that lay unused still work, with no new login?
(issue #16, point 2)

    python3 -I trials/saved-sign-in.py run NAME         # the trial
    python3 -I trials/saved-sign-in.py write-back NAME  # after a killed run

NAME is an account saved by `claude-agents auth` that isn't in use and whose
access token has expired. No agent is stopped and the account in use isn't
touched. The trial puts the saved sign-in into a scratch home,
~/switch-back-trial, and has Claude Code answer one word there, for which it
must renew the access token. PASS: it said "ok" and the new token is valid.

A renewal may end the old refresh token, so the renewed sign-in then goes back
into the saved file, however the trial ended, a signal included. It does so
only if it is whole and of the same account: Claude Code empties a sign-in it
can't renew. Then the scratch home is deleted. If the sign-in can't be put back,
the scratch home stays and its path is printed; `write-back` tries again, and
`rm -rf` removes it once the sign-in is given up. Do that the same day. Never
open the files in it by hand.

Let nobody run `claude-agents auth` meanwhile (two minutes or so). The trial
takes the lock `auth` takes, but an older claude-agents has none. /home must be
on encrypted storage.

It prints times and sentences of its own: no token, no account name, nothing
Claude Code says and no text of a file, in an error either.

Exit code: 0 PASS, 1 FAIL, 2 refused with nothing changed, 3 the sign-in isn't
back in its file.
"""
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ANSWER_S = 120.0  # how long Claude Code gets to answer
GRACE_S = 10.0  # and then to end, before it is killed
NAME = re.compile(r"[a-z0-9][a-z0-9._+@-]{0,63}")  # as in claude-agents
TEXTS = ("accessToken", "refreshToken")
stopped = False  # a signal came


class Refused(Exception):
    """Nothing was changed. Its text is always one of this file's own."""


class NotBack(Exception):
    """The sign-in isn't back in its file. Its text is this file's own."""


def clock(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(at))


def say(text: str) -> None:
    try:
        print(f"{clock(time.time())} {text}", flush=True)
    except OSError:
        pass  # the terminal is gone; the sign-in must go back all the same


def scratch() -> Path:
    return Path.home() / "switch-back-trial"


def scratch_login() -> Path:
    return scratch() / ".claude/.credentials.json"


def running() -> Path:
    """Locked for as long as Claude Code runs in the scratch home."""
    return scratch() / "running"


def digest_file() -> Path:
    return scratch() / "saved-digest"


def saved_file(name: str) -> Path:
    return Path.home() / f".claude/claude-agents-account-{name}.json"


def load(path: Path) -> dict:
    """A JSON file's object, or {}: an error's text could quote the file."""
    try:
        got = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    return got if isinstance(got, dict) else {}


def part(data: dict, key: str) -> dict:
    got = data.get(key)
    return got if isinstance(got, dict) else {}


def when(value) -> float | None:
    """A time in milliseconds as unix seconds, or None if it isn't one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1e14:
        return None
    return value / 1000


def whole(login: dict) -> bool:
    """Whether ``login`` has the fields a sign-in needs."""
    return (all(isinstance(login.get(k), str) and login[k] for k in TEXTS)
            and when(login.get("expiresAt")) is not None
            and isinstance(login.get("scopes"), list) and bool(login["scopes"]))


def uuid(data: dict) -> str | None:
    got = part(data, "oauthAccount").get("accountUuid")
    return got if isinstance(got, str) and got else None


def same_account(login: dict, uid: str | None) -> bool:
    """Whether the scratch home's sign-in is of account ``uid``, the saved
    one's. Its own field for that is optional; what Claude Code keeps beside
    it isn't. No ID found may differ, and one at least must be there."""
    found = [uuid(load(scratch() / ".claude.json")), login.get("accountUuid")]
    return uid is not None and {x for x in found if x is not None} == {uid}


def in_use() -> str:
    got = uuid(load(Path.home() / ".claude.json"))
    if got is None:
        raise Refused("can't tell which account is in use")
    return got


def write_600(path: Path, data: bytes) -> None:
    """Replace ``path`` whole by rename, mode 600, no copy left behind."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def as_bytes(data: dict) -> bytes:
    return (json.dumps(data, indent=2) + "\n").encode()


def lock() -> int:
    """The lock `claude-agents auth` holds while it changes the account."""
    state = Path.home() / ".local/state/claude-agents"
    state.mkdir(parents=True, exist_ok=True)
    fd = os.open(state / "change.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refused("a change of the account is under way") from None
    return fd


def still_runs() -> bool:
    """Whether Claude Code runs in the scratch home, an earlier run's too: it
    could renew the sign-in after it was read."""
    with open(running(), "ab") as f:
        for _ in range(20):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                time.sleep(0.1)
    return True


def set_up(name: str) -> None:
    """Refuse, or make the scratch home with the saved sign-in in it."""
    if os.path.lexists(scratch()):
        raise Refused(f"{scratch()} is there, left by an earlier trial; if that was "
                      "this one, run `write-back` with the same name")
    try:
        raw = saved_file(name).read_bytes()
    except OSError:
        raise Refused("no account is saved under that name") from None
    saved = load(saved_file(name))
    login, uid = part(saved, "claudeAiOauth"), uuid(saved)
    if uid is None or not whole(login):
        raise Refused("the saved sign-in isn't whole, or doesn't say when its access "
                      "token expires")
    if uid == in_use():
        raise Refused("that account is the one in use")
    now, at = time.time(), when(login["expiresAt"])
    if at >= now:
        raise Refused(f"its access token is valid until {clock(at)}, so an answer "
                      "would prove nothing")
    end = when(login.get("refreshTokenExpiresAt"))
    if end is not None and end <= now:
        raise Refused("the saved sign-in has reached its end")
    say(f"the saved access token expired {clock(at)}")
    scratch().mkdir(mode=0o700)
    try:
        scratch_login().parent.mkdir(mode=0o700)
        write_600(digest_file(), hashlib.sha256(raw).hexdigest().encode())
        write_600(scratch() / ".claude.json", as_bytes({"oauthAccount": saved["oauthAccount"]}))
        write_600(scratch_login(), as_bytes({"claudeAiOauth": login}))
    except OSError:
        shutil.rmtree(scratch(), ignore_errors=True)
        raise Refused("the scratch home can't be filled") from None


def signal_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


def answers() -> bool:
    """Whether Claude Code, in the scratch home, answers "ok" and no more.
    Nothing of its group still runs on return."""
    claude = Path.home() / ".local/bin/claude"
    # Nothing of ours but this: a variable could hold another login.
    env = {"HOME": str(scratch()), "PATH": f"{claude.parent}:/usr/local/bin:/usr/bin:/bin",
           "LANG": "C.UTF-8"}
    with open(scratch() / "answer", "w+b") as out, open(running(), "ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        p = subprocess.Popen([str(claude), "-p", "Reply with the word ok."], env=env,
                             cwd=scratch(), stdin=subprocess.DEVNULL, stdout=out,
                             stderr=subprocess.DEVNULL, start_new_session=True,
                             pass_fds=(held.fileno(),))
        end = time.monotonic() + ANSWER_S
        while p.poll() is None and not stopped and time.monotonic() < end:
            time.sleep(0.1)
        if p.poll() is None:
            say("stopped by a signal" if stopped else f"no answer in {ANSWER_S:.0f} s")
            signal_group(p.pid, signal.SIGTERM)
            end = time.monotonic() + GRACE_S
            while p.poll() is None and time.monotonic() < end:
                time.sleep(0.1)
        signal_group(p.pid, signal.SIGKILL)
        p.wait()
        out.seek(0)
        text = out.read(1000)
    return p.returncode == 0 and re.sub(rb"[\s.!]", b"", text).lower() == b"ok"


def put_back(name: str) -> float | None:
    """Put a renewed sign-in into the saved file and delete the scratch home.
    Returns when the new access token expires, or None if there is none."""
    path = saved_file(name)
    try:
        if still_runs():
            raise NotBack("Claude Code still runs in the scratch home")
        same = hashlib.sha256(path.read_bytes()).hexdigest() == digest_file().read_text()
    except (OSError, ValueError):
        raise NotBack("the saved file or the scratch home can't be read") from None
    saved, login = load(path), part(load(scratch_login()), "claudeAiOauth")
    old, at = part(saved, "claudeAiOauth"), None
    if not same and not (login == old and whole(login)):
        raise NotBack("the saved file isn't the one the trial began with")
    if not same:  # killed between the write and the clean-up
        at = when(login["expiresAt"])
        say("the sign-in is in the saved file already")
    elif login == old:
        say("the sign-in wasn't renewed; the saved file is as it was")
    elif login and login.get("refreshToken") == "":
        say("Claude Code emptied the sign-in: it couldn't be renewed; the saved file is "
            "as it was")
    elif not whole(login) or not same_account(login, uuid(saved)):
        raise NotBack("the sign-in in the scratch home isn't whole, or is another account's")
    else:
        try:
            if uuid(saved) == in_use():
                raise NotBack("that account has come into use meanwhile")
            write_600(path, as_bytes({**saved, "claudeAiOauth": login}))
        except Refused as exc:
            raise NotBack(str(exc)) from None
        except OSError:
            raise NotBack("the saved file can't be written") from None
        at = when(login["expiresAt"])
        say(f"the renewed sign-in is in the saved file; its access token expires {clock(at)}")
    try:
        shutil.rmtree(scratch())
    except OSError:
        say(f"{scratch()} can't be deleted whole: remove it by hand, without opening its files")
    else:
        say("deleted the scratch home")
    return at


def run(name: str) -> int:
    set_up(name)
    ok = False
    try:
        if not stopped:
            ok = answers()
    except Exception as exc:  # noqa: BLE001 - its type only, never its text
        say(f"Claude Code didn't run ({type(exc).__name__})")
    at = put_back(name)
    renewed = at is not None and at > time.time()
    if ok and renewed:
        say("PASS")
        return 0
    say("FAIL: " + ("renewed, but the answer wasn't \"ok\"" if renewed else
                    "an answer, but no renewed access token" if ok else
                    "no answer and no renewed access token"))
    return 1


def write_back(name: str) -> int:
    if not scratch().is_dir():
        raise Refused("there is no scratch home to write back from")
    if not saved_file(name).is_file():
        raise Refused("no account is saved under that name")
    return 0 if put_back(name) is not None else 1


def on_signal(*_) -> None:
    global stopped
    stopped = True


def main(argv: list[str]) -> int:
    modes = {"run": run, "write-back": write_back}
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, on_signal)
    try:
        if len(argv) != 2 or argv[0] not in modes or not NAME.fullmatch(argv[1]):
            raise Refused("give `run` or `write-back`, and a saved account's name")
        fd = lock()
        try:
            return modes[argv[0]](argv[1])
        finally:
            os.close(fd)
    except Refused as exc:
        say(f"REFUSED, nothing changed: {exc}")
        return 2
    except NotBack as exc:
        say(f"NOT PUT BACK: {exc}. {scratch()} stays: run `write-back`, or remove it once "
            "the sign-in is given up, today; don't open its files")
        return 3
    except Exception as exc:  # noqa: BLE001 - its type only: its text can quote a file
        say(f"stopped by an error of its own ({type(exc).__name__})"
            + (f"; {scratch()} is there: run `write-back`" if scratch().exists() else ""))
        return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
