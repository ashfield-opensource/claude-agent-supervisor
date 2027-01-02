"""Unit tests for claude-agents, the supervisor.

No tmux and no Claude Code: these cover what the supervisor *decides* — which
entries are agents, what it runs for each, how forks, renames, retirement,
adoption and the conversion of the old layout lay things out on disk.
"""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
import urllib.error
import uuid
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "claude-agents"
_loader = importlib.machinery.SourceFileLoader("claude_agents", str(SCRIPT))
_spec = importlib.util.spec_from_loader("claude_agents", _loader)
ca = importlib.util.module_from_spec(_spec)
sys.modules["claude_agents"] = ca  # dataclasses look their module up
_loader.exec_module(ca)


@pytest.fixture(autouse=True)
def no_tmux(monkeypatch: pytest.MonkeyPatch) -> list:
    """Never touch a real tmux server: the machine running the tests may be
    running real agents under the same socket name."""
    calls: list = []

    def fake(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(ca, "tmux", fake)
    return calls


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CLAUDE_AGENTS_STATE", str(tmp_path / "state"))
    (tmp_path / "agents").mkdir()
    return tmp_path


def _cfg(home: Path, **kw):
    return ca.Config(root=home / "agents", poll=0, **kw)


def _conversation(real: Path, session: str, *, age: float = 0.0, titles=()) -> Path:
    d = ca.project_dir(real.resolve())
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{session}.jsonl"
    lines = [{"type": "user", "cwd": str(real)}]
    lines += [{"type": "custom-title", "customTitle": t, "sessionId": session} for t in titles]
    f.write_text("".join(json.dumps(x) + "\n" for x in lines))
    t = time.time() - age
    os.utime(f, (t, t))
    return f


def _agent(home: Path, name: str, *, sid: str | None = None, conversation: bool = True, **meta):
    a = ca.create(_cfg(home), name, sid=sid, **meta)
    if conversation:
        _conversation(a.real, a.sid)
    return a


def _args(**kw):
    return argparse.Namespace(**kw)


def _git_repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    return path


def _worktrees(repo: Path) -> str:
    return subprocess.run(["git", "-C", str(repo), "worktree", "list"],
                          capture_output=True, text=True).stdout


# --- basics ----------------------------------------------------------------------


def test_slug_matches_claude_codes_project_folders() -> None:
    path = "/home/me/src/project/.claude/worktrees/bridge-cse_01Fd5gTSC"
    assert ca.slug(path) == "-home-me-src-project--claude-worktrees-bridge-cse-01Fd5gTSC"


def test_config_splits_own_settings_from_the_agents_environment(tmp_path: Path) -> None:
    conf = tmp_path / "config.env"
    conf.write_text(
        "# comment\n"
        "AGENTS_ROOT=~/crew\n"
        "AGENTS_CLAUDE_ARGS=--model sonnet\n"
        "AGENTS_CHANNELS=plugin:xmpp@xmpp-mcp, server:local\n"
        "XMPP_JID={session}.{host}@agents.example.com\n"
        "XMPP_CHANNEL_ALLOW='*@agents.example.com,*@example.com'\n"
    )
    cfg = ca.load_config(conf)
    assert cfg.root == Path("~/crew").expanduser()
    assert cfg.extra_args == ["--model", "sonnet"]
    assert cfg.channels == ["plugin:xmpp@xmpp-mcp", "server:local"]
    assert cfg.plugins == ["xmpp@xmpp-mcp"]
    assert cfg.session_env == {
        "XMPP_JID": "{session}.{host}@agents.example.com",
        "XMPP_CHANNEL_ALLOW": "*@agents.example.com,*@example.com",
    }


def test_an_agent_is_a_json_and_a_worktree_named_by_its_session(home: Path) -> None:
    root = home / "agents"
    a = _agent(home, "reviewer")
    assert (root / f"{a.sid}.json").exists() and (root / f"{a.sid}.worktree").is_dir()
    (home / "elsewhere").mkdir()
    b = ca.create(_cfg(home), "builder", dir=str(home / "elsewhere"))
    # Not agents: a JSON with no worktree, a stray file, a hidden entry.
    lone = str(uuid.uuid4())
    (root / f"{lone}.json").write_text('{"name": "lone"}')
    (root / "notes.txt").write_text("x")
    (root / ".retired").mkdir()
    agents = {x.name: x for x in ca.list_agents(root)}
    assert set(agents) == {"builder", "reviewer"}
    assert agents["builder"].real == (home / "elsewhere").resolve() and b.worktree.is_symlink()
    with pytest.raises(SystemExit, match="already an agent called"):
        ca.create(_cfg(home), "Reviewer")


def test_new_can_make_a_git_worktree(home: Path) -> None:
    repo = _git_repo(home / "repo")
    a = ca.create(_cfg(home), "sre", repo=str(repo))
    assert str(a.worktree.resolve()) in _worktrees(repo)
    assert subprocess.run(["git", "-C", str(a.worktree), "branch", "--show-current"],
                          capture_output=True, text=True).stdout.strip() == "sre"


def test_new_starts_from_the_remotes_main_not_a_stale_checkout(home: Path, tmp_path: Path) -> None:
    """A checkout's HEAD is whatever a person last had there: one agent once
    started from a main four days old. `new --repo` fetches and branches
    from origin's default branch instead."""
    upstream = _git_repo(tmp_path / "upstream")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(upstream), str(clone)], check=True)
    (upstream / "later.txt").write_text("x")
    subprocess.run(["git", "-C", str(upstream), "add", "."], check=True)
    subprocess.run(["git", "-C", str(upstream), "commit", "-qm", "later"], check=True)
    ca.cmd_new(_cfg(home), argparse.Namespace(name="sre", dir=None, repo=str(clone),
                                              prompt_file=None, model=None))
    a = ca.resolve(_cfg(home), "sre")
    assert (a.worktree / "later.txt").exists()
    upstream_head = subprocess.run(["git", "-C", str(upstream), "rev-parse", "HEAD"],
                                   capture_output=True, text=True).stdout
    assert subprocess.run(["git", "-C", str(a.worktree), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout == upstream_head


def test_new_without_a_remote_uses_head(home: Path) -> None:
    repo = _git_repo(home / "repo")
    assert ca.remote_base(str(repo)) is None
    a = ca.create(_cfg(home), "sre", repo=str(repo), base=ca.remote_base(str(repo)))
    assert subprocess.run(["git", "-C", str(a.worktree), "branch", "--show-current"],
                          capture_output=True, text=True).stdout.strip() == "sre"


# --- what runs ---------------------------------------------------------------------


def test_command_line(home: Path) -> None:
    cfg = _cfg(home, extra_args=["--model", "sonnet"],
               channels=["plugin:xmpp@xmpp-mcp", "plugin:other@market"])
    a = _agent(home, "reviewer", conversation=False)
    fresh = ca.claude_args(a, cfg)
    assert fresh[:5] == ["claude", "--remote-control", "reviewer", "--name", "reviewer"]
    i = fresh.index("--channels")
    assert fresh[i + 1:i + 3] == ["plugin:xmpp@xmpp-mcp", "plugin:other@market"]
    assert json.loads(fresh[fresh.index("--settings") + 1]) == {
        "enabledPlugins": {"xmpp@xmpp-mcp": True, "other@market": True}}
    # A new agent's conversation is created with its ID: the ID is known first.
    assert fresh[fresh.index("--session-id") + 1] == a.sid and "--resume" not in fresh
    assert fresh[-2:] == ["--model", "sonnet"]
    _conversation(a.real, a.sid)
    resumed = ca.claude_args(a, cfg)
    assert resumed[resumed.index("--resume") + 1] == a.sid and "--session-id" not in resumed
    bare = ca.claude_args(a, _cfg(home))
    assert "--channels" not in bare and "--settings" not in bare


def _own(home: Path, data) -> Path:
    path = home / "own.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def _started(home: Path, monkeypatch, agent, cfg) -> tuple[dict, list]:
    """What start() hands Claude Code as --settings, and the alerts it sent."""
    calls, alerts = [], []
    monkeypatch.setattr(ca, "pane", lambda sid: None)
    monkeypatch.setattr(ca, "tmux", lambda *a: calls.append(a) or
                        subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(ca, "send_alert", lambda c, a, event, text: alerts.append((event, text)))
    ca.start(agent, cfg)
    args = next(c for c in calls if c[0] == "new-session")
    assert args.count("--settings") <= 1  # Claude Code reads only the last
    return json.loads(args[args.index("--settings") + 1]) if "--settings" in args else {}, alerts


def test_one_agents_own_rules_reach_it_and_no_other(home: Path, monkeypatch) -> None:
    path = _own(home, {"autoMode": {"environment": ["Trusted repo: x/y"],
                                    "allow": ["$defaults", "Push to x/y"]}})
    a, b = _agent(home, "builder"), _agent(home, "other")
    cfg = _cfg(home, channels=["plugin:xmpp@xmpp-mcp"], agent_settings={a.sid: path})
    plugins = {"enabledPlugins": {"xmpp@xmpp-mcp": True}}
    mine = {**plugins, "autoMode": {"environment": ["$defaults", "Trusted repo: x/y"],
                                    "allow": ["$defaults", "Push to x/y"]}}
    assert _started(home, monkeypatch, a, cfg) == (mine, [])
    assert _started(home, monkeypatch, b, cfg) == (plugins, [])
    # They stay with the session, whatever either agent calls itself.
    a.update(name="renamed")
    b.update(name="builder")
    assert _started(home, monkeypatch, a, cfg) == (mine, [])
    assert _started(home, monkeypatch, b, cfg) == (plugins, [])


@pytest.mark.parametrize("data, why", [
    ({"autoMode": {"allow": ["a"]}, "permissions": {"allow": ["Bash"]}}, "permissions"),
    ({"autoMode": {"allow": ["a"]}, "hooks": {}}, "hooks"),
    ({"autoMode": {"allow": ["a"], "soft_deny": []}}, "autoMode.soft_deny"),
    ({"autoMode": {"allow": "a"}}, "autoMode.allow isn't a list"),
    ({"autoMode": {"environment": ["a", 1]}}, "autoMode.environment isn't a list"),
    ({"autoMode": {"environment": [" "]}}, "autoMode.environment isn't a list"),
    ({"autoMode": ["a"]}, "no autoMode"),
    ([], "no autoMode"),
    ("{", "not valid JSON"),
    ("[" * 200_000, "not valid JSON"),  # nested too deep for the parser
    ({"autoMode": {"allow": ["a" * 4000], "environment": ["b" * 4000]}}, "too long: 80"),
    ({"autoMode": {"allow": ["é" * 1500]}}, "too long: 90"),  # counted as sent: \\u00e9
    (None, "No such file"),
])
def test_a_file_with_anything_else_is_refused_whole(home: Path, monkeypatch, data, why) -> None:
    path = home / "missing.json" if data is None else _own(home, data)
    a = _agent(home, "builder")
    got, alerts = _started(home, monkeypatch, a, _cfg(home, agent_settings={a.sid: path}))
    assert got == {}  # it starts all the same, without them
    [(event, text)] = alerts
    assert event == "settings" and why in text and str(path) in text


def test_agent_settings_in_the_config(home: Path, capsys) -> None:
    one, two, three = (f"aaaa{n}111-0000-4000-8000-000000000001" for n in (1, 2, 3))
    path = home / "config.env"
    path.write_text(f"AGENTS_AGENT_SETTINGS='{one}=/a/b.json, {two}=/c=d.json, bad,"
                    f" builder=/x, aaaa1111=/y, {two[:-1]}=/z, {one}x=/z, {three}=rel.json'\n")
    assert ca.load_config(path).agent_settings == {one: Path("/a/b.json"), two: Path("/c=d.json")}
    said = capsys.readouterr().out
    for left_out in ("'bad'", "'builder=/x'", "'aaaa1111=/y'", f"'{three}=rel.json'"):
        assert left_out in said
    path.write_text(f"AGENTS_AGENT_SETTINGS={one}=/1,{one}=/2,{two}=/3\n")
    assert ca.load_config(path).agent_settings == {two: Path("/3")}
    assert f"{one} is there twice" in capsys.readouterr().out


def test_a_settings_id_no_agent_has_is_logged(home: Path, monkeypatch, capsys) -> None:
    a, gone = _agent(home, "builder"), "aaaa1111-0000-4000-8000-000000000001"
    sup = ca.Supervisor(_cfg(home, agent_settings={a.sid: Path("/a"), gone: Path("/b")}))
    monkeypatch.setattr(sup, "tick", lambda: setattr(sup, "stopping", True))
    sup.run()
    said = capsys.readouterr().out
    assert f"no agent has the ID {gone}" in said and a.sid not in said


def test_resolve_by_name_id_or_prefix(home: Path) -> None:
    a = _agent(home, "Reviewer", sid="aaaa1111-0000-4000-8000-000000000001")
    b = _agent(home, "builder", sid="aaaa2222-0000-4000-8000-000000000002")
    cfg = _cfg(home)
    assert ca.resolve(cfg, "reviewer").sid == a.sid  # names ignore case
    assert ca.resolve(cfg, b.sid).name == "builder"
    assert ca.resolve(cfg, "aaaa2").name == "builder"
    with pytest.raises(SystemExit, match="ambiguous"):
        ca.resolve(cfg, "aaaa")
    with pytest.raises(SystemExit, match="no agent"):
        ca.resolve(cfg, "nobody")


def test_the_json_follows_the_sessions_name(home: Path, monkeypatch) -> None:
    a = _agent(home, "claude-dev")
    live = {"sessionId": a.sid, "name": "claude-dev2"}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    sup = ca.Supervisor(_cfg(home))
    sup._follow(a, ca.Pane(False, 1234, ""))
    assert ca.resolve(_cfg(home), "claude-dev2").sid == a.sid
    # The next start passes the new name, so it is not undone.
    args = ca.claude_args(ca.resolve(_cfg(home), a.sid), _cfg(home))
    assert args[args.index("--name") + 1] == "claude-dev2"
    # Another session's file (a recycled PID) changes nothing.
    live = {"sessionId": str(uuid.uuid4()), "name": "impostor"}
    sup._follow(ca.resolve(_cfg(home), a.sid), ca.Pane(False, 1234, ""))
    assert ca.resolve(_cfg(home), a.sid).name == "claude-dev2"


def test_remote_control_lost_reads_the_last_word() -> None:
    assert not ca.remote_control_lost(None)
    assert not ca.remote_control_lost("all well")
    lost = "● Remote Control disconnected — signed-in claude.ai account changed\n"
    back = "  /remote-control is active · Continue here\n"
    assert ca.remote_control_lost("x\n" + lost)
    assert not ca.remote_control_lost(lost + back)
    assert ca.remote_control_lost(back + lost)


def _record(a, *entries) -> None:
    """Append transcript records to the agent's conversation."""
    f = ca.project_dir(a.real) / f"{a.sid}.jsonl"
    with f.open("a") as out:
        for e in entries:
            out.write(json.dumps(e) + "\n")


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def _rc(content: str, t: float, **kw) -> dict:
    return {"type": "system", "content": content, "timestamp": _iso(t), **kw}


def test_rc_lost_record_trusts_only_this_processs_record(home: Path) -> None:
    a = _agent(home, "reviewer")
    started = time.time() - 100
    since_ms = int(started * 1000)
    assert not ca.rc_lost_record(a.real, a.sid, since_ms)
    _record(a, _rc("Remote Control disconnected — run /remote-control", started - 50))
    assert not ca.rc_lost_record(a.real, a.sid, since_ms)  # the previous process's
    _record(a, _rc("Remote Control disconnected — run /remote-control", started + 10))
    assert ca.rc_lost_record(a.real, a.sid, since_ms)
    _record(a, _rc("/remote-control is active · Continue here", started + 20))
    assert not ca.rc_lost_record(a.real, a.sid, since_ms)
    _record(a, _rc("Remote Control disconnected", started + 30),
            _rc("Remote Control connected", started + 40, subtype="bridge_status"))
    assert not ca.rc_lost_record(a.real, a.sid, since_ms)


def test_a_disconnected_idle_session_gets_remote_control_typed(home: Path, monkeypatch,
                                                              no_tmux) -> None:
    a = _agent(home, "reviewer")
    started = time.time() - 100
    live = {"sessionId": a.sid, "name": "reviewer", "status": "busy",
            "startedAt": int(started * 1000)}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    monkeypatch.setattr(ca, "screen", lambda name: "")
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    _record(a, _rc("Remote Control disconnected — run /remote-control", started + 10))
    sup = ca.Supervisor(_cfg(home))
    typed = ("send-keys", "-t", f"={a.sid}:", "-l", "/remote-control")
    sup._follow(a, ca.Pane(False, 1, ""))
    assert typed not in no_tmux  # busy: it would queue behind the turn
    live["status"] = "idle"
    sup._follow(a, ca.Pane(False, 1, ""))
    assert typed not in no_tmux  # down on one check only
    clock[0] += ca.RC_CONFIRM_S
    sup._follow(a, ca.Pane(False, 1, ""))
    assert no_tmux.count(typed) == 1
    clock[0] += ca.RC_CONFIRM_S
    sup._follow(a, ca.Pane(False, 1, ""))
    assert no_tmux.count(typed) == 1  # not again within RC_RETRY_S
    clock[0] += ca.RC_RETRY_S
    _record(a, _rc("/remote-control is active", started + 20))
    sup._follow(a, ca.Pane(False, 1, ""))
    clock[0] += ca.RC_CONFIRM_S
    sup._follow(a, ca.Pane(False, 1, ""))
    assert no_tmux.count(typed) == 1  # reconnected: nothing to do


def test_remote_control_isnt_typed_while_another_account_is_live(home: Path, monkeypatch,
                                                                no_tmux) -> None:
    """It would carry on as a copy, under an ID the record doesn't have."""
    a = _agent(home, "reviewer")
    a.update(account="aaaaaaaa-1", account_org="org-a")
    started = time.time() - 100
    live = {"sessionId": a.sid, "name": "reviewer", "status": "idle",
            "startedAt": int(started * 1000)}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    monkeypatch.setattr(ca, "screen", lambda name: "")
    account = ["bbbbbbbb-2"]
    monkeypatch.setattr(ca, "live_uuid", lambda: account[0])
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    _record(a, _rc("Remote Control disconnected — account changed", started + 10))
    sup = ca.Supervisor(_cfg(home, alert_cmd="true", host="host1"))
    for _ in range(4):
        sup._follow(a, ca.Pane(False, 1, ""))
        clock[0] += ca.RC_CONFIRM_S
    typed = ("send-keys", "-t", f"={a.sid}:", "-l", "/remote-control")
    assert typed not in no_tmux
    assert alerts.sent == [("account-moved", "reviewer on host1 runs under an unsaved account "
                            "(aaaaaaaa), and the live account is now an unsaved account "
                            "(bbbbbbbb); its Remote Control is down and stays down until "
                            "`claude-agents auth NAME` moves it")]
    account[0] = "aaaaaaaa-1"                # its own again: reconnected as usual
    sup._follow(a, ca.Pane(False, 1, ""))
    assert no_tmux.count(typed) == 1


def test_remote_control_that_never_came_up_is_typed(home: Path, monkeypatch, no_tmux) -> None:
    """An account dialog answered by hand leaves Remote Control unstarted,
    with no "disconnected" record: after RC_START_S it counts as down."""
    a = _agent(home, "reviewer")
    started = time.time() - 60
    live = {"sessionId": a.sid, "name": "reviewer", "status": "idle",
            "startedAt": int(started * 1000)}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    monkeypatch.setattr(ca, "screen", lambda name: "")
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    _record(a, _rc("/remote-control is active", started - 3600))  # the previous process's
    sup = ca.Supervisor(_cfg(home))
    typed = ("send-keys", "-t", f"={a.sid}:", "-l", "/remote-control")
    for _ in range(2):
        sup._follow(a, ca.Pane(False, 1, ""))
        clock[0] += ca.RC_CONFIRM_S
    assert typed not in no_tmux  # too soon: it may still be starting
    live["startedAt"] = int((time.time() - ca.RC_START_S - 5) * 1000)
    for _ in range(2):
        sup._follow(a, ca.Pane(False, 1, ""))
        clock[0] += ca.RC_CONFIRM_S
    assert no_tmux.count(typed) == 1


def test_remote_control_up_in_this_process_is_left_alone(home: Path, monkeypatch,
                                                        no_tmux) -> None:
    a = _agent(home, "reviewer")
    started = time.time() - ca.RC_START_S - 60
    live = {"sessionId": a.sid, "name": "reviewer", "status": "idle",
            "startedAt": int(started * 1000)}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    monkeypatch.setattr(ca, "screen", lambda name: "")
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    _record(a, _rc("/remote-control is active", started + 5))
    sup = ca.Supervisor(_cfg(home))
    for _ in range(3):
        sup._follow(a, ca.Pane(False, 1, ""))
        clock[0] += ca.RC_CONFIRM_S
    assert not any(c[:1] == ("send-keys",) for c in no_tmux)


def test_remote_control_is_never_typed_into_a_dialog(home: Path, monkeypatch, no_tmux) -> None:
    a = _agent(home, "reviewer")
    started = time.time() - 100
    live = {"sessionId": a.sid, "name": "reviewer", "status": "idle",
            "startedAt": int(started * 1000)}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    monkeypatch.setattr(ca, "waiting_prompt", lambda text: "Do you want to proceed?")
    monkeypatch.setattr(ca, "screen", lambda name: "")
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    _record(a, _rc("Remote Control disconnected", started + 10))
    sup = ca.Supervisor(_cfg(home))
    for _ in range(3):
        sup._follow(a, ca.Pane(False, 1, ""))
        clock[0] += ca.RC_CONFIRM_S
    assert not any(c[:1] == ("send-keys",) for c in no_tmux)


def test_unanswered_since_reads_the_queue_at_the_end(home: Path) -> None:
    a = _agent(home, "reviewer")
    now = time.time()
    assert ca.unanswered_since(a.real, a.sid) is None
    q = {"type": "queue-operation", "operation": "enqueue"}
    _record(a, {**q, "timestamp": _iso(now - 2000)}, {"type": "user"},
            {**q, "timestamp": _iso(now - 1000)}, {**q, "timestamp": _iso(now - 500)})
    assert abs(ca.unanswered_since(a.real, a.sid) - (now - 1000)) < 2
    _record(a, {"type": "queue-operation", "operation": "dequeue"})
    assert ca.unanswered_since(a.real, a.sid) is None


def test_one_alert_when_an_idle_agent_stops_reading(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    since = [None]
    monkeypatch.setattr(ca, "unanswered_since", lambda real, sid: since[0])
    sup._unanswered(agent, True)
    since[0] = time.time() - ca.NOT_ANSWERING_S - 60
    sup._unanswered(agent, False)  # busy: it reads its queue after the turn
    sup._unanswered(agent, True)
    sup._unanswered(agent, True)
    since[0] = None
    sup._unanswered(agent, True)
    assert [e for e, *_ in alerts.sent] == ["not-answering", "answering"]


def test_last_write_is_the_newest_of_the_transcript_and_its_subagents(home: Path) -> None:
    a = _agent(home, "reviewer")
    base = ca.project_dir(a.real)
    (base / f"{a.sid}.jsonl").unlink()
    assert ca.last_write(a.real, a.sid) is None
    (base / f"{a.sid}.jsonl").write_text("{}\n")
    os.utime(base / f"{a.sid}.jsonl", (1000, 1000))
    assert ca.last_write(a.real, a.sid) == 1000
    sub = base / a.sid / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-1.jsonl").write_text("{}\n")
    os.utime(sub / "agent-1.jsonl", (5000, 5000))
    assert ca.last_write(a.real, a.sid) == 5000


def test_one_alert_when_a_busy_agent_goes_quiet(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    now = time.time()
    wrote = [now]
    monkeypatch.setattr(ca, "last_write", lambda real, sid: wrote[0])
    started = (now - ca.QUIET_BUSY_S - 60) * 1000
    sup._quiet(agent, True, started)
    assert alerts.sent == []  # busy past the wait, but still writing
    wrote[0] = now - ca.QUIET_SILENT_S - 60
    sup._quiet(agent, True, now * 1000)  # a later statusUpdatedAt moves nothing
    sup._quiet(agent, True, now * 1000)
    assert [e for e, _ in alerts.sent] == ["quiet"]
    assert alerts.sent[0][1].startswith("Builder on host1 has been busy for 12")
    assert "writing nothing for 31 min" in alerts.sent[0][1]
    wrote[0] = time.time()
    sup._quiet(agent, True)
    assert alerts.sent[-1] == ("active", "Builder on host1 is writing again")


def test_a_short_quiet_turn_or_a_finished_one_is_no_news(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    now = time.time()
    monkeypatch.setattr(ca, "last_write", lambda real, sid: now - 3 * ca.QUIET_SILENT_S)
    sup._quiet(agent, True, (now - ca.QUIET_BUSY_S + 600) * 1000)  # a build, not yet 2 h
    sup._quiet(agent, False)
    sup._quiet(agent, True, now * 1000)  # a new turn starts the count again
    assert alerts.sent == []


def test_long_busy_while_writing_is_no_news(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    now = time.time()
    monkeypatch.setattr(ca, "last_write", lambda real, sid: time.time())
    sup._quiet(agent, True, (now - 8 * ca.QUIET_BUSY_S) * 1000)  # a queue worked through
    sup._quiet(agent, True)
    assert alerts.sent == []


def test_a_quiet_agent_that_stops_clears_as_no_longer_busy(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    monkeypatch.setattr(ca, "last_write", lambda real, sid: None)
    sup._quiet(agent, True, (time.time() - ca.QUIET_BUSY_S - 60) * 1000)
    sup._quiet(agent, False)
    assert alerts.sent[-1] == ("active", "Builder on host1 is no longer busy")


def test_a_failed_quiet_alert_is_sent_again(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch, ok=False)
    monkeypatch.setattr(ca, "last_write", lambda real, sid: None)
    sup._quiet(agent, True, (time.time() - ca.QUIET_BUSY_S - 60) * 1000)
    sup._quiet(agent, True)
    assert [e for e, _ in alerts.sent] == ["quiet", "quiet"]


def test_a_start_forgets_the_previous_processs_screen(home: Path, monkeypatch,
                                                       no_tmux) -> None:
    a = _agent(home, "reviewer")
    monkeypatch.setattr(ca, "tmux", lambda *args: no_tmux.append(args)
                        or subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(ca, "pane", lambda name: ca.Pane(True, 1, ""))
    ca.start(a, _cfg(home))
    assert ("clear-history", "-t", f"={a.sid}:") in no_tmux


def test_rename_while_stopped_waits_for_the_next_start(home: Path) -> None:
    a = _agent(home, "old")
    _conversation(a.real, a.sid, titles=("old",))
    ca.cmd_rename(_cfg(home), _args(agent="old", name="new"))
    args = ca.claude_args(ca.resolve(_cfg(home), a.sid), _cfg(home))
    assert args[args.index("--name") + 1] == "new"




def test_rename_while_running_types_rename_into_the_session(home: Path, monkeypatch,
                                                             no_tmux) -> None:
    a = _agent(home, "old")
    monkeypatch.setattr(ca, "pane", lambda name: ca.Pane(False, 1234, ""))
    ca.cmd_rename(_cfg(home), _args(agent="old", name="new"))
    assert ("send-keys", "-t", f"={a.sid}:", "-l", "/rename new") in no_tmux
    assert ca.resolve(_cfg(home), a.sid).name == "old"  # until the session confirms it


def test_stop_and_start_are_kept_in_the_json(home: Path) -> None:
    a = _agent(home, "reviewer")
    ca.cmd_stop(_cfg(home), _args(agent="reviewer"))
    assert ca.resolve(_cfg(home), a.sid).meta.get("stopped") is True
    ca.cmd_start(_cfg(home), _args(agent="reviewer"))
    assert "stopped" not in ca.resolve(_cfg(home), a.sid).meta


# --- forks -------------------------------------------------------------------------


def test_fork_starts_from_a_copy_of_the_parents_conversation(home: Path) -> None:
    parent = _agent(home, "parent")
    side = ca.project_dir(parent.real) / parent.sid / "subagents"
    side.mkdir(parents=True)
    (side / "a.jsonl").write_text("{}\n")
    ca.cmd_fork(_cfg(home), _args(agent="parent", name="child", dir=None))
    child = ca.resolve(_cfg(home), "child")
    assert child.sid != parent.sid and child.meta["fork_from"] == parent.sid
    copied = ca.project_dir(child.real)
    assert (copied / f"{parent.sid}.jsonl").exists()
    assert (copied / parent.sid / "subagents" / "a.jsonl").exists()
    args = ca.claude_args(child, _cfg(home))
    assert args[args.index("--resume") + 1] == parent.sid and "--fork-session" in args
    assert args[args.index("--session-id") + 1] == child.sid  # its own, known ID
    assert args[args.index("--name") + 1] == "child"
    # Once its own conversation exists, it is resumed like any other.
    _conversation(child.real, child.sid)
    assert "--fork-session" not in ca.claude_args(child, _cfg(home))


def test_fork_of_a_git_worktree_is_a_new_worktree(home: Path) -> None:
    repo = _git_repo(home / "repo")
    parent = ca.create(_cfg(home), "parent", repo=str(repo))
    _conversation(parent.real, parent.sid)
    ca.cmd_fork(_cfg(home), _args(agent="parent", name="child", dir=None))
    child = ca.resolve(_cfg(home), "child")
    assert str(child.worktree.resolve()) in _worktrees(repo)


def test_fork_refuses_a_parent_with_no_conversation(home: Path) -> None:
    _agent(home, "parent", conversation=False)
    with pytest.raises(SystemExit, match="no conversation to fork"):
        ca.cmd_fork(_cfg(home), _args(agent="parent", name="child", dir=None))
    assert [a.name for a in ca.list_agents(home / "agents")] == ["parent"]


# --- retire / revive ---------------------------------------------------------------


def test_retire_and_revive_keep_files_and_conversation(home: Path) -> None:
    a = _agent(home, "reviewer")
    (a.worktree / "work.txt").write_text("uncommitted")
    (home / "elsewhere").mkdir()
    b = ca.create(_cfg(home), "builder", dir=str(home / "elsewhere"))
    cfg = _cfg(home)
    for name in ("reviewer", "builder"):
        ca.cmd_retire(cfg, _args(agent=name))
    assert ca.list_agents(home / "agents") == []
    assert (home / "agents" / ".retired" / f"{a.sid}.worktree" / "work.txt").exists()
    assert (home / "elsewhere").is_dir()  # a symlink's target is never touched
    for name in ("reviewer", b.sid[:6]):
        ca.cmd_revive(cfg, _args(agent=name))
    agents = {x.name: x for x in ca.list_agents(home / "agents")}
    assert set(agents) == {"builder", "reviewer"}
    back = agents["reviewer"]
    assert ca.has_transcript(back.real, back.sid)  # found again at the same path
    assert "stopped" not in back.meta


def test_retire_moves_a_git_worktree_with_git(home: Path) -> None:
    repo = _git_repo(home / "repo")
    a = ca.create(_cfg(home), "wt", repo=str(repo))
    ca.cmd_retire(_cfg(home), _args(agent="wt"))
    assert str((home / "agents" / ".retired" / f"{a.sid}.worktree").resolve()) in _worktrees(repo)
    ca.cmd_revive(_cfg(home), _args(agent="wt"))
    assert str(a.worktree.resolve()) in _worktrees(repo)


# --- converting the old layout -----------------------------------------------------


def test_the_old_layout_converts_itself(home: Path) -> None:
    root = home / "agents"
    repo = _git_repo(home / "repo")
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(root / "claude-dev")],
                   check=True)
    (root / "claude-dev" / "work.txt").write_text("keep me")
    sid = str(uuid.uuid4())
    # Renamed in its session since: the conversation's latest title is its name.
    _conversation(root / "claude-dev", sid, titles=("claude-dev", "claude-dev2"))
    state = home / "state" / "agents"
    state.mkdir(parents=True)
    (state / "claude-dev.json").write_text(json.dumps({"session": sid, "named": True}))
    (home / "elsewhere").mkdir()
    (root / "linked").symlink_to(home / "elsewhere")
    linked_sid = str(uuid.uuid4())
    _conversation(home / "elsewhere", linked_sid)

    ca.Supervisor(_cfg(home)).tick()

    agents = {a.name: a for a in ca.list_agents(root)}
    assert set(agents) == {"claude-dev2", "linked"}
    dev = agents["claude-dev2"]
    assert dev.sid == sid and (dev.worktree / "work.txt").read_text() == "keep me"
    assert ca.has_transcript(dev.real, sid)  # the conversation came along
    assert str(dev.real) in _worktrees(repo)
    assert not (root / "claude-dev").exists() and not (state / "claude-dev.json").exists()
    assert agents["linked"].sid == linked_sid and agents["linked"].worktree.is_symlink()


# --- adopt -------------------------------------------------------------------------


def _session_file(pid: int, session: str, cwd: Path, name: str | None = None) -> None:
    d = ca.claude_home() / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{pid}.json").write_text(json.dumps(
        {"pid": pid, "sessionId": session, "cwd": str(cwd), "name": name}))


def _adopt_args(session=None, dir=None, name=None, move=False, dry_run=False):
    return _args(session=session, dir=dir, name=name, move=move, grace=0.0, wait=0.0,
                 dry_run=dry_run)


def test_find_session_live_then_from_its_records(home: Path) -> None:
    work = home / "work"
    work.mkdir()
    _conversation(work, "s1")
    proc = subprocess.Popen(["sleep", "30"])
    try:
        _session_file(proc.pid, "s1", work)
        assert ca.find_session("s1") == ([proc.pid], work)
    finally:
        proc.kill()
        proc.wait()
    assert ca.find_session("s1") == ([], work)
    assert ca.find_session("nope") == ([], None)


def test_adopt_by_symlink_stops_the_old_process_and_takes_its_name(home: Path) -> None:
    work = home / "work"
    work.mkdir()
    sid = str(uuid.uuid4())
    _conversation(work, sid)
    proc = subprocess.Popen(["sleep", "30"])
    _session_file(proc.pid, sid, work, name="Reviewer")
    ca.cmd_adopt(_cfg(home), _adopt_args(session=sid))
    assert proc.wait(timeout=5) is not None  # stopped
    a = ca.resolve(_cfg(home), sid)
    assert a.name == "Reviewer" and a.worktree.is_symlink() and a.real == work.resolve()
    assert a.meta["adopted_from"] == str(work.resolve())
    assert "--resume" in ca.claude_args(a, _cfg(home))


def test_adopt_move_relocates_a_locked_worktree_and_its_conversation(home: Path) -> None:
    repo = _git_repo(home / "repo")
    wt = repo / ".claude" / "worktrees" / "bridge-cse_X"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--lock", str(wt)], check=True)
    (wt / "uncommitted.txt").write_text("keep me")
    sid = str(uuid.uuid4())
    _conversation(wt, sid)
    ca.cmd_adopt(_cfg(home), _adopt_args(dir=str(wt), name="sre", move=True))
    a = ca.resolve(_cfg(home), "sre")
    assert a.sid == sid and not a.worktree.is_symlink()
    assert (a.worktree / "uncommitted.txt").read_text() == "keep me"
    assert str(a.real) in _worktrees(repo) and str(wt) not in _worktrees(repo)
    assert ca.has_transcript(a.real, sid)


def test_adopt_refuses_a_main_checkout_move_before_stopping_anything(home: Path) -> None:
    repo = _git_repo(home / "repo")
    sid = str(uuid.uuid4())
    _conversation(repo, sid)
    proc = subprocess.Popen(["sleep", "30"])
    try:
        _session_file(proc.pid, sid, repo)
        with pytest.raises(SystemExit, match="main checkout"):
            ca.cmd_adopt(_cfg(home), _adopt_args(session=sid, name="x", move=True))
        assert proc.poll() is None  # still running
        assert ca.list_agents(home / "agents") == []
    finally:
        proc.kill()
        proc.wait()


def test_adopt_dry_run_changes_nothing(home: Path) -> None:
    work = home / "work"
    work.mkdir()
    sid = str(uuid.uuid4())
    _conversation(work, sid)
    proc = subprocess.Popen(["sleep", "30"])
    try:
        _session_file(proc.pid, sid, work)
        ca.cmd_adopt(_cfg(home), _adopt_args(session=sid, name="x", dry_run=True))
        assert proc.poll() is None and ca.list_agents(home / "agents") == []
    finally:
        proc.kill()
        proc.wait()


def test_a_failed_move_is_rolled_back_and_the_worktree_relocked(home: Path) -> None:
    repo = _git_repo(home / "repo")
    wt = repo / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--lock", str(wt)], check=True)
    sid = str(uuid.uuid4())
    _conversation(wt, sid)
    root = home / "agents"
    root.chmod(0o555)  # passes the checks; git's move into it then fails
    try:
        with pytest.raises(SystemExit, match="Nothing was adopted"):
            ca.cmd_adopt(_cfg(home), _adopt_args(dir=str(wt), name="sre", move=True))
    finally:
        root.chmod(0o755)
    assert ca.list_agents(root) == []
    assert wt.is_dir() and ca.has_transcript(wt, sid)
    assert ca._is_locked(str(repo), wt)


def test_the_claude_ai_link_comes_from_the_conversation(home: Path) -> None:
    a = _agent(home, "reviewer")
    assert ca.remote_link(a.real, a.sid) is None
    with (ca.project_dir(a.real) / f"{a.sid}.jsonl").open("a") as f:
        for bridge in ("cse_OLD", "cse_01J8zb"):
            f.write(json.dumps({"type": "bridge-session", "bridgeSessionId": bridge}) + "\n")
    assert ca.remote_link(a.real, a.sid) == "https://claude.ai/code/session_01J8zb"


# --- the incident: a leftover old-layout directory must never touch a live agent ------


def test_a_leftover_old_directory_never_touches_the_live_conversation(home: Path) -> None:
    """A directory reappearing at an agent's old path (Docker recreating a bind
    mount did it) once made the supervisor copy the stale conversation there
    over the agent's live one, every tick."""
    root = home / "agents"
    live = _agent(home, "claude-dev")
    live_file = ca.project_dir(live.real) / f"{live.sid}.jsonl"
    live_file.write_text('{"said": "everything since"}\n')
    old = root / "claude-dev"
    (old / "tests").mkdir(parents=True)
    _conversation(old, live.sid, age=3600)  # the stale copy under the old path

    sup = ca.Supervisor(_cfg(home))
    sup.tick()
    sup.tick()

    assert live_file.read_text() == '{"said": "everything since"}\n'
    assert (old / "tests").is_dir()  # left alone, not moved or merged
    assert [a.sid for a in ca.list_agents(root)] == [live.sid]
    assert sup.reported == {"claude-dev"}  # reported, once


def test_an_empty_directory_is_not_turned_into_an_agent(home: Path) -> None:
    (home / "agents" / "scratch").mkdir()
    ca.Supervisor(_cfg(home)).tick()
    assert ca.list_agents(home / "agents") == []
    assert (home / "agents" / "scratch").is_dir()


def test_copying_never_overwrites_a_newer_conversation(home: Path) -> None:
    a, b = home / "a", home / "b"
    a.mkdir(), b.mkdir()
    _conversation(a, "s", age=100)
    newer = _conversation(b, "s")
    newer.write_text("newer\n")
    ca._copy_conversation("s", a, b)  # kept: the destination is newer
    assert newer.read_text() == "newer\n"
    os.utime(newer, (time.time() - 1000, time.time() - 1000))
    with pytest.raises(RuntimeError, match="not overwriting"):
        ca._copy_conversation("s", a, b)  # older, but not ours to replace
    ca._copy_conversation("s", a, b, replace_older=True)
    assert newer.read_text() != "newer\n"


# --- waiting at a prompt ------------------------------------------------------------

# What a stuck agent's terminal looked like: auto mode's confirmation after
# repeated classifier blocks, which Remote Control did not show in the app.
STUCK = """\
● That attempt was denied too, so I'll hold off.
  Ran 1 shell command
❯ You seem to have become stuck.
──────────────────────────────────────────────────────────────────────────
 Bash command
   │ cd /home/claude/wt/fix-12 && git fetch -q origin && gh issue view 12
   │ --json state -q .state; echo done
   Confirm #13 merged and #12 closed
 │ Auto mode classifier requires confirmation for this command.
 │ 4 consecutive actions were blocked. Please review the transcript before continuing.
 │
 │ Latest blocked action: [Shared Scratch Sweep]
 Do you want to proceed?
 ❯ 1. Yes
   2. No
 Esc to cancel · Tab to amend
"""

IDLE = """\
● Done. Nothing else is waiting.
──────────────────────────────────────────────────────────────────────────
❯ 
──────────────────────────────────────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle)
"""


def test_a_dialog_is_recognised_and_summarised() -> None:
    what = ca.waiting_prompt(STUCK)
    assert what.startswith("Bash command cd /home/claude/wt/fix-12 && git fetch")
    assert "[Shared Scratch Sweep]" in what and "Do you want to proceed?" in what
    assert "1. Yes" not in what and "Esc to cancel" not in what
    assert "You seem to have become stuck" not in what  # above the dialog


@pytest.mark.parametrize("text", [IDLE, "", None,
                                  # a list that isn't a dialog: no footer
                                  "Pick one:\n ❯ 1. first\n   2. second\n"])
def test_no_dialog_no_prompt(text) -> None:
    assert ca.waiting_prompt(text) is None


def test_the_workspace_trust_dialog_counts_too() -> None:
    trust = ("──────────────\n Accessing workspace:\n /home/claude/agents\n"
             " ❯ 1. Yes, I trust this folder\n   2. No, exit\n"
             " Enter to confirm · Esc to cancel\n")
    assert ca.waiting_prompt(trust) == "Accessing workspace: /home/claude/agents"


class _Alerts:
    def __init__(self, ok: bool = True) -> None:
        self.sent: list[tuple[str, str]] = []
        self.ok = ok

    def __call__(self, cfg, agent, event, text):
        self.sent.append((event, text))
        return self.ok


def _watcher(home: Path, monkeypatch, ok: bool = True):
    alerts = _Alerts(ok)
    monkeypatch.setattr(ca, "send_alert", alerts)
    cfg = _cfg(home, alert_cmd="true", alert_after=60, host="host1")
    agent = ca.create(cfg, "Builder")
    return ca.Supervisor(cfg), agent, alerts


def test_one_alert_after_the_delay_and_one_when_it_clears(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    what = ca.waiting_prompt(STUCK)
    sup._watch(agent, what, now=1000)
    sup._watch(agent, what, now=1059)
    assert alerts.sent == []  # a prompt someone is about to answer is no news
    sup._watch(agent, what, now=1061)
    sup._watch(agent, what, now=2000)
    assert [e for e, _ in alerts.sent] == ["waiting"]  # once, not every poll
    event, text = alerts.sent[0]
    assert text.startswith("Builder on host1 has been waiting at a prompt for 1 min: Bash")
    assert "claude-agents attach Builder" in text
    sup._watch(agent, None, now=2100)
    assert alerts.sent[-1][0] == "cleared" and "after 18 min" in alerts.sent[-1][1]
    sup._watch(agent, None, now=2200)
    assert len(alerts.sent) == 2


def test_a_prompt_answered_quickly_says_nothing(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    sup._watch(agent, "Bash command ls", now=0)
    sup._watch(agent, None, now=30)
    assert alerts.sent == [] and not sup.waiting


def test_a_different_dialog_is_a_new_wait(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    sup._watch(agent, "Bash command one", now=0)
    sup._watch(agent, "Bash command one", now=61)
    sup._watch(agent, "Bash command two", now=62)  # the first was answered
    assert [e for e, _ in alerts.sent] == ["waiting", "cleared"]
    sup._watch(agent, "Bash command two", now=100)
    assert len(alerts.sent) == 2  # the new one has only waited 38 s
    sup._watch(agent, "Bash command two", now=123)
    assert alerts.sent[-1][0] == "waiting" and "two" in alerts.sent[-1][1]


def test_a_failed_alert_is_retried_later_not_every_poll(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch, ok=False)
    for t in (0, 61, 66, 71):
        sup._watch(agent, "Bash command x", now=t)
    assert len(alerts.sent) == 1
    alerts.ok = True
    sup._watch(agent, "Bash command x", now=361)
    assert len(alerts.sent) == 2 and sup.waiting[agent.sid].alerted


def test_the_alert_command_gets_the_text_and_the_facts(home: Path) -> None:
    out = home / "alert.txt"
    cfg = _cfg(home, alert_cmd=f'{{ echo "$ALERT_EVENT $ALERT_AGENT $ALERT_HOST"; cat; }} > {out}',
               host="host1")
    agent = ca.create(cfg, "Builder")
    assert ca.send_alert(cfg, agent, "waiting", "the text")
    assert out.read_text() == "waiting Builder host1\nthe text"
    assert not ca.send_alert(_cfg(home, alert_cmd="exit 3"), agent, "waiting", "x")


def test_no_alert_command_no_watching(home: Path, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(ca, "screen", lambda name: calls.append(name) or STUCK)
    cfg = _cfg(home)
    ca.create(cfg, "Builder")
    ca.Supervisor(cfg).tick()
    assert calls == []


def test_config_reads_the_alert_settings(tmp_path: Path) -> None:
    conf = tmp_path / "config.env"
    conf.write_text("AGENTS_ALERT_CMD=curl -s x\nAGENTS_ALERT_AFTER=90\nAGENTS_HOST=h2\n")
    cfg = ca.load_config(conf)
    assert (cfg.alert_cmd, cfg.alert_after, cfg.host) == ("curl -s x", 90.0, "h2")
    assert "AGENTS_ALERT_CMD" not in cfg.session_env


# --- tmux windows named after their agents ------------------------------------


def test_the_tmux_window_follows_the_agents_name(home: Path, monkeypatch, no_tmux) -> None:
    """Sessions stay keyed by session ID; the window shows the name, so C-b s
    and C-b w list agents by name."""
    monkeypatch.setattr(ca, "tmux", lambda *args: no_tmux.append(args)
                        or subprocess.CompletedProcess(args, 0, "", ""))
    a = _agent(home, "Builder")
    live = {"sessionId": a.sid, "name": "Builder"}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    sup = ca.Supervisor(_cfg(home))
    renames = lambda: [c for c in no_tmux if c[0] == "rename-window"]  # noqa: E731
    sup._follow(a, ca.Pane(False, 1, ""))
    sup._follow(a, ca.Pane(False, 1, ""))
    assert renames() == [("rename-window", "-t", f"={a.sid}:", "Builder")]  # once, not per poll
    live = {"sessionId": a.sid, "name": "Architect"}
    sup._follow(ca.resolve(_cfg(home), a.sid), ca.Pane(False, 1, ""))
    assert renames()[-1] == ("rename-window", "-t", f"={a.sid}:", "Architect")


def test_a_new_tmux_session_is_named_by_id_with_the_window_named_by_agent(
        home: Path, monkeypatch, no_tmux) -> None:
    a = _agent(home, "Builder")
    monkeypatch.setattr(ca, "pane", lambda name: None)
    monkeypatch.setattr(ca, "tmux", lambda *args: no_tmux.append(args)
                        or subprocess.CompletedProcess(args, 0, "", ""))
    ca.start(a, _cfg(home))
    new = next(c for c in no_tmux if c[0] == "new-session")
    assert new[new.index("-s") + 1] == a.sid and new[new.index("-n") + 1] == "Builder"


def test_programs_cannot_rename_the_windows(home: Path) -> None:
    ca.write_tmux_conf()
    conf = (ca.state_dir() / "tmux.conf").read_text()
    assert "automatic-rename off" in conf and "allow-rename off" in conf
    assert "bind-key s choose-tree" in conf and "#{W:#{window_name}}" in conf


# --- stopping without leaving a fork; reporting forks ---------------------------


def test_stop_sends_sigterm_not_ctrl_c(home: Path, monkeypatch, no_tmux) -> None:
    """Ctrl-C twice with a background task running offers "move to background
    and exit", which forks the agent; SIGTERM exits and leaves no fork."""
    killed = []
    monkeypatch.setattr(ca, "pane", lambda n: ca.Pane(False, 4242, "") if not killed else None)
    monkeypatch.setattr(ca.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    ca.stop("sess-1", wait=1)
    assert killed == [(4242, ca.signal.SIGTERM)]
    assert not any(c[0] == "send-keys" for c in no_tmux)
    assert ("kill-session", "-t", "=sess-1") in no_tmux


def _bg_session_file(home: Path, pid: int, **d) -> None:
    f = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "sessions" / f"{pid}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"pid": pid, **d}))


def test_a_background_fork_of_an_agent_is_reported_once(home: Path, monkeypatch) -> None:
    a = _agent(home, "Builder")
    me = os.getpid()  # a live pid to stand for the fork
    _bg_session_file(home, me, kind="bg", sessionId="fork-1", cwd=str(a.real / "sub"))
    _bg_session_file(home, me + 1, kind="interactive", sessionId=a.sid, cwd=str(a.real))
    assert [(x.name, pid, sid) for x, pid, sid in ca.background_forks([a])] == [
        ("Builder", me, "fork-1")]
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    sup = ca.Supervisor(_cfg(home, alert_cmd="true", host="host1"))
    sup._report_forks([a])
    sup._report_forks([a])
    assert len(alerts.sent) == 1
    event, text = alerts.sent[0]
    assert event == "fork" and "fork-1" in text and f"kill {me}" in text


def test_forks_elsewhere_or_dead_are_not_reported(home: Path) -> None:
    a = _agent(home, "Builder")
    _bg_session_file(home, os.getpid(), kind="bg", sessionId="other", cwd="/somewhere/else")
    _bg_session_file(home, 999_999_999, kind="bg", sessionId="dead", cwd=str(a.real))
    _bg_session_file(home, 0, kind="bg", sessionId="bad-pid", cwd=str(a.real))
    assert ca.background_forks([a]) == []


def test_a_new_agent_can_be_given_an_opening_prompt(home: Path, monkeypatch, tmp_path: Path) -> None:
    prompt = tmp_path / "PROMPT.md"
    prompt.write_text("# Hello\nYour name is Builder.\n")
    ca.cmd_new(_cfg(home), argparse.Namespace(name="Builder", dir=None, repo=None,
                                              prompt_file=str(prompt), model=None))
    a = ca.resolve(_cfg(home), "Builder")
    args = ca.claude_args(a, _cfg(home))
    assert args[-1] == "# Hello\nYour name is Builder." and "--session-id" in args
    # Once the conversation exists: resumed, and the prompt is never sent again.
    _conversation(a.real, a.sid)
    monkeypatch.setattr(ca, "live_session", lambda pid: {"sessionId": a.sid, "name": "Builder"})
    ca.Supervisor(_cfg(home))._follow(a, ca.Pane(False, 1, ""))
    a = ca.resolve(_cfg(home), "Builder")
    assert "first_prompt" not in a.meta
    assert ca.claude_args(a, _cfg(home))[-2:] == ["--resume", a.sid]


def test_an_agent_can_have_its_own_model(home: Path) -> None:
    """Per agent, after the host's AGENTS_CLAUDE_ARGS, so it wins; and on
    every start, resumed or new."""
    ca.cmd_new(_cfg(home), argparse.Namespace(name="Researcher", dir=None, repo=None,
                                              prompt_file=None, model="claude-opus-5-5"))
    a = ca.resolve(_cfg(home), "Researcher")
    assert a.meta["model"] == "claude-opus-5-5"
    args = ca.claude_args(a, _cfg(home, extra_args=["--model", "sonnet"]))
    assert args[-2:] == ["--model", "claude-opus-5-5"]
    _conversation(a.real, a.sid)
    assert ca.claude_args(a, _cfg(home))[-2:] == ["--model", "claude-opus-5-5"]
    ca.cmd_new(_cfg(home), argparse.Namespace(name="Plain", dir=None, repo=None,
                                              prompt_file=None, model=None))
    assert "--model" not in ca.claude_args(ca.resolve(_cfg(home), "Plain"), _cfg(home))


def test_an_agent_can_have_its_own_environment(home: Path) -> None:
    """"env" in its JSON over the host's: another agent keeps the host's,
    and nothing in it can reach the supervisor's own AGENTS_* settings."""
    cfg = _cfg(home)
    cfg.session_env = {"XMPP_AUTO_JOIN": "everyone@conference.example", "X": "1"}
    other = _agent(home, "builder")
    a = _agent(home, "loner")
    a.update(env={"XMPP_AUTO_JOIN": "loner@conference.example", "Y": "2",
                  "AGENTS_ROOT": "/elsewhere", "BAD": 3})
    a = ca.resolve(cfg, "loner")
    assert ca.agent_env(a, cfg) == {"XMPP_AUTO_JOIN": "loner@conference.example",
                                    "X": "1", "Y": "2"}
    assert ca.agent_env(other, cfg) == cfg.session_env
    a.update(env={"XMPP_AUTO_JOIN": ""})
    assert ca.agent_env(ca.resolve(cfg, "loner"), cfg)["XMPP_AUTO_JOIN"] == ""
    a.update(env="not a mapping")
    assert ca.agent_env(ca.resolve(cfg, "loner"), cfg) == cfg.session_env


# --- the memory cap -----------------------------------------------------------------


def test_config_reads_the_memory_cap(tmp_path: Path) -> None:
    conf = tmp_path / "config.env"
    conf.write_text("AGENTS_MEMORY_MAX=12G\n")
    cfg = ca.load_config(conf)
    assert cfg.memory_max == "12G" and "AGENTS_MEMORY_MAX" not in cfg.session_env
    assert ca.load_config(tmp_path / "absent.env").memory_max == ""


def test_an_agent_runs_in_a_capped_scope_only_when_the_probe_passed(home: Path) -> None:
    a = _agent(home, "builder")
    assert ca.memory_args(a, _cfg(home)) == []
    assert ca.memory_args(a, _cfg(home, memory_max="12G")) == []  # not probed
    prefix = ca.memory_args(a, _cfg(home, memory_max="12G", memory_capped=True))
    assert prefix[:3] == ["systemd-run", "--user", "--scope"]
    assert "MemoryMax=12G" in prefix and "MemorySwapMax=0" in prefix
    # Only the process that ran out dies, not the agent's whole scope.
    assert prefix[prefix.index("OOMPolicy=continue") - 1] == "-p"
    assert prefix[-1] == "--"


def test_start_runs_claude_inside_the_scope(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a = _agent(home, "builder")
    calls = []
    monkeypatch.setattr(ca, "tmux", lambda *args: calls.append(args)
                        or subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(ca, "pane", lambda name: None)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    ca.start(a, _cfg(home, memory_max="8G", memory_capped=True))
    (args,) = [c for c in calls if c[0] == "new-session"]
    command = list(args[args.index("--") + 1:])
    assert command[0] == "claude" and "MemoryMax=8G" in args
    assert args.index("systemd-run") < args.index("--")
    assert f"XDG_RUNTIME_DIR=/run/user/{os.getuid()}" in args


def test_a_failed_probe_runs_agents_uncapped(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def no_bus(*a, **kw):
        return subprocess.CompletedProcess(a, 1, "", "Failed to connect to bus")
    monkeypatch.setattr(ca.subprocess, "run", no_bus)
    assert ca.probe_memory_cap(ca.Config(root=Path("/x"), memory_max="12G")) is False
    assert "not applied: systemd-run says Failed to connect to bus" in capsys.readouterr().out
    assert ca.probe_memory_cap(ca.Config(root=Path("/x"))) is False


def test_a_passing_probe_says_so(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    seen = []
    monkeypatch.setattr(ca.subprocess, "run", lambda args, **kw: seen.append((args, kw))
                        or subprocess.CompletedProcess(args, 0, "", ""))
    assert ca.probe_memory_cap(ca.Config(root=Path("/x"), memory_max="12G")) is True
    assert "MemoryMax=12G" in seen[0][0] and "XDG_RUNTIME_DIR" in seen[0][1]["env"]
    assert "own scope: AGENTS_MEMORY_MAX=12G" in capsys.readouterr().out


def test_a_cpu_weight_alone_makes_a_weighted_scope(home: Path) -> None:
    a = _agent(home, "builder")
    prefix = ca.memory_args(a, _cfg(home, cpu_weight="25", memory_capped=True))
    assert prefix[:3] == ["systemd-run", "--user", "--scope"]
    assert prefix[prefix.index("CPUWeight=25") - 1] == "-p"
    assert not any(p.startswith("Memory") for p in prefix)
    both = ca.memory_args(a, _cfg(home, memory_max="12G", cpu_weight="25",
                                  memory_capped=True))
    assert "MemoryMax=12G" in both and "CPUWeight=25" in both


def test_the_cpu_weight_is_read_and_probed(home: Path, monkeypatch: pytest.MonkeyPatch,
                                           capsys) -> None:
    path = home / "config.env"
    path.write_text("AGENTS_CPU_WEIGHT=25\nCARGO_BUILD_JOBS=4\n")
    cfg = ca.load_config(path)
    assert cfg.cpu_weight == "25" and cfg.session_env == {"CARGO_BUILD_JOBS": "4"}
    seen = []
    monkeypatch.setattr(ca.subprocess, "run", lambda args, **kw: seen.append(args)
                        or subprocess.CompletedProcess(args, 0, "", ""))
    assert ca.probe_memory_cap(cfg) is True
    assert "CPUWeight=25" in seen[0]
    assert "AGENTS_CPU_WEIGHT=25" in capsys.readouterr().out


# --- auth ------------------------------------------------------------------------


def _login(home: Path, uid: str, token: str) -> None:
    """Write a live login into the two files Claude Code keeps it in."""
    conf_p, cred_p = ca._live_files()
    conf, cred = ca.read_json(conf_p), ca.read_json(cred_p)
    conf["oauthAccount"] = {"accountUuid": uid, "emailAddress": f"{uid}@example.com"}
    conf.setdefault("other", "kept")
    cred["claudeAiOauth"] = {"accountUuid": uid, "refreshToken": token}
    cred_p.parent.mkdir(parents=True, exist_ok=True)
    conf_p.write_text(json.dumps(conf))
    cred_p.write_text(json.dumps(cred))


@pytest.fixture
def auth_home(home: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: None)
    monkeypatch.setattr(ca, "other_claudes", lambda cfg: [])
    # No tmux here: the check after a switch has its own tests.
    monkeypatch.setattr(ca, "settle", lambda agents, **kw: ([], True))
    # A person at a terminal, unless a test says otherwise.
    monkeypatch.setattr(ca.sys, "stdin", argparse.Namespace(isatty=lambda: True))
    # Never a real `claude auth login`: a test that logs in says what it gives.
    run = subprocess.run

    def no_login(args, **kw):
        assert list(args[-2:]) != ["auth", "login"], "a real login"
        return run(args, **kw)
    monkeypatch.setattr(ca.subprocess, "run", no_login)
    return home


@pytest.mark.parametrize("bad", ["../x", ".x", "-x", "a/b", "a b", "", "x" * 65, "x\n"])
def test_auth_rejects_bad_names(auth_home: Path, bad: str) -> None:
    with pytest.raises(SystemExit, match="account names"):
        ca.cmd_auth(_cfg(auth_home), _args(name=bad))


def test_auth_takes_a_login_email_in_any_case(auth_home: Path, capsys) -> None:
    cfg = _cfg(auth_home)
    _login(auth_home, "uuid-a", "tok-a")
    assert ca.save_live() == "uuid-a@example.com"
    _login(auth_home, "uuid-b", "tok-b")
    assert ca.save_live("someone@example.com") == "someone@example.com"
    ca.cmd_auth(cfg, _args(name="Someone@Example.COM"))
    assert "someone@example.com is already in use" in capsys.readouterr().out
    ca.cmd_auth(cfg, _args(name="UUID-A@example.com"))
    assert "switched to uuid-a@example.com" in capsys.readouterr().out
    assert ca.live_account()["claudeAiOauth"]["refreshToken"] == "tok-a"


def test_auth_switches_between_saved_accounts(auth_home: Path, capsys) -> None:
    cfg = _cfg(auth_home)
    a = _agent(auth_home, "reviewer")
    _login(auth_home, "uuid-a", "tok-a")
    assert ca.save_live("first") == "first"
    _login(auth_home, "uuid-b", "tok-b")
    assert ca.save_live("second") == "second"
    _login(auth_home, "uuid-a", "tok-a2")  # Claude rotated a's refresh token
    ca.cmd_auth(cfg, _args(name="second"))
    assert "switched to second" in capsys.readouterr().out
    assert ca.live_account()["claudeAiOauth"]["refreshToken"] == "tok-b"
    assert ca.read_json(ca.account_file("first"))["claudeAiOauth"]["refreshToken"] == "tok-a2"
    assert ca.read_json(ca._live_files()[0])["other"] == "kept"
    assert oct(ca.account_file("first").stat().st_mode & 0o777) == "0o600"
    assert not next(x for x in ca.list_agents(cfg.root) if x.sid == a.sid).meta.get("stopped")  # resumed
    ca.cmd_auth(cfg, _args(name=None))
    out = capsys.readouterr().out
    assert "in use: second" in out and "saved: first, second" in out


def test_auth_logs_in_a_new_account_and_saves_it(auth_home: Path, monkeypatch, capsys) -> None:
    cfg = _cfg(auth_home, claude="claude")
    _login(auth_home, "uuid-a", "tok-a")

    def login(argv, **kw):
        assert ca.live_account() is None  # logged out locally first
        _login(auth_home, "uuid-c", "tok-c")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(ca.subprocess, "run", login)
    ca.cmd_auth(cfg, _args(name="third"))
    out = capsys.readouterr().out
    assert "saved the account in use as uuid-a@example.com" in out
    assert "logged in and saved as third" in out
    assert ca.read_json(ca.account_file("third"))["claudeAiOauth"]["refreshToken"] == "tok-c"


def test_a_first_login_where_claude_code_never_ran(auth_home: Path, monkeypatch) -> None:
    assert not ca.claude_home().exists()

    def login(argv, **kw):
        assert ca.claude_home().stat().st_mode & 0o777 == 0o700
        _login(auth_home, "uuid-a", "tok-a")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(ca.subprocess, "run", login)
    ca.cmd_auth(_cfg(auth_home, claude="claude"), _args(name="first"))
    assert list(ca.saved_accounts()) == ["first"]


def test_a_failed_login_puts_the_previous_account_back(auth_home: Path, monkeypatch) -> None:
    cfg = _cfg(auth_home, claude="claude")
    _login(auth_home, "uuid-a", "tok-a")
    monkeypatch.setattr(ca.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1))
    with pytest.raises(SystemExit, match="login` failed"):
        ca.cmd_auth(cfg, _args(name="third"))
    assert ca.live_account()["claudeAiOauth"]["refreshToken"] == "tok-a"
    assert not ca.account_file("third").exists()


def test_auth_refuses_while_another_claude_runs(auth_home: Path, monkeypatch) -> None:
    cfg = _cfg(auth_home)
    _login(auth_home, "uuid-a", "tok-a")
    monkeypatch.setattr(ca, "other_claudes", lambda cfg: [4242])
    with pytest.raises(SystemExit, match="4242"):
        ca.cmd_auth(cfg, _args(name="second"))
    assert ca.live_account()["claudeAiOauth"]["refreshToken"] == "tok-a"


# --- account switches: the supervisor's record, approved moves, the check (#7) -------


def _saved(home: Path, name: str, uid: str, org: str = "org-1") -> dict:
    _login(home, uid, f"tok-{name}")
    conf_p = ca._live_files()[0]
    conf = ca.read_json(conf_p)
    conf["oauthAccount"]["organizationUuid"] = org
    conf_p.write_text(json.dumps(conf))
    assert ca.save_live(name) == name
    return ca.saved_accounts()[name]


def test_a_switch_approves_its_own_move_and_records_it(auth_home: Path, capsys) -> None:
    cfg = _cfg(auth_home)
    _saved(auth_home, "second", "uuid-b", "org-b")
    _saved(auth_home, "first", "uuid-a", "org-a")
    a = _agent(auth_home, "reviewer")
    a.update(account="uuid-a")
    ca.cmd_auth(cfg, _args(name="second"))
    moves = ca.read_json(ca._live_files()[0])[ca.MOVES_KEY]
    assert moves == {"login:uuid-a:org-a>login:uuid-b:org-b": True}
    assert ca.read_json(a.json_path)["account"] == "uuid-b"
    assert "reviewer: moved from account first to second" in capsys.readouterr().out


def test_an_agent_last_run_under_an_unsaved_account_isnt_moved(auth_home: Path, capsys) -> None:
    cfg = _cfg(auth_home)
    _saved(auth_home, "second", "uuid-b")
    _saved(auth_home, "first", "uuid-a")
    a = _agent(auth_home, "reviewer")
    a.update(account="uuid-gone")
    ca.cmd_auth(cfg, _args(name="second"))
    assert ca.read_json(a.json_path)["account"] == "uuid-gone"
    assert ca.MOVES_KEY not in ca.read_json(ca._live_files()[0])
    assert "`claude-agents auth second adopt` moves" in capsys.readouterr().err


def test_auth_adopt_moves_them_unapproved_but_not_a_stopped_one(auth_home: Path, monkeypatch,
                                                               capsys) -> None:
    cfg = _cfg(auth_home)
    _saved(auth_home, "second", "uuid-b")
    a, b = _agent(auth_home, "reviewer"), _agent(auth_home, "idle")
    a.update(account="uuid-gone")
    b.update(account="uuid-gone", stopped=True)
    settled = []
    monkeypatch.setattr(ca, "settle", lambda agents, **kw: (
        settled.extend(x.name for x in agents), ([], True))[1])
    ca.cmd_auth(cfg, _args(name="second", action="adopt"))   # already in use
    assert ca.read_json(a.json_path)["account"] == "uuid-b"
    assert ca.read_json(b.json_path)["account"] == "uuid-gone"
    assert ca.MOVES_KEY not in ca.read_json(ca._live_files()[0])
    assert settled == ["reviewer"]           # it answers the question
    assert "not moved: idle." in capsys.readouterr().err


def test_an_account_changed_by_hand_can_be_moved_from_unsaved(auth_home: Path) -> None:
    cfg = _cfg(auth_home)

    def by_hand(uid: str, org: str) -> None:
        _login(auth_home, uid, "tok")
        conf = ca.read_json(ca._live_files()[0])
        conf["oauthAccount"]["organizationUuid"] = org
        ca._live_files()[0].write_text(json.dumps(conf))
    by_hand("uuid-a", "org-a")
    a, old = _agent(auth_home, "reviewer"), _agent(auth_home, "older")
    old.update(account="uuid-a")             # a record without its organization
    sup = ca.Supervisor(cfg)
    assert sup._account_ok(a, "uuid-a") and sup._account_ok(old, "uuid-a")
    assert ca.saved_accounts() == {}         # and no login was copied for it
    by_hand("uuid-b", "org-b")
    assert not sup._account_ok(a, "uuid-b")
    ca.save_live("second")
    ca.cmd_auth(cfg, _args(name="second"))
    assert ca.read_json(ca._live_files()[0])[ca.MOVES_KEY] == {
        "login:uuid-a:org-a>login:uuid-b:org-b": True}
    for x in (a, old):
        meta = ca.read_json(x.json_path)
        assert (meta["account"], meta["account_org"]) == ("uuid-b", "org-b")


def _moved_here(home: Path, monkeypatch):
    """An agent copied from another host, stopped; the live account is uuid-b."""
    monkeypatch.setattr(ca.time, "sleep", lambda s: None)
    monkeypatch.setattr(ca, "pane", lambda sid: None)
    monkeypatch.setattr(ca, "has_transcript", lambda real, sid: True)
    _login(home, "uuid-b", "tok")
    conf = ca.read_json(ca._live_files()[0])
    conf["oauthAccount"]["organizationUuid"] = "org-b"
    ca._live_files()[0].write_text(json.dumps(conf))
    a = _agent(home, "mover")
    a.update(stopped=True, moved_from="host2", account="uuid-a", account_org="org-a")
    return _cfg(home), a


def test_a_moved_agent_goes_on_under_this_hosts_account(auth_home: Path, monkeypatch,
                                                        capsys) -> None:
    cfg, a = _moved_here(auth_home, monkeypatch)
    other = _agent(auth_home, "other")
    other.update(account="uuid-a", account_org="org-a")
    ca.cmd_start(cfg, argparse.Namespace(agent="mover", moved=True))
    meta = ca.read_json(a.json_path)
    assert (meta["account"], meta["account_org"]) == ("uuid-b", "org-b")
    assert "stopped" not in meta and "moved_from" not in meta
    conf = ca.read_json(ca._live_files()[0])
    assert conf[ca.MOVES_KEY] == {"login:uuid-a:org-a>login:uuid-b:org-b": True}
    assert conf["other"] == "kept"
    assert "moved here from host2" in capsys.readouterr().out
    # The approval is the host's, but the guard goes by each agent's record.
    sup = ca.Supervisor(cfg)
    assert sup._account_ok(ca.resolve(cfg, "mover"), "uuid-b")
    assert not sup._account_ok(ca.resolve(cfg, "other"), "uuid-b")


@pytest.mark.parametrize("change,why", [
    ({"stopped": None}, "isn't stopped"),
    ({"moved_from": None}, "moved_from"),
    ({"account_org": None}, "account_org"),
    ({"account": None}, "account_org"),
    ({"account": "uuid-b", "account_org": "org-b"}, "already"),
])
def test_start_moved_refuses_any_other_agent(auth_home: Path, monkeypatch, change, why) -> None:
    cfg, a = _moved_here(auth_home, monkeypatch)
    a.update(**change)
    before = a.json_path.read_text(), ca._live_files()[0].read_text()
    with pytest.raises(SystemExit, match=why):
        ca.cmd_start(cfg, argparse.Namespace(agent="mover", moved=True))
    assert (a.json_path.read_text(), ca._live_files()[0].read_text()) == before


@pytest.mark.parametrize("name,value,why", [
    ("has_transcript", lambda real, sid: False, "no conversation"),
    ("pane", lambda sid: argparse.Namespace(dead=False), "still runs"),
    ("live_account", lambda: None, "isn't known"),
])
def test_start_moved_refuses_when_the_host_isnt_ready(auth_home: Path, monkeypatch,
                                                      name, value, why) -> None:
    cfg, a = _moved_here(auth_home, monkeypatch)
    monkeypatch.setattr(ca, name, value)
    before = a.json_path.read_text(), ca._live_files()[0].read_text()
    with pytest.raises(SystemExit, match=why):
        ca.cmd_start(cfg, argparse.Namespace(agent="mover", moved=True))
    assert (a.json_path.read_text(), ca._live_files()[0].read_text()) == before


def test_start_moved_leaves_it_stopped_if_the_approval_doesnt_stay(auth_home: Path,
                                                                  monkeypatch) -> None:
    cfg, a = _moved_here(auth_home, monkeypatch)
    conf_p = ca._live_files()[0]
    before = conf_p.read_text()
    # A running session writes back what it read before.
    monkeypatch.setattr(ca.time, "sleep", lambda s: conf_p.write_text(before))
    with pytest.raises(SystemExit, match="didn't stay"):
        ca.cmd_start(cfg, argparse.Namespace(agent="mover", moved=True))
    meta = ca.read_json(a.json_path)
    assert meta["stopped"] and meta["account"] == "uuid-a" and meta["moved_from"] == "host2"


def test_a_moved_agent_without_its_old_account_is_held(auth_home: Path, monkeypatch) -> None:
    cfg, a = _moved_here(auth_home, monkeypatch)
    ca.cmd_start(cfg, argparse.Namespace(agent="mover", moved=True))  # the host has the approval
    second = _agent(auth_home, "second")
    second.update(stopped=True, moved_from="host2")
    ca.cmd_start(cfg, argparse.Namespace(agent="second", moved=False))
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    sup = ca.Supervisor(_cfg(auth_home, alert_cmd="true", host="host1"))
    for _ in range(2):
        assert not sup._account_ok(ca.resolve(cfg, "second"), "uuid-b")
    assert len(alerts.sent) == 1 and "--moved" in alerts.sent[0][1]
    assert "account" not in ca.read_json(second.json_path)


def test_an_unreadable_configuration_is_never_replaced(auth_home: Path, monkeypatch) -> None:
    cfg, a = _moved_here(auth_home, monkeypatch)
    conf_p = ca._live_files()[0]
    live, whole = ca.live_account(), conf_p.read_text()
    monkeypatch.setattr(ca, "live_account", lambda: live)
    monkeypatch.setattr(ca, "live_org", lambda uid: "org-b")
    conf_p.write_text(whole[:20])  # half written at the moment we read it
    with pytest.raises(SystemExit, match="didn't stay"):
        ca.cmd_start(cfg, argparse.Namespace(agent="mover", moved=True))
    assert conf_p.read_text() == whole[:20]
    assert ca.read_json(a.json_path)["stopped"]
    # Whole again at the second try.
    monkeypatch.setattr(ca.time, "sleep", lambda s: (
        conf_p.write_text(whole) if conf_p.read_text() == whole[:20] else None))
    ca.cmd_start(cfg, argparse.Namespace(agent="mover", moved=True))
    conf = ca.read_json(conf_p)
    assert conf["oauthAccount"]["accountUuid"] == "uuid-b" and conf[ca.MOVES_KEY]


def test_a_plain_start_approves_nothing(auth_home: Path, monkeypatch) -> None:
    cfg, a = _moved_here(auth_home, monkeypatch)
    ca.cmd_start(cfg, argparse.Namespace(agent="mover", moved=False))
    assert ca.MOVES_KEY not in ca.read_json(ca._live_files()[0])
    assert not ca.Supervisor(cfg)._account_ok(ca.resolve(cfg, "mover"), "uuid-b")


def test_the_supervisor_holds_an_agent_whose_account_moved(auth_home: Path, monkeypatch) -> None:
    cfg = _cfg(auth_home, alert_cmd="true", host="host1")
    _saved(auth_home, "second", "uuid-b")
    _saved(auth_home, "first", "uuid-a")          # live
    a = _agent(auth_home, "reviewer")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    sup = ca.Supervisor(cfg)
    assert sup._account_ok(a, "uuid-a")            # first start records it
    assert ca.read_json(a.json_path)["account"] == "uuid-a"
    assert not sup._account_ok(a, "uuid-b")
    assert not sup._account_ok(a, "uuid-b")
    assert alerts.sent == [("account-moved", "reviewer on host1 last ran under first, and "
                            "the live account is second; held until `claude-agents auth "
                            "NAME` moves it")]
    assert sup._account_ok(a, "uuid-a")


def test_the_supervisor_says_how_to_move_an_agent_from_an_unsaved_account(
        auth_home: Path, monkeypatch, capsys) -> None:
    cfg = _cfg(auth_home, alert_cmd="true", host="host1")
    _saved(auth_home, "first", "uuid-a")
    a = _agent(auth_home, "reviewer")
    a.update(account="12345678-9abc")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    sup = ca.Supervisor(cfg)
    assert not sup._account_ok(a, "uuid-a")
    assert alerts.sent == [("account-moved", "reviewer on host1 last ran under an unsaved account "
                            "(12345678), and the live account is first; held until "
                            "`claude-agents auth NAME adopt` moves it (that account was never "
                            "saved here: see \"An account that was never saved\" in the "
                            "README)")]
    assert "An account that was never saved" in (
        SCRIPT.parent / "README.md").read_text()
    # Or, with the old account saved, the move to the live one is approved,
    # so Claude Code won't ask about it.
    assert ca.move_agents([a], "first") == ["reviewer"]
    assert ca.MOVES_KEY not in ca.read_json(ca._live_files()[0])
    _saved(auth_home, "old", "12345678-9abc")
    _saved(auth_home, "first", "uuid-a")
    assert ca.move_agents([a], "first") == []
    assert ca.read_json(ca._live_files()[0])[ca.MOVES_KEY]
    assert sup._account_ok(a, "uuid-a")


def test_alerts_never_carry_an_email_shaped_name(auth_home: Path) -> None:
    _saved(auth_home, "me@example.com", "uuid-m")
    _saved(auth_home, "work-1", "uuid-w")
    assert ca.account_name("uuid-m") == "me@example.com"
    assert ca.alert_account_name("uuid-m") == "a saved account"
    assert ca.alert_account_name("uuid-w") == "work-1"
    assert ca.alert_account_name("uuid-x") == "an unsaved account (uuidx)"
    assert ca.alert_account_name(None) == "an unsaved account"


def test_the_log_names_accounts_and_the_alerts_dont(auth_home: Path, monkeypatch, capsys) -> None:
    cfg = _cfg(auth_home, alert_cmd="true", host="host1")
    _saved(auth_home, "old@example.com", "uuid-o")
    _saved(auth_home, "new@example.com", "uuid-n")          # live
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    sup = ca.Supervisor(cfg)
    a = _agent(auth_home, "reviewer")
    a.update(account="uuid-o", account_org="org-1")
    assert not sup._account_ok(a, "uuid-n")
    assert ("reviewer: last ran under old@example.com, the live account is new@example.com"
            in capsys.readouterr().out)
    # Its Remote Control down, while another account is live.
    started = time.time() - 100
    monkeypatch.setattr(ca, "live_session", lambda pid: {
        "sessionId": a.sid, "name": "reviewer", "status": "idle",
        "startedAt": int(started * 1000)})
    monkeypatch.setattr(ca, "screen", lambda name: "")
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    _record(a, _rc("Remote Control disconnected — account changed", started + 10))
    for _ in range(4):
        sup._follow(a, ca.Pane(False, 1, ""))
        clock[0] += ca.RC_CONFIRM_S
    assert ("runs under old@example.com, and the live account is now new@example.com"
            in capsys.readouterr().out)
    # The sign-in's end.
    _login_ends(auth_home, time.time() + DAY, uid="uuid-n")
    ca.LoginWatch(cfg).check()
    assert "the sign-in in use, new@example.com, ends" in capsys.readouterr().out
    # The switch itself, and the list.
    ca.cmd_auth(cfg, _args(name="new@example.com"))
    assert ("reviewer: moved from account old@example.com to new@example.com"
            in capsys.readouterr().out)
    monkeypatch.setattr(ca, "pane", lambda sid: None)
    ca.cmd_list(cfg, _args())
    assert "account in use: new@example.com" in capsys.readouterr().out
    assert [e for e, _ in alerts.sent] == ["account-moved", "account-moved", "sign-in", "switch"]
    assert "@" not in "".join(text for _, text in alerts.sent)


def test_the_dialog_outside_a_switch_stops_the_agent(auth_home: Path, monkeypatch) -> None:
    cfg = _cfg(auth_home, alert_cmd="true", host="host1")
    a = _agent(auth_home, "reviewer")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    monkeypatch.setattr(ca, "screen", lambda sid: DIALOG)
    sup = ca.Supervisor(cfg)
    assert sup._account_dialog(a)
    assert ca.read_json(a.json_path)["stopped"] is True
    assert alerts.sent[0][0] == "account-dialog"
    # Inside a switch it is auth's to answer.
    a.update(stopped=None)
    ca.mark_switching(True)
    assert not sup._account_dialog(a)
    ca.mark_switching(False)


def test_delete_removes_the_saved_login_and_its_moves(auth_home: Path, capsys) -> None:
    cfg = _cfg(auth_home)
    b = _saved(auth_home, "second", "uuid-b", "org-b")
    a = _saved(auth_home, "first", "uuid-a", "org-a")
    ca.approve_move(b, a)
    ca.approve_move(a, b)
    ca.cmd_auth(cfg, _args(name="second", action="delete"))
    assert "second" not in ca.saved_accounts()
    assert ca.read_json(ca._live_files()[0])[ca.MOVES_KEY] == {}
    assert "deleted second and 2 approved account move(s)" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="in use"):
        ca.cmd_auth(cfg, _args(name="first", action="delete"))
    with pytest.raises(SystemExit, match="no saved account"):
        ca.cmd_auth(cfg, _args(name="nobody", action="delete"))


def test_delete_leaves_claude_json_alone_while_claude_runs(auth_home: Path, monkeypatch) -> None:
    cfg = _cfg(auth_home)
    b = _saved(auth_home, "second", "uuid-b")
    a = _saved(auth_home, "first", "uuid-a")
    ca.approve_move(b, a)
    monkeypatch.setattr(ca, "other_claudes", lambda cfg: [4242])
    ca.cmd_auth(cfg, _args(name="second", action="delete"))
    assert "second" not in ca.saved_accounts()
    assert len(ca.read_json(ca._live_files()[0])[ca.MOVES_KEY]) == 1


def test_force_logs_in_afresh_as_a_saved_account(auth_home: Path, monkeypatch, capsys) -> None:
    cfg = _cfg(auth_home)
    _saved(auth_home, "second", "uuid-b")
    _saved(auth_home, "first", "uuid-a")

    def login(args, **kw):
        _login(auth_home, "uuid-b", "tok-b-fresh")
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(ca.subprocess, "run", login)
    ca.cmd_auth(cfg, _args(name="second", action="force"))
    assert ca.read_json(ca.account_file("second"))["claudeAiOauth"]["refreshToken"] == "tok-b-fresh"
    assert ca.live_account()["claudeAiOauth"]["refreshToken"] == "tok-b-fresh"


def test_force_on_the_account_in_use_takes_the_same_login(auth_home: Path, monkeypatch) -> None:
    cfg = _cfg(auth_home)
    _saved(auth_home, "first", "uuid-a")

    def login(args, **kw):
        _login(auth_home, "uuid-a", "tok-a-fresh")
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(ca.subprocess, "run", login)
    ca.cmd_auth(cfg, _args(name="first", action="force"))
    assert ca.read_json(ca.account_file("first"))["claudeAiOauth"]["refreshToken"] == "tok-a-fresh"


def _logs_in(monkeypatch, home: Path, uid: str, token: str, code: int = 0) -> None:
    def login(args, **kw):
        assert args[-2:] == ["auth", "login"] and ca.live_account() is None
        if not code:
            _login(home, uid, token)
        return subprocess.CompletedProcess(args, code)
    monkeypatch.setattr(ca.subprocess, "run", login)


def test_reauth_logs_in_again_as_the_account_in_use(auth_home: Path, monkeypatch, capsys) -> None:
    a = _agent(auth_home, "reviewer")
    _saved(auth_home, "second", "uuid-b")
    _saved(auth_home, "first", "uuid-a")                    # live
    _logs_in(monkeypatch, auth_home, "uuid-a", "tok-a-fresh")
    monkeypatch.setattr(ca, "load_config", lambda: _cfg(auth_home))
    ca.main(["reauth"])
    out = capsys.readouterr().out
    assert "the account in use is first" in out and "logged in and saved as first" in out
    assert ca.live_account()["claudeAiOauth"]["refreshToken"] == "tok-a-fresh"
    assert ca.saved_accounts()["first"]["claudeAiOauth"]["refreshToken"] == "tok-a-fresh"
    assert ca.saved_accounts()["second"]["claudeAiOauth"]["refreshToken"] == "tok-second"
    assert not ca.read_json(a.json_path).get("stopped")


def test_reauth_refuses_a_login_as_another_account(auth_home: Path, monkeypatch) -> None:
    a = _agent(auth_home, "reviewer")
    _saved(auth_home, "me@example.com", "uuid-b")
    _saved(auth_home, "first", "uuid-a")                    # live
    _logs_in(monkeypatch, auth_home, "uuid-b", "tok-b-fresh")
    with pytest.raises(SystemExit, match="that login is me@example.com, not first"):
        ca.cmd_reauth(_cfg(auth_home), _args())
    assert ca.live_account()["claudeAiOauth"]["refreshToken"] == "tok-first"
    assert ca._uuid(ca.saved_accounts()["first"]) == "uuid-a"
    assert not ca.read_json(a.json_path).get("stopped")


def test_reauth_when_the_login_itself_is_gone(auth_home: Path, monkeypatch, capsys) -> None:
    cfg = _cfg(auth_home)
    a = _agent(auth_home, "reviewer")
    _saved(auth_home, "first", "uuid-a")
    cred_p = ca._live_files()[1]
    cred_p.write_text("{}")
    _logs_in(monkeypatch, auth_home, "uuid-b", "tok-b")     # as somebody else
    with pytest.raises(SystemExit, match="not first"):
        ca.cmd_reauth(cfg, _args())
    assert ca.live_account() is None                        # not left in use
    assert ca.read_json(a.json_path)["stopped"]
    assert "`claude-agents auth first force` logs in" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="no account is in use"):
        ca.cmd_reauth(cfg, _args())
    _login(auth_home, "uuid-a", "x")
    cred_p.write_text("{}")
    _logs_in(monkeypatch, auth_home, "uuid-a", "tok-a-fresh")
    ca.cmd_reauth(cfg, _args())
    assert ca.saved_accounts()["first"]["claudeAiOauth"]["refreshToken"] == "tok-a-fresh"


def test_force_refuses_a_login_as_another_account_too(auth_home: Path, monkeypatch) -> None:
    """What `reauth` tells a person to run when no login is left."""
    _saved(auth_home, "second", "uuid-b")
    _saved(auth_home, "first", "uuid-a")                    # live
    _logs_in(monkeypatch, auth_home, "uuid-c", "tok-c")
    with pytest.raises(SystemExit, match="that login is an unsaved account .*, not second"):
        ca.cmd_auth(_cfg(auth_home), _args(name="second", action="force"))
    assert ca._uuid(ca.saved_accounts()["second"]) == "uuid-b"
    assert ca.live_account()["claudeAiOauth"]["refreshToken"] == "tok-first"
    # A name not saved yet takes any login, with force as without.
    ca.cmd_auth(_cfg(auth_home), _args(name="third", action="force"))
    assert ca._uuid(ca.saved_accounts()["third"]) == "uuid-c"


def test_reauth_names_an_account_that_was_never_saved(auth_home: Path, monkeypatch) -> None:
    _login(auth_home, "uuid-a", "tok-a")
    _logs_in(monkeypatch, auth_home, "uuid-a", "tok-a-fresh")
    ca.cmd_reauth(_cfg(auth_home), _args())
    assert list(ca.saved_accounts()) == ["uuid-a@example.com"]
    # Nor does it take anybody's login for one: with none left to save first.
    ca.account_file("uuid-a@example.com").unlink()
    ca._live_files()[1].write_text("{}")
    _logs_in(monkeypatch, auth_home, "uuid-b", "tok-b")
    with pytest.raises(SystemExit, match="not uuid-a@example.com"):
        ca.cmd_reauth(_cfg(auth_home), _args())
    assert ca.saved_accounts() == {}


class _Panes:
    """Fake panes for settle: each agent's screens in turn, then the last."""

    def __init__(self, monkeypatch, screens: dict) -> None:
        self.screens = {k: list(v) for k, v in screens.items()}
        self.keys: list = []
        self.stopped: list = []
        monkeypatch.setattr(ca, "pane", lambda sid: ca.Pane(False, 1, ""))
        monkeypatch.setattr(ca, "screen", self.screen)
        monkeypatch.setattr(ca, "history", self.screen)
        monkeypatch.setattr(ca, "_keys", lambda sid, *k, literal=False: self.keys.append((sid, k)))
        monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: self.stopped.extend(sids))
        self.t = 0.0

    def screen(self, sid, *a):
        s = self.screens[sid]
        return s.pop(0) if len(s) > 1 else s[0]

    def clock(self):
        return self.t

    def sleep(self, n):
        self.t += n


DIALOG = """
 This session belongs to another account
 Started as old@example.com, logged in as new@example.com
 ❯ 1. Exit Claude Code
   2. Change login
   3. Copy to new@example.com and continue
   4. Continue, and don’t ask again for old → new
 Esc to cancel
"""
CONFIRM = """
 Continue under the new account?
 ❯ 1. Go Back
   2. Continue
 Esc to cancel
"""
BACK = "> \n /remote-control is active\n"

# Screens that only mention the dialogs (the review's probe and friends).
MENTIONS = [
    '⏺ Reading the diff:\n  ACCOUNT_DIALOG = "belongs to another account"\n\n> \n  ? for shortcuts\n',
    "⏺ The agent was at:" + DIALOG + "\n> \n  ? for shortcuts\n",
    "⏺ This session belongs to another account, it said.\n"
    " 4. Continue, and don't ask again\n\n> \n  ? for shortcuts\n",
    "⏺ settle presses Esc on: You have 1 unsent feedback draft — Esc to discard and exit\n"
    "\n> \n  ? for shortcuts\n",
    " Allow this command?\n  grep 'This session belongs to another account' x\n"
    " ❯ 1. Yes\n   2. No\n Esc to cancel\n",
]


@pytest.mark.parametrize("text", MENTIONS)
def test_a_screen_that_only_mentions_the_dialog_stops_nothing(auth_home: Path, monkeypatch,
                                                               text: str) -> None:
    cfg = _cfg(auth_home, alert_cmd="true", host="host1")
    a = _agent(auth_home, "reviewer")
    monkeypatch.setattr(ca, "send_alert", _Alerts())
    monkeypatch.setattr(ca, "screen", lambda sid: text)
    assert ca.account_dialog(text) is None and not ca.feedback_draft(text)
    assert not ca.Supervisor(cfg)._account_dialog(a)
    assert not ca.read_json(a.json_path).get("stopped")


@pytest.mark.parametrize("text", MENTIONS)
def test_settle_types_nothing_on_a_screen_that_only_mentions_it(home: Path, monkeypatch,
                                                                text: str) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    panes = _Panes(monkeypatch, {a.sid: [text]})
    ca.settle([a], wait=10, poll=1, clock=panes.clock, sleep=panes.sleep)
    assert panes.keys == [] and panes.stopped == []


def test_the_real_dialogs_are_found() -> None:
    assert ca.account_dialog(DIALOG) and ca._option(ca.account_dialog(DIALOG), ca.DONT_ASK) == "4"
    assert ca.confirm_dialog(CONFIRM) and ca.account_dialog(CONFIRM) is None
    assert ca.feedback_draft("x\n You have 1 unsent feedback draft — Enter to review & send"
                             " · Esc to discard and exit\n")


def test_settle_answers_the_dialog_restarts_once_and_wakes(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    panes = _Panes(monkeypatch, {a.sid: [DIALOG, CONFIRM, "> \n", BACK]})
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert ok
    assert [k for _, k in panes.keys][:2] == [("4",), ("2",)]
    assert panes.stopped == [a.sid]                    # once, for remote control
    assert panes.keys[-1] == (a.sid, ("Enter",)) and panes.keys[-2][1] == (ca.WAKE,)
    assert lines == [f"Builder ({a.sid}): remote control yes; back at work, woken"]


def test_settle_reads_remote_control_from_the_record_when_the_screen_lost_it(
        home: Path, monkeypatch) -> None:
    # Claude Code draws on the alternate screen, so tmux keeps no scrollback:
    # a busy agent's "/remote-control is active" line is gone in seconds, but
    # its transcript still says so.
    cfg = _cfg(home)
    a, b = ca.create(cfg, "Builder"), ca.create(cfg, "Other")
    busy = "⏺ Running 1 shell command…\n\n* Thinking… (1m 30s)\n"
    panes = _Panes(monkeypatch, {a.sid: [busy], b.sid: [busy]})
    for x in (a, b):
        ca.project_dir(x.real).mkdir(parents=True, exist_ok=True)
    _record(a, _rc("/remote-control is active · Continue here", time.time(),
                   subtype="bridge_status"))
    _record(b, _rc("/remote-control is active · Continue here", time.time() - 3600,
                   subtype="bridge_status"))  # the previous process's: doesn't count
    lines, ok = ca.settle([a, b], wait=10, poll=1, clock=panes.clock, sleep=panes.sleep)
    assert not ok
    assert lines[0] == f"Builder ({a.sid}): remote control yes; back at work, woken"
    assert lines[1] == (f"Other ({b.sid}): remote control no; stuck at: a screen with no "
                        "remote control; no record of Remote Control since the switch")


def test_settle_says_when_remote_control_dropped_after_the_switch(home: Path, monkeypatch) -> None:
    a = ca.create(_cfg(home), "Builder")
    panes = _Panes(monkeypatch, {a.sid: ["⏺ Working…\n"]})
    ca.project_dir(a.real).mkdir(parents=True, exist_ok=True)
    _record(a, _rc("Remote Control disconnected — account changed", time.time()))
    lines, ok = ca.settle([a], wait=10, poll=1, clock=panes.clock, sleep=panes.sleep)
    assert not ok
    assert lines[0].endswith("; Remote Control dropped after the switch")


def test_settle_stops_one_without_dont_ask_again(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    neither = DIALOG.replace("   4. Continue, and don’t ask again for old → new\n", "") \
        .replace("   3. Copy to new@example.com and continue\n", "")
    panes = _Panes(monkeypatch, {a.sid: [neither]})
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert not ok and panes.keys == []
    assert ca.read_json(a.json_path)["stopped"] is True
    assert "offers neither \"don't ask again\" nor a copy" in lines[0]


NO_DONT_ASK = DIALOG.replace("   4. Continue, and don’t ask again for old → new\n", "")


def _copying(monkeypatch, panes: _Panes, a, new: str, key: str = "3") -> None:
    """Pressing the copy choice files the copy's conversation, as Claude Code does."""
    def keys(sid, *k, literal=False):
        panes.keys.append((sid, k))
        if sid == a.sid and k == (key,):
            _conversation(a.real, new)
    monkeypatch.setattr(ca, "_keys", keys)


@pytest.mark.parametrize("linked", [False, True])
def test_settle_copies_a_session_the_dialog_offers_no_dont_ask_for(
        home: Path, monkeypatch, linked: bool) -> None:
    cfg = _cfg(home)
    elsewhere = home / "work"
    elsewhere.mkdir()
    a = ca.create(cfg, "Builder", dir=str(elsewhere) if linked else None,
                  model="claude-opus-5-5", env={"XMPP_AUTO_JOIN": ""}, account="acct-new")
    _conversation(a.real, a.sid, age=60)
    (a.real / "notes.txt").write_text("work in progress\n")
    new = str(uuid.uuid4())
    panes = _Panes(monkeypatch, {a.sid: [NO_DONT_ASK, "> \n"], new: ["> \n", BACK]})
    _copying(monkeypatch, panes, a, new)
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert ok, lines
    assert panes.keys[0] == (a.sid, ("3",))
    assert panes.stopped == [a.sid]                   # the copy, stopped to resume as itself
    b = ca.Agent(new, cfg.root, ca.read_json(cfg.root / f"{new}.json"))
    assert b.meta == {"name": "Builder", "model": "claude-opus-5-5",
                      "env": {"XMPP_AUTO_JOIN": ""}, "account": "acct-new",
                      "copied_from": a.sid}
    assert (b.real / "notes.txt").read_text() == "work in progress\n"
    assert ca.has_transcript(b.real, new)
    assert not a.json_path.exists() and (cfg.root / ".retired" / f"{a.sid}.json").exists()
    assert [x.sid for x in ca.list_agents(cfg.root)] == [new]
    assert panes.keys[-1] == (new, ("Enter",)) and panes.keys[-2][1] == (ca.WAKE,)
    assert lines == [f"Builder ({new}): remote control yes; back at work, woken; carries on "
                     f"as a copy of {a.sid}, under a new session ID and so a new XMPP address"]


@pytest.mark.parametrize("linked", [False, True])
def test_a_failed_move_to_the_copy_leaves_the_old_agent(home: Path, monkeypatch,
                                                         linked: bool) -> None:
    cfg = _cfg(home)
    elsewhere = home / "work"
    elsewhere.mkdir()
    a = ca.create(cfg, "Builder", dir=str(elsewhere) if linked else None, model="m")
    _conversation(a.real, a.sid, age=60)
    (a.real / "notes.txt").write_text("kept\n")
    new = str(uuid.uuid4())
    _conversation(a.real, new)
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: None)
    real_save = ca.Agent.save

    def save(self):
        if self.sid == new:
            raise OSError("disk full")
        real_save(self)
    monkeypatch.setattr(ca.Agent, "save", save)
    with pytest.raises(OSError):
        ca.take_copy(a, new)
    assert [x.sid for x in ca.list_agents(cfg.root)] == [a.sid]
    assert ca.read_json(a.json_path)["stopped"] is True
    assert (a.real / "notes.txt").read_text() == "kept\n"
    assert a.worktree.is_symlink() == linked
    assert not (cfg.root / f"{new}.worktree").exists()
    assert not (cfg.root / f"{new}.json").exists()


def test_auth_alerts_for_each_agent_moved_onto_a_copy(auth_home: Path, monkeypatch) -> None:
    cfg = _cfg(auth_home, alert_cmd="true", host="host1")
    _saved(auth_home, "second", "uuid-b")
    _saved(auth_home, "first", "uuid-a")
    a = _agent(auth_home, "reviewer")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    new = ca.Agent(str(uuid.uuid4()), cfg.root, {"name": "reviewer"})

    def settle(agents, copied=None, **kw):
        copied.append((new, a.sid))
        return [], True
    monkeypatch.setattr(ca, "settle", settle)
    ca.cmd_auth(cfg, _args(name="second"))
    [(event, text)] = [x for x in alerts.sent if x[0] != "switch"]
    assert event == "session-copied"
    assert [e for e, _ in alerts.sent].count("switch") == 1
    assert f"session {a.sid} is now {new.sid}" in text and "XMPP address" in text


def test_settle_confirms_a_copy_then_takes_it(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    _conversation(a.real, a.sid, age=60)
    new = str(uuid.uuid4())
    panes = _Panes(monkeypatch, {a.sid: [NO_DONT_ASK, CONFIRM, "> \n"], new: [BACK]})
    _copying(monkeypatch, panes, a, new)
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert ok and [k for _, k in panes.keys][:2] == [("3",), ("2",)]
    assert (cfg.root / f"{new}.json").exists()


def test_settle_waits_for_the_copy_while_a_dialog_is_up(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    _conversation(a.real, a.sid, age=60)
    new = str(uuid.uuid4())
    # The copy's file is there, but the pane still shows a dialog: not taken yet.
    panes = _Panes(monkeypatch, {a.sid: [NO_DONT_ASK,
                                         CONFIRM.replace("2. Continue", "2. Keep going")]})
    _copying(monkeypatch, panes, a, new)
    lines, ok = ca.settle([a], wait=30, clock=panes.clock, sleep=panes.sleep)
    assert not ok and not (cfg.root / f"{new}.json").exists() and a.json_path.exists()


def test_settle_reports_a_copy_that_never_appears(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    _conversation(a.real, a.sid, age=60)
    panes = _Panes(monkeypatch, {a.sid: [NO_DONT_ASK, "> \n"]})
    lines, ok = ca.settle([a], wait=30, clock=panes.clock, sleep=panes.sleep)
    assert not ok and panes.stopped == [] and a.json_path.exists()
    assert [k for _, k in panes.keys] == [("3",)]


def test_dont_ask_again_is_preferred_to_a_copy(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    panes = _Panes(monkeypatch, {a.sid: [DIALOG, CONFIRM, "> \n", BACK]})
    ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert panes.keys[0] == (a.sid, ("4",))


def test_the_copy_choice_is_found_by_its_words_not_its_place() -> None:
    moved = (" This session belongs to another account\n"
             " ❯ 1. Copy to new@example.com and continue\n   2. Exit Claude Code\n"
             " Esc to cancel\n")
    assert ca._option(ca.account_dialog(moved), ca.COPY) == "1"
    assert ca._option(ca.account_dialog(DIALOG), ca.COPY) == "3"


def test_settle_discards_a_feedback_draft(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    draft = "You have 1 unsent feedback draft — Enter to review & send · Esc to discard and exit"
    panes = _Panes(monkeypatch, {a.sid: [draft, BACK]})
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert ok and panes.keys[0] == (a.sid, ("Escape",))


def test_settle_reports_what_it_cant_clear_and_gives_up_in_time(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a, b = ca.create(cfg, "Builder"), ca.create(cfg, "Reviewer")
    login = " Select login method:\n ❯ 1. Claude account\n   2. Console\n Esc to cancel\n"
    panes = _Panes(monkeypatch, {a.sid: [login], b.sid: [BACK]})
    lines, ok = ca.settle([a, b], wait=30, clock=panes.clock, sleep=panes.sleep)
    assert not ok
    assert lines[0].startswith(f"Builder ({a.sid}): remote control no; stuck at: Select login")
    assert lines[1].endswith("back at work, woken")
    # The dialog is pressed at most TRIES times, never looping.
    stuck = _Panes(monkeypatch, {a.sid: [DIALOG]})
    ca.settle([a], wait=60, clock=stuck.clock, sleep=stuck.sleep)
    assert len(stuck.keys) == ca.TRIES


def test_auth_reports_and_exits_1_when_one_doesnt_come_back(auth_home: Path, monkeypatch,
                                                            capsys) -> None:
    cfg = _cfg(auth_home)
    _saved(auth_home, "second", "uuid-b")
    _saved(auth_home, "first", "uuid-a")
    _agent(auth_home, "reviewer")

    def settle(agents, kinds, **kw):
        kinds += [("builder", "back"), ("reviewer", "stuck: no-remote-control"),
                  ("other", "back, on a copy"), ("tester", "stopped: no-choice")]
        return ["reviewer (x): stuck at: y"], False

    monkeypatch.setattr(ca, "settle", settle)
    with pytest.raises(SystemExit) as exc:
        ca.cmd_auth(cfg, _args(name="second"))
    assert str(exc.value) == ("claude-agents: 2 of 4 agents didn't come back: "
                              "reviewer (stuck: no-remote-control), tester (stopped: no-choice)")
    assert "reviewer (x): stuck at: y" in capsys.readouterr().out
    assert ca.switching_since() is None


@pytest.mark.parametrize("before", [None, True])
def test_a_failed_adopt_replace_leaves_the_old_agent_as_it_was(home: Path, monkeypatch,
                                                               tmp_path: Path, before) -> None:
    cfg = _cfg(home)
    work = tmp_path / "work"
    work.mkdir()
    old = ca.Agent(str(uuid.uuid4()), cfg.root, {"name": "Builder", "stopped": before})
    old.worktree.symlink_to(work)
    old.save()
    _conversation(work, str(uuid.uuid4()))
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: None)
    real_save = ca.Agent.save

    def save(self):
        if self.sid != old.sid:
            raise OSError("disk full")
        real_save(self)
    monkeypatch.setattr(ca.Agent, "save", save)
    with pytest.raises(SystemExit):
        ca.cmd_adopt(cfg, _args(session=None, dir=str(work), name="Builder", move=False,
                                dry_run=False, grace=0, wait=0, replace=True))
    assert ca.read_json(old.json_path).get("stopped") == before


def test_auth_marks_the_switch_afresh_before_its_check(auth_home: Path, monkeypatch) -> None:
    cfg = _cfg(auth_home)
    _saved(auth_home, "second", "uuid-b")
    _saved(auth_home, "first", "uuid-a")
    _agent(auth_home, "reviewer")
    marks = []
    real = ca.mark_switching
    monkeypatch.setattr(ca, "mark_switching", lambda on: (marks.append(on), real(on)))
    monkeypatch.setattr(ca, "settle", lambda agents, **kw: (marks.append("settle"), ([], True))[1])
    ca.cmd_auth(cfg, _args(name="second"))
    assert marks[-3:] == [True, "settle", False]


def test_adopt_replace_keeps_model_and_env_and_retires_the_old(home: Path, monkeypatch,
                                                              tmp_path: Path) -> None:
    cfg = _cfg(home)
    work = tmp_path / "work"
    work.mkdir()
    old = ca.Agent(str(uuid.uuid4()), cfg.root, {"name": "Builder", "model": "opus",
                                                 "env": {"XMPP_AUTO_JOIN": ""}})
    old.worktree.symlink_to(work)
    old.save()
    copy = str(uuid.uuid4())
    _conversation(work, copy)
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: None)
    with pytest.raises(SystemExit, match="--replace"):
        ca.cmd_adopt(cfg, _args(session=None, dir=str(work), name="Builder", move=False,
                                dry_run=False, grace=0, wait=0, replace=False))
    ca.cmd_adopt(cfg, _args(session=None, dir=str(work), name="Builder", move=False,
                            dry_run=False, grace=0, wait=0, replace=True))
    agents = ca.list_agents(cfg.root)
    assert [(x.sid, x.meta.get("model"), x.meta.get("env")) for x in agents] == [
        (copy, "opus", {"XMPP_AUTO_JOIN": ""})]
    assert (cfg.root / ".retired" / f"{old.sid}.json").exists()


def test_adopt_replace_takes_a_copy_made_in_the_agents_own_directory(home: Path,
                                                                     monkeypatch) -> None:
    cfg = _cfg(home)
    old = _agent(home, "Builder")
    old.update(model="opus", account="uuid-b", stopped=True)
    (old.worktree / "work.txt").write_text("kept")
    copy = str(uuid.uuid4())
    _conversation(old.worktree, copy)
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: None)
    args = dict(session=None, dir=str(old.worktree), name="Builder", move=False,
                dry_run=False, grace=0, wait=0)
    monkeypatch.setattr(ca, "session_in", lambda real: (copy, []))
    with pytest.raises(SystemExit, match="already under"):
        ca.cmd_adopt(cfg, _args(**args, replace=False))
    with pytest.raises(SystemExit, match="already under"):
        ca.cmd_adopt(cfg, _args(**{**args, "name": "Other"}, replace=True))
    ca.cmd_adopt(cfg, _args(**args, replace=True))
    [new] = ca.list_agents(cfg.root)
    assert (new.sid, new.name, new.meta["model"], new.meta["account"], new.meta.get("stopped"),
            new.meta["copied_from"]) == (copy, "Builder", "opus", "uuid-b", None, old.sid)
    assert (new.worktree / "work.txt").read_text() == "kept"
    assert ca.has_transcript(new.real, copy)
    assert (cfg.root / ".retired" / f"{old.sid}.json").exists()


def test_the_live_organization_is_only_given_for_the_live_account(auth_home: Path) -> None:
    _login(auth_home, "uuid-a", "tok")
    conf = ca.read_json(ca._live_files()[0])
    conf["oauthAccount"]["organizationUuid"] = "org-a"
    ca._live_files()[0].write_text(json.dumps(conf))
    assert ca.live_org("uuid-a") == "org-a"
    assert ca.live_org("uuid-b") is None


# --- usage alerts (#4) --------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def rot(auth_home: Path, monkeypatch):
    """Three saved accounts, a, b and c; a is live. Returns a maker of
    (UsageWatch, alerts, clock, usage) where usage is the list read returns."""
    for uid in ("c", "b", "a"):
        _login(auth_home, f"uuid-{uid}", f"tok-{uid}")
        ca.save_live(uid)
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    switched = []
    monkeypatch.setattr(ca, "put_live", lambda parts: switched.append(parts))
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: switched.append(sids))

    def make(accounts=("a", "b", "c"), **kw):
        cfg = _cfg(auth_home, alert_cmd="true", host="host1", accounts=list(accounts), **kw)
        usage = {"windows": _w((10.0, None))}
        clock = _Clock()
        w = ca.UsageWatch(cfg, read=lambda: usage["windows"], clock=clock)
        w.switched = switched
        return w, alerts, clock, usage
    return make


def _w(*pairs):
    """Plan windows (the 5-hour, then the weekly) at these (percent, reset)."""
    return [ca.Window(n, float(u), r) for n, (u, r) in zip(ca.PLAN_WINDOWS, pairs)]


def _live_name() -> str:
    return ca.live_account()["claudeAiOauth"]["accountUuid"].removeprefix("uuid-")


def _tick(r, clock, agents=()) -> None:
    clock.now += ca.USAGE_EVERY_S
    r.check(list(agents))


def test_it_alerts_at_the_threshold_and_never_switches(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = _w((89.9, None), (50.0, None))
    _tick(r, clock)
    assert alerts.sent == []
    reset = clock.now + 7200
    usage["windows"] = _w((90.0, reset), (50.0, None))
    _tick(r, clock)
    [(event, text)] = alerts.sent
    assert event == "usage-high"
    assert text == (f"host1: a is at 90% of its 5-hour window (it resets {ca._clock_text(reset)})."
                    " Saved accounts: a (in use), b (usage unknown until in use), "
                    "c (usage unknown until in use). To move every agent: "
                    "`claude-agents auth NAME`.")
    assert _live_name() == "a" and r.switched == []


def test_once_per_window_and_again_after_it_drops(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = _w((99.0, None))
    for _ in range(3):
        _tick(r, clock)
    assert len(alerts.sent) == 1
    usage["windows"] = _w((20.0, None))
    _tick(r, clock)
    usage["windows"] = _w((99.0, None))
    _tick(r, clock)
    assert len(alerts.sent) == 2


def test_a_used_up_account_is_named_so_after_a_switch_by_hand(rot) -> None:
    r, alerts, clock, usage = rot()
    reset = clock.now + 7200
    usage["windows"] = _w((99.0, reset))
    _tick(r, clock)
    # A person switches to b by hand (`auth b`), and b fills up too.
    conf_p, cred_p = ca._live_files()
    saved_b = ca.saved_accounts()["b"]
    conf_p.write_text(json.dumps({"oauthAccount": saved_b["oauthAccount"]}))
    cred_p.write_text(json.dumps({"claudeAiOauth": saved_b["claudeAiOauth"]}))
    _tick(r, clock)
    text = alerts.sent[-1][1]
    assert text.startswith("host1: b is at 99%")
    assert f"a (used up until {ca._clock_text(reset)})" in text and "b (in use)" in text


def test_a_name_not_saved_is_said_to_be(rot) -> None:
    r, alerts, clock, usage = rot(accounts=("a", "d"))
    usage["windows"] = _w((99.0, None))
    _tick(r, clock)
    assert "d (not saved)" in alerts.sent[0][1]


def test_the_threshold_is_configurable(rot, tmp_path: Path) -> None:
    (tmp_path / "c.env").write_text("AGENTS_ACCOUNTS=a, b\nAGENTS_USAGE_ALERT_AT=95\n")
    cfg = ca.load_config(tmp_path / "c.env")
    assert (cfg.accounts, cfg.alert_at) == (["a", "b"], 95.0)
    assert ca.load_config(tmp_path / "none.env").accounts == []
    for bad in ("high", "0", "150"):
        (tmp_path / "b.env").write_text(f"AGENTS_ACCOUNTS=a\nAGENTS_USAGE_ALERT_AT={bad}\n")
        assert ca.load_config(tmp_path / "b.env").alert_at == 90.0


def test_unknown_usage_alerts_once_at_the_second_failed_read(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = None
    _tick(r, clock)
    assert alerts.sent == []
    for _ in range(5):
        _tick(r, clock)
    assert alerts.sent == [("usage-unknown", "host1: the Claude account's usage has been "
                            "unknown for 5 min; its login may be gone")]
    usage["windows"] = _w((5.0, None))
    _tick(r, clock)
    usage["windows"] = None
    _tick(r, clock)
    assert len(alerts.sent) == 1


def test_unknown_usage_alerts_without_accounts_too(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    usage["windows"] = None
    _tick(w, clock)
    _tick(w, clock)
    assert [e for e, _ in ca.send_alert.sent] == ["usage-unknown"]


def test_a_reply_with_no_plan_window_doesnt_blame_the_login(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = [ca.Window("seven_day_opus", 3.0)]
    _tick(r, clock)
    _tick(r, clock)
    assert alerts.sent == [("usage-unknown", "host1: the Claude account's usage has been unknown "
                            "for 5 min; the reply has no window the supervisor counts")]


def test_no_second_read_until_the_interval(rot) -> None:
    r, alerts, clock, usage = rot()
    reads = []
    r.read = lambda: reads.append(1) or _w((10.0, None))
    _tick(r, clock)
    r.check([])
    r.check([])
    assert len(reads) == 1


def test_email_shaped_names_turn_alerts_off(rot, capsys) -> None:
    r, alerts, clock, usage = rot(accounts=("a", "x@example.com"))
    assert r.cfg.accounts == []
    out = capsys.readouterr().out
    assert "1 name(s)" in out and "example.com" not in out
    usage["windows"] = _w((99.0, None))
    _tick(r, clock)
    assert alerts.sent == []


class _Opener:
    def __init__(self, body=None, exc=None) -> None:
        self.body, self.exc, self.requests = body, exc, []

    def open(self, req, timeout=None):
        self.requests.append(req)
        if self.exc:
            raise self.exc
        import io
        return io.BytesIO(json.dumps(self.body).encode())


def _with_access_token(token: str) -> None:
    conf_p, cred_p = ca._live_files()
    cred = ca.read_json(cred_p)
    cred["claudeAiOauth"]["accessToken"] = token
    cred_p.write_text(json.dumps(cred))


def test_the_read_sends_the_token_in_a_header_only(auth_home: Path) -> None:
    _login(auth_home, "uuid-a", "tok-a")
    _with_access_token("secret-access")
    op = _Opener({"five_hour": {"utilization": 42.0, "resets_at": "2026-12-04T20:00:00Z"},
                  "seven_day": {"utilization": 7, "resets_at": None}, "other": None})
    got = ca.read_usage(op)
    assert got == [ca.Window("five_hour", 42.0, ca._epoch("2026-12-04T20:00:00Z")),
                   ca.Window("seven_day", 7.0, None)]
    req = op.requests[0]
    assert req.full_url == ca.USAGE_URL and "secret-access" not in req.full_url
    assert req.get_header("Authorization") == "Bearer secret-access"
    assert req.get_header("Anthropic-beta") == "oauth-2025-04-20"


def test_a_failed_read_logs_its_type_only(auth_home: Path, capsys) -> None:
    _login(auth_home, "uuid-a", "tok-a")
    _with_access_token("secret-access")
    assert ca.read_usage(_Opener(exc=OSError("refused for secret-access body"))) is None
    out = capsys.readouterr().out
    assert "OSError" in out and "secret" not in out and "body" not in out
    assert ca.read_usage(_Opener({"nothing": 1})) is None


def _token_expires_at(seconds: float) -> None:
    conf_p, cred_p = ca._live_files()
    cred = ca.read_json(cred_p)
    cred["claudeAiOauth"]["expiresAt"] = int(seconds * 1000)
    cred_p.write_text(json.dumps(cred))


def test_a_failed_read_logs_its_http_status_only(auth_home: Path, capsys) -> None:
    import email.message
    _login(auth_home, "uuid-a", "tok-a")
    _with_access_token("secret-access")
    exc = urllib.error.HTTPError(ca.USAGE_URL, 401, "secret-access reason",
                                 email.message.Message(), None)
    assert ca.read_usage(_Opener(exc=exc)) is None
    out = capsys.readouterr().out
    assert "read failed (HTTP 401)" in out and "secret" not in out and "reason" not in out


def test_a_lapsed_access_token_is_not_sent(auth_home: Path, capsys) -> None:
    _login(auth_home, "uuid-a", "tok-a")
    _with_access_token("secret-access")
    _token_expires_at(time.time() - 60)
    op = _Opener({"five_hour": {"utilization": 1.0, "resets_at": None}})
    assert ca.read_usage(op) is ca.TOKEN_EXPIRED
    assert op.requests == []
    out = capsys.readouterr().out
    assert "access token expired" in out and "secret" not in out
    _token_expires_at(time.time() + 3600)
    assert ca.read_usage(op) == [ca.Window("five_hour", 1.0, None)]


def test_a_lapsed_token_keeps_the_last_read_less_the_resets_since(rot) -> None:
    r, alerts, clock, usage = rot()
    reset = clock.now + 3 * ca.USAGE_EVERY_S
    usage["windows"] = _w((100.0, reset), (40.0, clock.now + 86400))
    _tick(r, clock)
    assert r.last_state == 2
    usage["windows"] = ca.TOKEN_EXPIRED
    _tick(r, clock)  # before the reset: still at the limit, not unknown
    assert r.last_state == 2
    for _ in range(4):  # past the five-hour reset: that window is empty
        _tick(r, clock)
    assert r.last_state == 0
    assert [e for e, _ in alerts.sent if e == "usage-unknown"] == []


def test_a_lapsed_token_is_held_to_the_reset_at_a_limit(rot) -> None:
    r, alerts, clock, usage = rot()
    reset = clock.now + 4 * 3600  # the read comes one tick later
    usage["windows"] = _w((100.0, reset), (40.0, clock.now + 86400))
    _tick(r, clock)
    usage["windows"] = ca.TOKEN_EXPIRED
    while clock.now + ca.USAGE_EVERY_S < reset:
        _tick(r, clock)
    assert r.last_state == 2  # well past the hour: still at the limit
    _tick(r, clock)
    assert r.last_state == 0  # reset: the five-hour window is empty
    while clock.now + ca.USAGE_EVERY_S <= reset + ca.SCREEN_RESET_GRACE_S:
        _tick(r, clock)
    assert r.last_state == 0
    _tick(r, clock)
    assert r.last_state == 3
    assert [e for e, _ in alerts.sent if e == "usage-unknown"] == []  # one unknown read so far


def test_a_lapsed_token_at_the_weekly_limit_is_held_to_that_reset(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = _w((30.0, clock.now + 1500), (100.0, clock.now + 3 * 3600))
    _tick(r, clock)
    read_at = clock.now
    usage["windows"] = ca.TOKEN_EXPIRED
    while clock.now + ca.USAGE_EVERY_S <= read_at + 2 * 3600:
        _tick(r, clock)
    assert r.last_state == 2  # the five-hour reset doesn't end the hold


def test_a_lapsed_token_with_both_windows_full_holds_to_the_last_reset(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = _w((100.0, clock.now + 1500), (100.0, clock.now + 3 * 3600))
    _tick(r, clock)
    read_at = clock.now
    usage["windows"] = ca.TOKEN_EXPIRED
    while clock.now + ca.USAGE_EVERY_S <= read_at + 2 * 3600:
        _tick(r, clock)
    assert r.last_state == 2


def test_a_lapsed_token_below_a_limit_is_held_an_hour_only(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = _w((30.0, clock.now + 4 * 3600), (40.0, clock.now + 86400))
    _tick(r, clock)
    read_at = clock.now
    usage["windows"] = ca.TOKEN_EXPIRED
    while clock.now + ca.USAGE_EVERY_S <= read_at + ca.EXPIRED_HOLD_S:
        _tick(r, clock)
    assert r.last_state == 0
    _tick(r, clock)
    assert r.last_state == 3  # another machine could have spent it since


def test_a_lapsed_token_is_never_held_past_the_cap(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = _w((100.0, clock.now + 24 * 3600), (40.0, None))
    _tick(r, clock)
    read_at = clock.now
    usage["windows"] = ca.TOKEN_EXPIRED
    while clock.now + ca.USAGE_EVERY_S <= read_at + ca.EXPIRED_HOLD_MAX_S:
        _tick(r, clock)
    assert r.last_state == 2
    _tick(r, clock)
    assert r.last_state == 3


def test_a_lapsed_token_is_unknown_once_the_last_read_is_old(rot) -> None:
    r, alerts, clock, usage = rot()
    _tick(r, clock)
    usage["windows"] = ca.TOKEN_EXPIRED
    for _ in range(int(ca.EXPIRED_HOLD_S // ca.USAGE_EVERY_S)):
        _tick(r, clock)
    assert r.last_state == 0 and alerts.sent == []
    _tick(r, clock)
    _tick(r, clock)
    assert r.last_state == 3
    assert alerts.sent == [("usage-unknown", "host1: the Claude account's usage has been "
                            "unknown for 5 min; its access token has expired and no agent "
                            "has renewed it")]


def test_the_opener_follows_no_redirect_and_no_proxy(monkeypatch) -> None:
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:1")
    op = ca._usage_opener()
    kinds = {type(h).__name__: h for h in op.handlers}
    assert "_NoRedirect" in kinds and "HTTPRedirectHandler" not in kinds
    # The empty ProxyHandler keeps build_opener's default (which reads
    # https_proxy) out, and adds none of its own.
    assert "ProxyHandler" not in kinds
    assert kinds["_NoRedirect"].redirect_request() is None


def test_the_token_is_never_in_an_alert_or_log(rot, capsys) -> None:
    r, alerts, clock, usage = rot()
    _with_access_token("secret-access")
    usage["windows"] = _w((99.0, None))
    _tick(r, clock)
    usage["windows"] = None
    for _ in range(20):
        _tick(r, clock)
    said = capsys.readouterr().out + "".join(t for _, t in alerts.sent)
    assert "secret" not in said and "tok-" not in said


# --- the usage push (issue #13) ------------------------------------------------------

PUSH_TOKEN = "ab" * 32


class _PushOpener:
    def __init__(self, exc=None) -> None:
        self.exc, self.requests, self.timeouts = exc, [], []

    def open(self, req, timeout=None):
        self.requests.append(req)
        self.timeouts.append(timeout)
        if self.exc:
            raise self.exc
        import io
        return io.BytesIO(b"secret reply body")


def _pusher(tmp_path: Path, monkeypatch, *, accounts=(), url="https://inbox.invalid/push",
            token=PUSH_TOKEN, mode=0o600):
    monkeypatch.setattr(ca, "send_alert", _Alerts())
    tf = tmp_path / "push.token"
    if token is not None:
        tf.write_text(token + "\n")
        tf.chmod(mode)
    cfg = _cfg(tmp_path, accounts=list(accounts), push_url=url, push_token_file=tf)
    usage = {"windows": _w((10.0, None))}
    clock = _Clock()
    op = _PushOpener()
    w = ca.UsageWatch(cfg, read=lambda: usage["windows"], clock=clock, push_opener=op)
    return w, op, clock, usage


def _pushed(op) -> list[dict]:
    return [json.loads(r.data) for r in op.requests]


def test_each_read_pushes_its_state_without_accounts(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    for windows in (_w((10.0, None)), _w((98.0, None), (5.0, None)), _w((100.0, None)), None):
        usage["windows"] = windows
        _tick(w, clock)
    assert [p["state"] for p in _pushed(op)] == [0, 1, 2, 3]
    assert [set(p) - {"generated", "state"} for p in _pushed(op)] == [
        set(), {"window"}, {"window"}, set()]  # no reset given here
    assert _pushed(op)[0]["generated"] == int(clock.now - 3 * ca.USAGE_EVERY_S)
    req = op.requests[0]
    assert req.get_method() == "POST" and req.full_url == "https://inbox.invalid/push"
    assert req.get_header("Authorization") == f"Bearer {PUSH_TOKEN}"
    assert req.get_header("Content-type") == "application/json"
    assert req.get_header("User-agent") == "claude-agents"
    assert PUSH_TOKEN not in req.full_url and op.timeouts == [10.0] * 4


def test_the_mark_follows_the_alert_setting(tmp_path: Path, monkeypatch) -> None:
    assert ca.usage_state(_w((89.9, None)), 90.0) == 0
    assert ca.usage_state(_w((90.0, None)), 90.0) == 1
    assert ca.usage_state(_w((20.0, None), (100.0, None)), 90.0) == 2
    assert ca.usage_state(None, 90.0) == 3


def _reply_shape(five=10.0, week=10.0, opus=None, sonnet=None, credits=None,
                 credits_on=True, can_pay="yes", reached=False, **other):
    """A reply of the shape read on 2026-12-16 (the fields that matter and the
    lists that don't; figures made up). five=None: a seat with no 5-hour window."""
    body = {"five_hour": None if five is None else {"utilization": five,
                                                    "resets_at": "2026-12-16T15:00:00Z"},
            "seven_day": {"utilization": week, "resets_at": "2026-12-20T08:00:00Z"},
            "seven_day_oauth_apps": None,
            "seven_day_opus": None if opus is None else {"utilization": opus,
                                                         "resets_at": "2026-12-20T08:00:00Z"},
            "seven_day_sonnet": None if sonnet is None else {"utilization": sonnet,
                                                             "resets_at": None},
            "extra_usage": {"is_enabled": credits_on, "monthly_limit": 5000,
                            "used_credits": 0 if credits is None else credits * 50,
                            "utilization": credits, "credits_can_pay": can_pay,
                            "spend_limit_reached": reached},
            "limits": [{"group": "weekly", "kind": "weekly_all", "percent": week}],
            "spend": {"percent": 0, "enabled": credits_on},
            "member_dashboard_available": True}
    body.update(other)
    return body


def _assess(auth_home: Path, **kw) -> "ca.Usage":
    _login(auth_home, "uuid-a", "tok-a")
    _with_access_token("secret-access")
    return ca.assess_usage(ca.read_usage(_Opener(_reply_shape(**kw))), 98.0)


def test_only_the_plan_windows_stop_work(auth_home: Path) -> None:
    # The credits cap full while the plan has room: work goes on, so ok.
    assert _assess(auth_home, credits=100.0).state == 0
    # A plan window full and no usage credits to fall back on: at the limit.
    assert _assess(auth_home, five=100.0, credits_on=False).state == 2
    assert _assess(auth_home, week=100.0, credits=None, credits_on=False).state == 2
    # Both full: at the limit.
    u = _assess(auth_home, week=100.0, credits=100.0)
    assert (u.state, u.window, u.top) == (2, "seven_day", 100.0)
    # A per-model window full by itself: ok (it's named in the log, below).
    assert _assess(auth_home, opus=100.0, sonnet=100.0).state == 0
    # A plan window at the mark: near.
    assert _assess(auth_home, five=98.0).state == 1


def test_a_full_plan_window_with_usage_credits_left_is_near(auth_home: Path) -> None:
    u = _assess(auth_home, five=100.0, credits=12.0)
    assert u.state == 1 and u.on_credits and u.on_credits.used == 12.0


def test_credits_count_only_while_they_can_pay(auth_home: Path) -> None:
    full = {"five": None, "week": 100.0}  # a seat with no 5-hour window
    # No limit of their own: no percentage, and they pay.
    u = _assess(auth_home, **full)
    assert (u.state, u.window, u.on_credits.used) == (1, "seven_day", None)
    for cannot in ({"credits_on": False}, {"can_pay": "no"}, {"reached": True},
                   {"credits": 100.0}):
        assert _assess(auth_home, **full, **cannot).state == 2, cannot
    assert _assess(auth_home, five=None, week=90.0, credits_on=False, can_pay="no").state == 0


def test_no_plan_window_in_the_reply_is_unknown_never_ok(auth_home: Path) -> None:
    _login(auth_home, "uuid-a", "tok-a")
    _with_access_token("secret-access")
    w = ca.read_usage(_Opener({"seven_day_opus": {"utilization": 3.0, "resets_at": None},
                               "extra_usage": {"is_enabled": True, "utilization": 1.0}}))
    assert w and ca.assess_usage(w, 98.0).state == 3
    assert ca.usage_state(None, 98.0) == 3


def test_windows_are_logged_on_a_change_of_state_and_unknown_names_once(
        auth_home: Path, monkeypatch, capsys) -> None:
    w, op, clock, usage = _pusher(auth_home, monkeypatch)
    _login(auth_home, "uuid-a", "tok-a")
    _with_access_token("secret-access")
    windows = ca.read_usage(_Opener(_reply_shape(opus=100.0, credits=5.0, seven_day_new={"utilization": 100})))
    usage["windows"] = windows
    for _ in range(3):
        _tick(w, clock)
    out = capsys.readouterr().out
    assert out.count("usage: state 0: five_hour 10% (resets 2026-12-16 15:00Z)") == 1
    assert "seven_day_opus 100%" in out and "extra_usage" in out
    assert out.count("'seven_day_new' isn't known") == 1
    assert "secret" not in out and [p["state"] for p in _pushed(op)] == [0, 0, 0]
    usage["windows"] = ca.read_usage(_Opener(_reply_shape(five=100.0, credits_on=False)))
    _tick(w, clock)
    assert "usage: state 2: five_hour 100%" in capsys.readouterr().out


def test_windows_are_logged_as_they_fill_near_the_limit_and_hourly_otherwise(
        auth_home: Path, monkeypatch, capsys) -> None:
    w, _, clock, usage = _pusher(auth_home, monkeypatch)
    _login(auth_home, "uuid-a", "tok-a")

    def lines(week: float | None, n: int = 1) -> int:
        usage["windows"] = None if week is None else _w((week, None))
        capsys.readouterr()
        for _ in range(n):
            _tick(w, clock)
        return capsys.readouterr().out.count("usage: state")

    alert = w.cfg.alert_at
    assert lines(10.0) == 1
    hour = round(ca.USAGE_LOG_EVERY_S / ca.USAGE_EVERY_S)
    assert lines(alert - 2, hour - 1) == 0  # ok: a rise alone isn't logged
    assert lines(alert - 2) == 1            # an hour after the last line
    assert lines(alert) == 1                # near
    assert lines(alert + 0.5, 2) == 0
    assert lines(alert + 1.0, 2) == 1       # a whole percent since the last line
    assert lines(alert + 1.0, hour) == 1
    assert lines(None, 3 * hour) == 1       # failed reads: once, never repeated
    assert lines(100.0, 2) == 1


def test_the_alert_says_when_work_runs_on_usage_credits(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = _w((100.0, None)) + [ca.Window("extra_usage", 40.0, None, True)]
    _tick(r, clock)
    [(event, text)] = alerts.sent
    assert text.startswith("host1: a is at 100% of its 5-hour window; the agents now draw "
                           "on usage credits (40% used). Saved accounts:")


def test_a_per_model_window_alone_never_alerts(rot) -> None:
    r, alerts, clock, usage = rot()
    usage["windows"] = _w((10.0, None)) + [ca.Window("seven_day_opus", 100.0, None)]
    _tick(r, clock)
    assert alerts.sent == []


def test_it_pushes_at_most_once_a_minute(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    w.push(0, 1000.0)
    w.push(1, 1059.0)
    w.push(2, 1060.0)
    assert [p["state"] for p in _pushed(op)] == [0, 2]


def test_no_token_file_means_no_push_logged_once(tmp_path: Path, monkeypatch, capsys) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch, token=None)
    for _ in range(3):
        _tick(w, clock)
    assert op.requests == []
    assert capsys.readouterr().out.count("not pushing") == 1


def test_a_token_others_can_read_or_not_hex_is_refused(tmp_path: Path, monkeypatch,
                                                       capsys) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch, mode=0o644)
    _tick(w, clock)
    (tmp_path / "x").mkdir()
    w2, op2, clock2, _ = _pusher(tmp_path / "x", monkeypatch, token="not-a-token")
    _tick(w2, clock2)
    out = capsys.readouterr().out
    assert op.requests == [] and op2.requests == []
    assert "mode 600" in out and "64 hex" in out and PUSH_TOKEN not in out


def test_a_fixed_token_file_is_picked_up_without_a_restart(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch, token=None)
    _tick(w, clock)
    tf = w.cfg.push_token_file
    tf.write_text(PUSH_TOKEN)
    tf.chmod(0o600)
    _tick(w, clock)
    assert len(op.requests) == 1


def test_a_failed_push_logs_its_type_only(tmp_path: Path, monkeypatch, capsys) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    op.exc = OSError(f"refused {PUSH_TOKEN} with a reply body")
    _tick(w, clock)
    out = capsys.readouterr().out
    assert "usage push: failed (OSError)" in out
    assert PUSH_TOKEN not in out and "reply" not in out


def test_a_plain_http_push_url_turns_the_push_off(tmp_path: Path, monkeypatch, capsys) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch, url="http://inbox.invalid/push")
    _tick(w, clock)
    assert op.requests == [] and "isn't https://" in capsys.readouterr().out


def test_the_push_carries_no_account_name(rot, tmp_path: Path, monkeypatch) -> None:
    r, alerts, clock, usage = rot()
    tf = tmp_path / "push.token"
    tf.write_text(PUSH_TOKEN)
    tf.chmod(0o600)
    r.cfg.push_url, r.cfg.push_token_file = "https://inbox.invalid/push", tf
    r.push_opener = op = _PushOpener()
    usage["windows"] = _w((99.0, None))
    _tick(r, clock)
    assert [p["state"] for p in _pushed(op)] == [1]
    assert alerts.sent and alerts.sent[0][0] == "usage-high"
    assert b"uuid-" not in op.requests[0].data and b'"a"' not in op.requests[0].data


def test_the_push_settings_load_from_the_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    conf = tmp_path / "config.env"
    conf.write_text("AGENTS_USAGE_PUSH_URL=https://inbox.invalid/push\n"
                    "AGENTS_USAGE_PUSH_TOKEN_FILE=~/t/push.token\n")
    cfg = ca.load_config(conf)
    assert cfg.push_url == "https://inbox.invalid/push"
    assert cfg.push_token_file == tmp_path / "t/push.token"
    assert "AGENTS_USAGE_PUSH_URL" not in cfg.session_env


# Claude Code 2.1.33x draws the account dialog unnumbered: only the
# arrow keys and Enter choose, and the footer is new too.
RULE = "─" * 60 + "\n"
NEW_DIALOG = (" ⏺ earlier work\n\n" + RULE +
              "  This session belongs to another account\n\n"
              "  Started as    old@example.com\n"
              "  Logged in as  new@example.com\n\n"
              "  ❯ Exit Claude Code\n"
              "    Change login\n"
              "    Copy to new@example.com and continue\n"
              "    Continue, and don't ask again for old@example.com → new@example.com\n\n\n"
              "  Enter to confirm · Esc to exit\n")


def _cursor_on(screen: str, words: str) -> str:
    """The same dialog with the cursor moved to the choice starting ``words``."""
    lines = [("    " + line.lstrip(" ❯")) if line.lstrip().startswith("❯") else line
             for line in screen.split("\n")]
    return "\n".join(("  ❯ " + line.strip()) if line.strip().startswith(words) else line
                     for line in lines)


NEW_AT_DONT_ASK = _cursor_on(NEW_DIALOG, "Continue, and")
NEW_NO_DONT_ASK = NEW_DIALOG.replace(
    "    Continue, and don't ask again for old@example.com → new@example.com\n", "")


# Claude Code 2.1.33x: a ▔ rule, and the footer in lower case.
LOWER_DIALOG = ("← xmpp: someone in a room: From: someone 21:44:45Z…\n"
                "  ⎿  You've hit your org's monthly spend limit\n\n"
                + "▔" * 60 + "\n"
                "  This session belongs to another account\n\n"
                "  Started as    old@example.com (Org)\n"
                "  Logged in as  new@example.com (Org)\n\n"
                "  ❯ Exit Claude Code\n"
                "    Change login\n"
                "    Copy to new@example.com (Org) and continue\n"
                "    Continue, and don't ask again for old@example.com (Org) → "
                "new@example.com (Org)\n\n\n"
                "  enter to confirm · esc to exit\n")


def test_the_account_dialog_with_a_lower_case_footer_is_seen() -> None:
    block = ca.account_dialog(LOWER_DIALOG)
    assert block is not None and block[0] == "This session belongs to another account"
    assert block[ca._choice(block, ca.DONT_ASK)].startswith("Continue, and don't ask again")


def test_settle_answers_the_dialog_with_a_lower_case_footer(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    at_dont_ask = _cursor_on(LOWER_DIALOG, "Continue, and")
    panes = _Panes(monkeypatch, {a.sid: [LOWER_DIALOG, at_dont_ask, "> \n", BACK]})
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert ok, lines
    assert [k for _, k in panes.keys][:2] == [("Down", "Down", "Down"), ("Enter",)]
    assert panes.stopped == [a.sid]
    assert lines == [f"Builder ({a.sid}): remote control yes; back at work, woken"]


def test_settle_names_an_account_dialog_it_cant_read(home: Path, monkeypatch) -> None:
    """A dialog shape not seen before is reported as the account dialog,
    not as "a screen with no remote control", and gets no keystroke."""
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    odd = LOWER_DIALOG.replace("enter to confirm · esc to exit", "⏎ pick one")
    panes = _Panes(monkeypatch, {a.sid: [odd]})
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert not ok
    assert panes.keys == []
    assert "an account dialog it couldn't read" in lines[0]


def test_the_unnumbered_account_dialog_is_seen_and_its_choices_found() -> None:
    block = ca.account_dialog(NEW_DIALOG)
    assert block is not None and block[0] == "This session belongs to another account"
    assert block[ca._choice(block, ca.DONT_ASK)].startswith("Continue, and don't ask again")
    assert block[ca._choice(block, ca.COPY)].startswith("Copy to new@example.com")
    assert ca.waiting_prompt(NEW_DIALOG).startswith("This session belongs to another account")
    # Quoted in the conversation, with the prompt below it: not a dialog.
    assert ca.account_dialog("⏺ It showed:\n" + NEW_DIALOG + "\n> \n  ? for shortcuts\n") is None


def test_the_account_dialog_under_an_upper_block_rule_is_seen() -> None:
    # The rule above the dialog can be ▔, with the conversation above it:
    # the block must start at that rule, not at the conversation.
    screen = ("  ⎿  You've hit your limit\n" * 3 +
              NEW_DIALOG.replace(RULE, "▔" * 60 + "\n"))
    block = ca.account_dialog(screen)
    assert block is not None and block[0] == "This session belongs to another account"
    assert block[ca._choice(block, ca.DONT_ASK)].startswith("Continue, and don't ask again")


def test_settle_moves_the_cursor_to_dont_ask_then_confirms(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    panes = _Panes(monkeypatch, {a.sid: [NEW_DIALOG, NEW_AT_DONT_ASK, "> \n", BACK]})
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert ok, lines
    assert [k for _, k in panes.keys][:2] == [("Down", "Down", "Down"), ("Enter",)]
    assert panes.stopped == [a.sid]                    # once, so remote control starts
    assert panes.keys[-1] == (a.sid, ("Enter",)) and panes.keys[-2][1] == (ca.WAKE,)
    assert lines == [f"Builder ({a.sid}): remote control yes; back at work, woken"]


def test_settle_never_presses_enter_before_the_cursor_is_seen_on_the_choice(
        home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    panes = _Panes(monkeypatch, {a.sid: [NEW_DIALOG]})   # the cursor never moves
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert not ok
    assert all(k[0] == "Down" for _, k in panes.keys) and len(panes.keys) == ca.MOVES + 1
    assert ca.read_json(a.json_path)["stopped"] is True
    assert "couldn't move the account dialog's cursor" in lines[0]


def test_settle_moves_to_copy_when_there_is_no_dont_ask(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    _conversation(a.real, a.sid, age=60)
    new = str(uuid.uuid4())
    at_copy = _cursor_on(NEW_NO_DONT_ASK, "Copy to")
    panes = _Panes(monkeypatch, {a.sid: [NEW_NO_DONT_ASK, at_copy, "> \n"], new: [BACK]})
    _copying(monkeypatch, panes, a, new, key="Enter")
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert ok, lines
    assert [k for _, k in panes.keys][:2] == [("Down", "Down"), ("Enter",)]
    assert (cfg.root / f"{new}.json").exists()


def test_settle_confirms_an_unnumbered_go_back_continue(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    confirm = (RULE + "  Continue under the new account?\n\n  ❯ Go Back\n    Continue\n\n"
               "  Enter to confirm · Esc to exit\n")
    at_continue = confirm.replace("❯ Go Back\n    Continue", "  Go Back\n  ❯ Continue")
    panes = _Panes(monkeypatch, {a.sid: [NEW_AT_DONT_ASK, confirm, at_continue, "> \n", BACK]})
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert ok, lines
    assert [k for _, k in panes.keys][:3] == [("Enter",), ("Down",), ("Enter",)]


def test_settle_stops_when_the_confirmation_cursor_never_reaches_continue(
        home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    confirm = (RULE + "  Continue under the new account?\n\n  ❯ Go Back\n    Continue\n\n"
               "  Enter to confirm · Esc to exit\n")
    panes = _Panes(monkeypatch, {a.sid: [NEW_AT_DONT_ASK, confirm]})  # the cursor never moves
    lines, ok = ca.settle([a], clock=panes.clock, sleep=panes.sleep)
    assert not ok
    keys = [k for _, k in panes.keys]
    assert keys[0] == ("Enter",)                       # the account dialog's choice
    assert all(k == ("Down",) for k in keys[1:]) and len(keys) == 1 + ca.MOVES + 1
    assert ca.read_json(a.json_path)["stopped"] is True
    assert "couldn't move the confirmation's cursor" in lines[0]


def test_the_unnumbered_dialog_outside_a_switch_stops_the_agent(auth_home: Path,
                                                                monkeypatch) -> None:
    cfg = _cfg(auth_home, alert_cmd="true", host="host1")
    a = _agent(auth_home, "reviewer")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    monkeypatch.setattr(ca, "screen", lambda sid: NEW_DIALOG)
    assert ca.Supervisor(cfg)._account_dialog(a)
    assert alerts.sent[0][0] == "account-dialog"


def test_an_unnumbered_permission_dialog_counts_as_waiting() -> None:
    text = (RULE + "  Bash command\n\n    rm -rf build\n\n  Do you want to proceed?\n"
            "  ❯ Yes\n    No, and tell Claude what to do differently\n\n"
            "  Enter to confirm · Esc to exit\n")
    assert "rm -rf build" in ca.waiting_prompt(text)
    assert ca.waiting_prompt("⏺ done\n\n> \n  ? for shortcuts\n") is None


# --- reporting a switch --------------------------------------------------------------


def test_switch_kind_uses_fixed_words_only() -> None:
    assert ca.switch_kind("back at work, woken", None) == "back"
    assert ca.switch_kind("back at work, woken", None, copied=True) == "back, on a copy"
    assert ca.switch_kind("stopped: moving it to its copy x failed (e)", None) == "stopped: copy-failed"
    assert ca.switch_kind("stopped: couldn't move the confirmation's cursor", None) == "stopped: cursor"
    assert ca.switch_kind("stopped: Claude Code's account dialog offers neither", None) == \
        "stopped: no-choice"
    assert ca.switch_kind(None, None) == "stuck: not-running"
    assert ca.switch_kind(None, LOWER_DIALOG) == "stuck: account-dialog"
    odd = LOWER_DIALOG.replace("enter to confirm · esc to exit", "⏎ pick one")
    assert ca.switch_kind(None, odd) == "stuck: unread-account-dialog"
    assert ca.switch_kind(None, "⏺ working\n\n> \n  ? for shortcuts\n") == "stuck: no-remote-control"
    secret = " Allow this command?\n  cat ~/private/plan.md\n ❯ 1. Yes\n   2. No\n Esc to cancel\n"
    assert ca.switch_kind(None, secret) == "stuck: dialog"   # the screen's text never appears


def test_settle_reports_each_agents_kind(home: Path, monkeypatch) -> None:
    cfg = _cfg(home)
    a = ca.create(cfg, "Builder")
    panes = _Panes(monkeypatch, {a.sid: [LOWER_DIALOG, _cursor_on(LOWER_DIALOG, "Continue, and"),
                                         "> \n", BACK]})
    kinds: list = []
    ca.settle([a], clock=panes.clock, sleep=panes.sleep, kinds=kinds)
    assert kinds == [("Builder", "back")]


def test_a_failed_switch_is_recorded_alerted_and_listed(home: Path, monkeypatch, capsys) -> None:
    cfg = _cfg(home, alert_cmd="true", host="host1")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    ca.report_switch(cfg, [("A", "back"), ("B", "stuck: account-dialog")], ok=False)
    event, text = alerts.sent[0]
    assert event == "switch"
    assert "1 of 2 back; needs a hand" in text and "B: stuck: account-dialog" in text
    rec = ca.read_json(ca.state_dir() / ca.LAST_SWITCH_FILE)
    assert rec["ok"] is False and rec["agents"] == {"A": "back", "B": "stuck: account-dialog"}
    assert (ca.state_dir() / ca.LAST_SWITCH_FILE).stat().st_mode & 0o777 == 0o600
    ca.create(cfg, "A")
    monkeypatch.setattr(ca, "pane", lambda sid: None)
    ca.cmd_list(cfg, None)
    out = capsys.readouterr().out
    assert "1 of 2 back" in out and "  B: stuck: account-dialog" in out


def test_a_clean_switch_alerts_one_line(home: Path, monkeypatch) -> None:
    cfg = _cfg(home, alert_cmd="true", host="host1")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    ca.report_switch(cfg, [("A", "back"), ("B", "back")], ok=True)
    assert alerts.sent == [("switch", alerts.sent[0][1])]
    assert "2 of 2 back" in alerts.sent[0][1] and "\n" not in alerts.sent[0][1]


# Claude Code 2.1.346's Remote Control panel, as a stuck agent's screen showed
# it (12-13): what /remote-control draws in a session already connected.
RC_PANEL_SCREEN = ("● Done.\n\n"
                   "▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔\n"
                   "  Remote Control\n"
                   "  This session is available in the Claude mobile app and at\n"
                   "  https://claude.ai/code/session_01AbCdEf\n"
                   "    Disconnect this session\n"
                   "    Show QR code\n"
                   "  ❯ Continue\n"
                   "  esc to close\n")


def test_the_remote_control_panel_is_a_dialog_and_is_named() -> None:
    assert ca.waiting_prompt(RC_PANEL_SCREEN)  # its footer used to hide it
    assert ca.rc_panel(RC_PANEL_SCREEN)
    assert ca.account_dialog(RC_PANEL_SCREEN) is None
    # Quoted in the conversation, with the prompt below, it isn't one.
    assert ca.rc_panel(RC_PANEL_SCREEN + "\n────────────\n❯ \n  ? for shortcuts\n") is None
    # A dialog with only one of its choices isn't it either.
    assert ca.rc_panel(RC_PANEL_SCREEN.replace("Show QR code", "Show the code")) is None


def test_any_key_to_verb_footer_is_a_footer() -> None:
    for footer in ("esc to close", "Esc to dismiss", "enter to select · esc to go back",
                   "Esc to cancel · Tab to amend"):
        screen = "▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔\n  A question\n  ❯ Yes\n    No\n  " + footer + "\n"
        assert ca.dialog_block(screen), footer


@pytest.mark.parametrize("status", [
    "  ⏵⏵ auto mode on (shift+tab to cycle)",
    "  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt",
    "  Tab to cycle",
    "  shift+enter to add a newline",
])
def test_an_idle_or_working_screen_with_text_in_the_prompt_is_not_a_dialog(status) -> None:
    """The prompt's "❯ text" line looks like a choice, and the status line
    below it like a footer: neither makes the screen a dialog."""
    screen = IDLE.replace("❯ \n", "❯ a message being typed\n").replace(
        "  ⏵⏵ auto mode on (shift+tab to cycle)", status)
    assert ca.dialog_block(screen) is None
    assert ca.waiting_prompt(screen) is None
    working = ("✻ Thinking… (esc to interrupt)\n" + screen)
    assert ca.dialog_block(working) is None


def test_the_remote_control_panel_is_closed_with_esc(home: Path, monkeypatch, no_tmux) -> None:
    a = _agent(home, "reviewer")
    started = int((time.time() - 3600) * 1000)
    monkeypatch.setattr(ca, "live_session", lambda pid: {"sessionId": a.sid, "status": "idle",
                                                        "startedAt": started})
    shown = [RC_PANEL_SCREEN]
    monkeypatch.setattr(ca, "screen", lambda name: shown[0])
    sup = ca.Supervisor(_cfg(home))
    esc = ("send-keys", "-t", f"={a.sid}:", "Escape")
    sup._close_rc_panel(a, ca.Pane(False, 1, ""))
    assert no_tmux.count(esc) == 1
    assert sup.rc_up[a.sid] == started  # the panel says Remote Control is up
    shown[0] = "● Done.\n────────\n❯ \n  ? for shortcuts\n"
    sup._close_rc_panel(a, ca.Pane(False, 1, ""))
    assert no_tmux.count(esc) == 1  # nothing else is ever pressed
    shown[0] = RC_PANEL_SCREEN
    (ca.state_dir()).mkdir(parents=True, exist_ok=True)
    ca.mark_switching(True)
    sup._close_rc_panel(a, ca.Pane(False, 1, ""))
    assert no_tmux.count(esc) == 1  # `auth`'s settle owns the screens during a switch


def test_an_active_record_older_than_the_tail_is_not_never_up(home: Path, monkeypatch) -> None:
    """A 4 GB transcript's only "active" line, written 6 s after the start,
    was out of the 2 MB tail hours later: Remote Control read as never up,
    and /remote-control (which opens the panel) was typed at every idle."""
    a = _agent(home, "reviewer")
    started = time.time() - 7200
    since_ms = int(started * 1000)
    # The tail holds only records written well after the start, none about RC.
    _record(a, *({"type": "user", "message": "x", "timestamp": _iso(started + 3000 + i)}
                 for i in range(3)))
    lines = (ca.project_dir(a.real) / f"{a.sid}.jsonl").read_text().splitlines()
    assert not ca._tail_reaches(lines, since_ms)
    assert ca.rc_active_record(a.real, a.sid, since_ms)  # unknown, so not "down"
    # Once the tail reaches back past the start, no record does mean never up.
    f = ca.project_dir(a.real) / f"{a.sid}.jsonl"
    f.write_text(json.dumps({"type": "user", "timestamp": _iso(started - 10)}) + "\n"
                 + f.read_text())
    assert not ca.rc_active_record(a.real, a.sid, since_ms)


def test_a_session_seen_with_the_panel_is_not_typed_into(home: Path, monkeypatch,
                                                         no_tmux) -> None:
    a = _agent(home, "reviewer")
    started = time.time() - ca.RC_START_S - 60
    live = {"sessionId": a.sid, "name": "reviewer", "status": "idle",
            "startedAt": int(started * 1000)}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    monkeypatch.setattr(ca, "screen", lambda name: "")
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    _record(a, {"type": "user", "timestamp": _iso(started - 10)})  # tail reaches the start
    sup = ca.Supervisor(_cfg(home))
    sup.rc_up[a.sid] = live["startedAt"]
    typed = ("send-keys", "-t", f"={a.sid}:", "-l", "/remote-control")
    for _ in range(3):
        sup._follow(a, ca.Pane(False, 1, ""))
        clock[0] += ca.RC_CONFIRM_S
    assert typed not in no_tmux


def test_a_status_line_after_the_queue_does_not_hide_it(home: Path) -> None:
    """Behind the Remote Control panel the transcript took system lines after
    the queued messages, and the not-answering alert stopped seeing them."""
    a = _agent(home, "reviewer")
    t = time.time() - 1800
    _record(a, {"type": "queue-operation", "operation": "enqueue", "timestamp": _iso(t)},
            {"type": "queue-operation", "operation": "enqueue", "timestamp": _iso(t + 60)},
            _rc("/remote-control is active · Continue here", t + 120, subtype="bridge_status"))
    assert ca.unanswered_since(a.real, a.sid) == pytest.approx(t, abs=1)
    _record(a, {"type": "user", "timestamp": _iso(t + 200)})
    assert ca.unanswered_since(a.real, a.sid) is None  # read


# --- spend and usage limits ------------------------------------------------------------

SPEND = ("⏺ Working on it.\n"
         "  ⎿  Org spend limit reached · Your weekly limit resets Dec 17 at 12:00 AM\n\n"
         + "─" * 40 + "\n> \n" + "─" * 40 + "\n  ? for shortcuts\n")
# Claude Code 2.1.348's screen with no login (captured in an empty home, 120
# columns): as it starts, and after a message.
_SIGNED_OUT_FOOTER = ("  ⏵⏵ auto mode on (shift+tab to cycle)" + " " * 54
                      + "Not logged in · run /login\n")
SIGNED_OUT_IDLE = "─" * 120 + "\n❯\xa0\n" + "─" * 120 + "\n" + _SIGNED_OUT_FOOTER
SIGNED_OUT = ("❯ hello\n  ⎿ \xa0Not logged in · Please run /login\n\n" + "─" * 120
              + "\n❯\xa0Once fixed, resend your message\n" + "─" * 120 + "\n"
              + _SIGNED_OUT_FOOTER)
USAGE_HIT = "  ⎿  You've hit your limit · resets 3pm (UTC)\n\n> \n  ? for shortcuts\n"


@pytest.mark.parametrize("text, kind", [
    (SPEND, "spend-limit"),
    (USAGE_HIT, "usage-limit"),
    ("  ⎿  Claude usage limit reached. Your limit will reset at 5pm.\n> \n", "usage-limit"),
    ("5-hour limit reached ∙ resets 3pm\n> \n", "usage-limit"),
    ("  ⎿  API Error: spend limit reached\n", "spend-limit"),
    ("  ⎿  You've hit your org's monthly spend limit\n\n> \n", "spend-limit"),
    ("  ⎿  API Error: You've hit your org's monthly spend limit\n> \n", "spend-limit"),
    ("  ⎿  You have hit your spend limit\n> \n", "spend-limit"),
    # Quoted in a reply, mid-sentence, it isn't the notice.
    ("⏺ The log says org spend limit reached, so I waited.\n> \n", None),
    # Older than the last LIMIT_LINES lines above the prompt: past.
    ("  ⎿  Org spend limit reached\n" + "⏺ more work\n" * 31 + "> \n", None),
    # Below the prompt is the footer, not a reply.
    ("> \n  ⎿  Org spend limit reached\n", None),
    # A login that is gone: the texts Claude Code 2.1.347 shows.
    (SIGNED_OUT, "sign-in"),
    (SIGNED_OUT_IDLE, "sign-in"),
    (SIGNED_OUT.replace(_SIGNED_OUT_FOOTER, ""), "sign-in"),
    ("❯ see why it says Not logged in · run /login\n", None),
    # Several notices: the newest one holds.
    ("  ⎿  Not logged in · Please run /login\n  ⎿  Org spend limit reached\n> \n", "spend-limit"),
    ("  ⎿  Org spend limit reached\n  ⎿  Login expired · Please run /login\n> \n", "sign-in"),
    ("⏺ Login expired · Please run /login\n> \n", "sign-in"),
    ("  ⎿  Login expired · Run /login to sign in again, or re-authenticate\n> \n", "sign-in"),
    ("  ⎿  OAuth token revoked · Please run /login\n> \n", "sign-in"),
    ("  ⎿  Login reached its time limit · Please run /login\n> \n", "sign-in"),
    ("  ⎿  Please run /login · API Error: 401\n> \n", "sign-in"),
    ("⏺ The log says Not logged in · Please run /login, so I waited.\n> \n", None),
    ("  ⎿  Session expired. Please run /login to sign in again.\n> \n", "sign-in"),
    ("  ⎿  Not logged in · Please run /login in Claude Code in a terminal\n> \n", "sign-in"),
    # Quoted, and wrapped so that the quote starts a line.
    ("⏺ Open any agent's session; if it says\n  Please run /login, sign in.\n> \n", None),
    ("⏺ Open any agent's session; if it says\n  Please run /login\n> \n", None),
    ("⏺ The screen said\n  Not logged in · Please run /login, so I waited.\n> \n", None),
    ("⏺ Not logged in to the registry, so I skipped it.\n> \n", None),
    ("> \n", None),
    (None, None),
])
def test_limit_kind_reads_only_the_notice_above_the_prompt(text, kind) -> None:
    assert ca.limit_kind(text) == kind


def test_switch_kind_names_a_limit() -> None:
    assert ca.switch_kind(None, SPEND) == "stuck: spend-limit"
    assert ca.switch_kind(None, USAGE_HIT) == "stuck: usage-limit"


def test_a_limit_alerts_once_per_change_in_fixed_words(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    sup._limit(agent, "spend-limit")
    sup._limit(agent, "spend-limit")
    assert alerts.sent == [("limit", "Builder on host1 is stuck: spend-limit")]
    sup._limit(agent, "usage-limit")
    sup._limit(agent, None)
    sup._limit(agent, None)
    assert [t for _, t in alerts.sent[1:]] == ["Builder on host1 is stuck: usage-limit",
                                               "Builder on host1 is past its usage-limit"]
    assert sup.limits == {}


def test_the_first_signed_out_agent_alerts_and_isnt_a_limit(home: Path, monkeypatch) -> None:
    assert ca.switch_kind(None, SIGNED_OUT) == "stuck: sign-in"
    sup, agent, alerts = _watcher(home, monkeypatch)
    monkeypatch.setattr(ca, "pane", lambda sid: ca.Pane(False, 1, ""))
    monkeypatch.setattr(ca, "screen", lambda sid: SIGNED_OUT)
    monkeypatch.setattr(ca, "live_session", lambda pid: {})
    seen = []
    monkeypatch.setattr(sup.usage_watch, "check",
                        lambda agents, at_limit=False, sign_in=False: seen.append(at_limit))
    for name in ("_account_dialog", "_close_rc_panel", "_follow"):
        monkeypatch.setattr(sup, name, lambda *a, **k: False)
    sup.tick()
    sup.tick()
    assert alerts.sent == [("sign-in", "Builder on host1 is stuck: sign-in")]
    assert seen == [False, False]  # the push says what the read says (3), not "at a limit"
    sup._limit(agent, None)
    assert alerts.sent[1:] == [("sign-in", "Builder on host1 is past its sign-in")]


def test_the_event_names_what_the_agent_is_stuck_at_now(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    for kind in ("sign-in", "usage-limit", "sign-in", None):
        sup._limit(agent, kind)
    assert alerts.sent == [("sign-in", "Builder on host1 is stuck: sign-in"),
                           ("limit", "Builder on host1 is stuck: usage-limit"),
                           ("sign-in", "Builder on host1 is stuck: sign-in"),
                           ("sign-in", "Builder on host1 is past its sign-in")]


def test_a_failed_limit_alert_is_sent_again(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch, ok=False)
    sup._limit(agent, "spend-limit")
    alerts.ok = True
    sup._limit(agent, "spend-limit")
    assert len(alerts.sent) == 2 and sup.limits_said[agent.sid] == "spend-limit"


def test_the_tick_tracks_limits_and_tells_the_usage_push(home: Path, monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    monkeypatch.setattr(ca, "pane", lambda sid: ca.Pane(False, 1, ""))
    monkeypatch.setattr(ca, "screen", lambda sid: SPEND)
    monkeypatch.setattr(ca, "live_session", lambda pid: {})
    seen = []
    monkeypatch.setattr(sup.usage_watch, "check",
                        lambda agents, at_limit=False, sign_in=False: seen.append(at_limit))
    for name in ("_account_dialog", "_close_rc_panel", "_follow"):
        monkeypatch.setattr(sup, name, lambda *a, **k: False)
    sup.tick()
    sup.tick()
    assert seen == [False, True]  # the push reads last tick's screens
    assert sup.limits == {agent.sid: "spend-limit"}
    assert ("limit", "Builder on host1 is stuck: spend-limit") in alerts.sent


def test_an_agent_at_a_limit_pushes_state_2(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    usage["windows"] = _w((10.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)
    usage["windows"] = None
    clock.now += ca.USAGE_EVERY_S
    for _ in range(ca.SCREEN_READ_TRIES):
        w.check([], at_limit=True)
        clock.now += ca.SCREEN_RETRY_S
    clock.now += ca.USAGE_EVERY_S
    w.check([])
    assert [p["state"] for p in _pushed(op)] == [2, 2, 3]


# --- which window set the pushed state ------------------------------------


def test_the_push_names_the_window_that_set_the_state(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    session_reset, week_reset = 1_800_000_000.0, 1_800_200_000.0
    for windows in (_w((10.0, session_reset), (20.0, week_reset)),
                    _w((99.0, session_reset), (77.0, week_reset)),   # a 5-hour window near its end
                    _w((100.0, session_reset), (77.0, week_reset)),  # and full
                    _w((40.0, session_reset), (98.0, week_reset)),
                    _w((40.0, session_reset), (100.0, week_reset)),
                    _w((100.0, session_reset), (100.0, week_reset))):  # a tie: weekly
        usage["windows"] = windows
        _tick(w, clock)
    assert [{k: v for k, v in p.items() if k != "generated"} for p in _pushed(op)] == [
        {"state": 0},
        {"state": 1, "window": 1, "resets": int(session_reset)},
        {"state": 2, "window": 1, "resets": int(session_reset)},
        {"state": 1, "window": 2, "resets": int(week_reset)},
        {"state": 2, "window": 2, "resets": int(week_reset)},
        {"state": 2, "window": 2, "resets": int(week_reset)},
    ]
    assert all(isinstance(v, int) for p in _pushed(op) for v in p.values())


def test_a_screen_limit_names_the_near_window_or_spend(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    usage["windows"] = _w((99.0, 1_800_000_000.0), (77.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)  # the 5-hour window, filled between reads
    usage["windows"] = _w((10.0, 1_800_000_000.0), (20.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)  # no window near: the seat's spend
    usage["windows"] = None
    clock.now += ca.USAGE_EVERY_S
    for _ in range(ca.SCREEN_READ_TRIES):  # an unreadable usage and a screen limit,
        w.check([], at_limit=True)         # read after read: spend too
        clock.now += ca.SCREEN_RETRY_S
    assert [{k: v for k, v in p.items() if k != "generated"} for p in _pushed(op)] == [
        {"state": 2, "window": 1, "resets": 1_800_000_000},
        {"state": 2, "window": 3},
        {"state": 2, "window": 3},
    ]


def test_a_credits_paid_full_window_pushes_1_with_that_window(tmp_path: Path,
                                                               monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    usage["windows"] = _w((100.0, 1_800_000_000.0), (50.0, None)) + [
        ca.Window(ca.CREDITS_WINDOW, 10.0, None, True)]
    _tick(w, clock)
    assert {k: v for k, v in _pushed(op)[0].items() if k != "generated"} == {
        "state": 1, "window": 1, "resets": 1_800_000_000}


# --- the "near" mark: max(AGENTS_USAGE_ALERT_AT, 3 hours left at the rate) ------


def test_the_near_mark_needs_an_hour_of_rising_readings() -> None:
    assert ca.near_mark(90.0) == 90.0 and ca.near_mark(90.0, [(0.0, 10.0)]) == 90.0
    assert ca.near_mark(90.0, [(0.0, 10.0), (3599.0, 11.0)]) == 90.0  # under an hour
    assert ca.near_mark(90.0, [(0.0, 50.0), (7200.0, 50.0)]) == 90.0  # flat
    assert ca.near_mark(90.0, [(0.0, 50.0), (7200.0, 40.0)]) == 90.0  # falling
    # 1% an hour: 3 hours' room is 97%.
    assert ca.near_mark(90.0, [(0.0, 50.0), (1800.0, 99.0), (36000.0, 60.0)]) == 97.0
    # 10% an hour or faster: never below the floor.
    assert ca.near_mark(90.0, [(0.0, 10.0), (3600.0, 20.0)]) == 90.0
    assert ca.near_mark(80.0, [(0.0, 10.0), (3600.0, 15.0)]) == 85.0


def test_the_default_floor_is_90(tmp_path: Path, monkeypatch) -> None:
    assert ca._alert_at("x") == 90.0
    assert ca.load_config(tmp_path / "none.env").alert_at == 90.0


def test_a_slow_window_is_near_later_and_a_reset_starts_again(tmp_path: Path,
                                                              monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    level = 80.0
    for _ in range(145):  # twelve hours at 1% an hour (1/12 % a read), to 92%
        usage["windows"] = _w((10.0, None), (level, None))
        _tick(w, clock)
        level += 1 / 12
    # 90% and over, but at 1%/h it is near only at 97%.
    assert {p["state"] for p in _pushed(op)} == {0} and level > 92
    usage["windows"] = _w((10.0, None), (97.5, None))
    _tick(w, clock)
    assert _pushed(op)[-1]["state"] == 1
    usage["windows"] = _w((10.0, None), (5.0, None))  # reset
    _tick(w, clock)
    usage["windows"] = _w((10.0, None), (92.0, None))
    _tick(w, clock)
    assert [p["state"] for p in _pushed(op)][-2:] == [0, 1]  # no rate yet: the floor


def test_readings_older_than_a_day_are_dropped(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    usage["windows"] = _w((10.0, None), (0.0, None))
    _tick(w, clock)
    clock.now += ca.RATE_KEEP_S
    usage["windows"] = _w((10.0, None), (91.0, None))
    _tick(w, clock)
    assert len(w.readings["seven_day"]) == 1
    assert _pushed(op)[-1]["state"] == 1


def test_a_screen_limit_names_a_window_only_when_it_is_all_but_full(tmp_path: Path,
                                                                     monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    for five in (91.0, 97.9, 98.0, 99.0):
        usage["windows"] = _w((five, 1_800_000_000.0), (20.0, None))
        clock.now += ca.USAGE_EVERY_S
        w.check([], at_limit=True)
    assert [{k: v for k, v in p.items() if k != "generated"} for p in _pushed(op)] == [
        {"state": 2, "window": 3},  # near, but a screen limit at 91% is the spend
        {"state": 2, "window": 3},
        {"state": 2, "window": 1, "resets": 1_800_000_000},
        {"state": 2, "window": 1, "resets": 1_800_000_000},
    ]


def test_a_screen_limit_keeps_its_window_just_after_that_window_resets(
        tmp_path: Path, monkeypatch) -> None:
    # 2026-12-19 00:00Z: the 5-hour window reset, the first read showed it
    # nearly empty, and the screens still showed the limit until each agent
    # was resumed; that was pushed as the seat's spend, which mails.
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    reset = clock.now + 3 * ca.USAGE_EVERY_S
    usage["windows"] = _w((100.0, reset), (65.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)
    usage["windows"] = _w((1.0, reset + 5 * 3600), (65.0, None))
    clock.now = reset + 45
    w.check([], at_limit=True)  # the reset passed; the screens don't know yet
    clock.now += ca.USAGE_EVERY_S
    w.check([])  # resumed
    assert [{k: v for k, v in p.items() if k != "generated"} for p in _pushed(op)] == [
        {"state": 2, "window": 1, "resets": int(reset)},
        {"state": 2, "window": 1, "resets": int(reset)},
        {"state": 0},
    ]


def test_a_screen_limit_long_after_its_window_reset_is_spend(
        tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    reset = clock.now + 3 * ca.USAGE_EVERY_S
    usage["windows"] = _w((100.0, reset), (65.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)
    usage["windows"] = _w((1.0, reset + 5 * 3600), (65.0, None))
    clock.now = reset + ca.SCREEN_RESET_GRACE_S
    w.check([], at_limit=True)  # still stopped well after: not that window
    assert [p.get("window") for p in _pushed(op)] == [1, 3]


def test_a_failed_read_keeps_a_screen_limit_on_the_window_seen_full(
        tmp_path: Path, monkeypatch) -> None:
    # 2026-12-19 04:48Z: the 5-hour window read 100% with the screens at its
    # limit, the next read failed, and that was pushed as the seat's spend.
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    reset = clock.now + 3 * ca.USAGE_EVERY_S
    usage["windows"] = _w((100.0, reset), (83.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)
    usage["windows"] = None
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)  # failed, a reset still ahead: the same window
    assert [{k: v for k, v in p.items() if k != "generated"} for p in _pushed(op)] == [
        {"state": 2, "window": 1, "resets": int(reset)},
        {"state": 2, "window": 1, "resets": int(reset)},
    ]


def test_a_failed_read_at_a_new_screen_limit_reads_again_before_saying_spend(
        tmp_path: Path, monkeypatch) -> None:
    # 2026-12-19 04:38Z: the screens had just stopped and the read failed;
    # that was pushed as the seat's spend, which mails. The next good read
    # showed the 5-hour window at 100%.
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    reset = clock.now + 4 * ca.USAGE_EVERY_S
    usage["windows"] = _w((95.0, reset), (83.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([])
    usage["windows"] = None
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)  # failed: nothing pushed, read again soon
    clock.now += ca.SCREEN_RETRY_S - 1
    w.check([], at_limit=True)  # not yet due
    clock.now += 1
    usage["windows"] = _w((100.0, reset), (83.0, None))
    w.check([], at_limit=True)
    assert [{k: v for k, v in p.items() if k != "generated"} for p in _pushed(op)] == [
        {"state": 1, "window": 1, "resets": int(reset)},
        {"state": 2, "window": 1, "resets": int(reset)},
    ]


def test_failed_reads_at_a_screen_limit_say_spend_on_the_last_try(
        tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    usage["windows"] = None
    clock.now += ca.USAGE_EVERY_S
    for _ in range(ca.SCREEN_READ_TRIES - 1):
        w.check([], at_limit=True)
        clock.now += ca.SCREEN_RETRY_S
    assert _pushed(op) == []
    w.check([], at_limit=True)
    assert [p.get("window") for p in _pushed(op)] == [3]
    usage["windows"] = _w((10.0, None), (20.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)  # a good read: the count starts again
    usage["windows"] = None
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)
    assert [p.get("window") for p in _pushed(op)] == [3, 3]


def test_a_cleared_screen_limit_forgets_its_window(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    reset = clock.now + 3 * ca.USAGE_EVERY_S
    usage["windows"] = _w((100.0, reset), (65.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)
    clock.now += ca.USAGE_EVERY_S
    w.check([])  # the limit cleared before the reset (a seat switch)
    usage["windows"] = _w((1.0, reset + 5 * 3600), (65.0, None))
    clock.now = reset + 45
    w.check([], at_limit=True)  # a new limit, now: the seat's spend
    assert [p.get("window") for p in _pushed(op)] == [1, 1, 3]  # the second from the read itself


def test_a_screen_limit_keeps_its_window_with_the_host_clock_a_little_behind(
        tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    reset = clock.now + 3 * ca.USAGE_EVERY_S
    usage["windows"] = _w((100.0, reset), (65.0, None))
    clock.now += ca.USAGE_EVERY_S
    w.check([], at_limit=True)
    usage["windows"] = _w((1.0, reset + 5 * 3600), (65.0, None))
    clock.now = reset - 60  # the reply has reset; this host's clock hasn't
    w.check([], at_limit=True)
    assert [p.get("window") for p in _pushed(op)] == [1, 1]


# --- the end of the sign-in ---------------------------------------------------------------

DAY = 86400.0


def _login_ends(home: Path, end: float | None, access: float | None = None,
                uid: str = "uuid-a") -> None:
    _login(home, uid, "tok-secret")
    cred_p = ca._live_files()[1]
    cred = ca.read_json(cred_p)
    if end is not None:
        cred["claudeAiOauth"]["refreshTokenExpiresAt"] = int(end * 1000)
    if access is not None:
        cred["claudeAiOauth"]["expiresAt"] = int(access * 1000)
    cred_p.write_text(json.dumps(cred))


def _login_watch(home: Path, monkeypatch, ok: bool = True):
    alerts = _Alerts(ok)
    monkeypatch.setattr(ca, "send_alert", alerts)
    clock = [1_800_000_000.0]
    cfg = _cfg(home, alert_cmd="true", host="host1")
    return ca.LoginWatch(cfg, clock=lambda: clock[0]), clock, alerts, cfg


def test_the_end_of_the_sign_in_is_said_at_each_stage_once(home: Path, monkeypatch,
                                                           capsys) -> None:
    w, clock, alerts, cfg = _login_watch(home, monkeypatch)
    end = clock[0] + 8 * DAY
    _login_ends(home, end)
    w.check()
    assert alerts.sent == []  # 8 days
    for left, says in ((6.5, "in 6 days"), (1.5, "in 1 day."), (-0.1, "ended ")):
        clock[0] = end - left * DAY
        w.check()
        w.check()
        assert says in alerts.sent[-1][1]
        # A new supervisor doesn't say it again.
        w = ca.LoginWatch(cfg, clock=lambda: clock[0])
        w.check()
    assert [e for e, _ in alerts.sent] == ["sign-in"] * 3
    said = "".join(t for _, t in alerts.sent) + capsys.readouterr().out
    for secret in ("tok-secret", "uuid-a", "example.com"):
        assert secret not in said


def test_a_new_sign_in_starts_the_warnings_afresh(home: Path, monkeypatch) -> None:
    w, clock, alerts, _ = _login_watch(home, monkeypatch)
    _login_ends(home, clock[0] + 1 * DAY)
    w.check()
    _login_ends(home, clock[0] + 30 * DAY)
    w.check()
    assert len(alerts.sent) == 1  # renewed: nothing to say
    clock[0] += 24 * DAY
    w.check()
    assert len(alerts.sent) == 2


def test_a_switch_to_an_account_about_to_end_is_said(home: Path, monkeypatch) -> None:
    w, clock, alerts, _ = _login_watch(home, monkeypatch)
    _login_ends(home, clock[0] + 5 * DAY)
    w.check()
    _login_ends(home, clock[0] + 4 * DAY, uid="uuid-b")
    w.check()
    assert len(alerts.sent) == 2
    _login_ends(home, clock[0] + 5 * DAY)  # and back: said before
    w.check()
    assert len(alerts.sent) == 2


def test_the_tick_checks_the_end_of_the_sign_in(home: Path, monkeypatch) -> None:
    sup, _, alerts = _watcher(home, monkeypatch)
    monkeypatch.setattr(ca, "pane", lambda sid: ca.Pane(False, 1, ""))
    monkeypatch.setattr(ca, "screen", lambda sid: "")
    monkeypatch.setattr(ca, "live_session", lambda pid: {})
    for name in ("_account_dialog", "_close_rc_panel", "_follow"):
        monkeypatch.setattr(sup, name, lambda *a, **k: False)
    _login_ends(home, time.time() + 5 * DAY)
    sup.tick()
    sup.tick()
    assert [e for e, _ in alerts.sent] == ["sign-in"]


def test_a_failed_sign_in_warning_is_sent_again_later(home: Path, monkeypatch) -> None:
    w, clock, alerts, _ = _login_watch(home, monkeypatch, ok=False)
    _login_ends(home, clock[0] + 5 * DAY)
    w.check()
    w.check()
    assert len(alerts.sent) == 1
    alerts.ok = True
    clock[0] += ca.LOGIN_RETRY_S
    w.check()
    w.check()
    assert len(alerts.sent) == 2


@pytest.mark.parametrize("bad", [None, "soon", True, -5, float("inf")])
def test_a_sign_in_without_a_readable_end_is_logged_once(home: Path, monkeypatch, capsys,
                                                         bad) -> None:
    w, _, alerts, _ = _login_watch(home, monkeypatch)
    _login_ends(home, None)
    cred_p = ca._live_files()[1]
    cred = ca.read_json(cred_p)
    if bad is not None:
        cred["claudeAiOauth"]["refreshTokenExpiresAt"] = bad
    cred_p.write_text(json.dumps(cred))
    w.check()
    w.check()
    assert alerts.sent == []
    assert capsys.readouterr().out.count("doesn't say when it ends") == 1


def test_signed_out_needs_both_times_past(home: Path) -> None:
    now = time.time()
    assert not ca.signed_out()  # no login in the file: can't tell
    for end, access, want in ((-1, -1, True), (-1, 1, False), (1, -1, False),
                              (None, -1, False), (-1, None, True)):
        _login_ends(home, end and now + end * DAY, access and now + access * DAY)
        assert ca.signed_out() is want, (end, access)


def test_a_signed_out_session_is_typed_into_rarely(home: Path, monkeypatch,
                                                           no_tmux: list) -> None:
    a = _agent(home, "reviewer")
    now = time.time()
    live = {"sessionId": a.sid, "name": "reviewer", "status": "idle",
            "startedAt": int((now - ca.RC_START_S - 60) * 1000)}
    monkeypatch.setattr(ca, "live_session", lambda pid: live)
    monkeypatch.setattr(ca, "screen", lambda name: "")
    clock = [10_000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    typed = ("send-keys", "-t", f"={a.sid}:", "-l", "/remote-control")
    sup = ca.Supervisor(_cfg(home))

    def follow(seconds: float) -> int:
        no_tmux.clear()
        for _ in range(int(seconds // 60)):
            sup._follow(a, ca.Pane(False, 1, ""))
            clock[0] += 60
        return no_tmux.count(typed)

    _login_ends(home, now - 60, access=now - 60)
    assert follow(3600) == 2
    _login_ends(home, now + 30 * DAY, access=now + 3600)
    sup.limits[a.sid] = ca.SIGN_IN  # the notice, with a login that looks whole
    assert follow(3600) == 2
    sup.limits.clear()
    clock[0] += ca.RC_NOTICE_RETRY_S
    assert follow(3600) > 10


def test_auth_says_until_when_the_sign_in_lasts(auth_home: Path, capsys) -> None:
    cfg = _cfg(auth_home)
    now = time.time()
    _login_ends(auth_home, now + 40 * DAY + 60)
    ca.save_live("first")
    _login_ends(auth_home, now + 6 * DAY + 60, uid="uuid-b")
    ca.save_live("second")
    ca.cmd_auth(cfg, _args(name=None))
    out = capsys.readouterr().out
    assert "the sign-in in use ends" in out and "in 6 days" in out
    assert "first's saved sign-in ends" in out and "in 40 days" in out
    assert "second's saved" not in out
    a = _agent(auth_home, "reviewer")
    a.update(account="uuid-b")
    ca.cmd_auth(cfg, _args(name="first"))
    assert "reauth" not in capsys.readouterr().out
    ca.cmd_auth(cfg, _args(name="second"))
    out = capsys.readouterr().out
    assert "in 6 days; `claude-agents reauth` renews it" in out


def test_auth_with_the_account_in_use_stops_nothing(auth_home: Path, monkeypatch, capsys) -> None:
    cfg = _cfg(auth_home)
    _login_ends(auth_home, time.time() + 6 * DAY + 60)
    ca.save_live("first")
    a = _agent(auth_home, "reviewer")
    a.update(account="uuid-a")
    stopped = []
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: stopped.append(sids))
    ca.account_file("first").write_text(json.dumps(
        {**ca.live_account(), "claudeAiOauth": {"refreshToken": "older"}}))
    ca.cmd_auth(cfg, _args(name="first"))
    assert ca.read_json(ca.account_file("first")) == ca.live_account()  # saved again
    out = capsys.readouterr().out
    assert stopped == [] and "already in use, by every agent; nothing stopped" in out
    assert "claude-agents reauth" in out and "in 6 days" in out
    # An agent held under another account is what that command is for.
    a.update(account="uuid-gone", account_org="org")
    ca.cmd_auth(cfg, _args(name="first"))
    assert stopped and ca.read_json(a.json_path)["account"] == "uuid-a"


def test_the_switch_alert_and_list_say_the_end(home: Path, monkeypatch, capsys) -> None:
    cfg = _cfg(home, alert_cmd="true", host="host1")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)
    _login_ends(home, time.time() + 6 * DAY + 60)
    ca.report_switch(cfg, [("A", "back")], ok=True)
    assert "1 of 1 back; the sign-in now in use ends" in alerts.sent[0][1]
    assert "\n" not in alerts.sent[0][1]
    ca.report_switch(cfg, [("A", "back")], ok=True, what="recovery")
    assert "sign-in" not in alerts.sent[1][1]
    ca.create(cfg, "A")
    monkeypatch.setattr(ca, "pane", lambda sid: None)
    ca.cmd_list(cfg, None)
    assert "the sign-in in use ends" in capsys.readouterr().out


def test_every_push_carries_the_end_of_the_sign_in(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    _login_ends(tmp_path, 1_800_000_000.5)
    for windows in (_w((10.0, None)), _w((98.0, None)), _w((100.0, None)), None):
        usage["windows"] = windows
        _tick(w, clock)
    assert [(p["state"], p["login_ends"]) for p in _pushed(op)] == [
        (n, 1_800_000_000) for n in range(4)]
    _login_ends(tmp_path, None)
    _tick(w, clock)
    assert set(_pushed(op)[-1]) == {"generated", "state"}
    assert b"uuid" not in b"".join(r.data for r in op.requests)


# --- the weekly window's "near" -----------------------------------------------------------


@pytest.mark.parametrize("used,an_hour,state", [
    (89.0, 4.0, 0),    # below 90% it's too early, however fast
    (90.0, 4.0, 1),    # three hours from the end at 88%, so 90% counts
    (93.0, 0.4, 0),    # slow: three hours from the end at 98.8%
    (99.0, 0.4, 1),
])
def test_the_weekly_window_goes_by_the_later_of_90_and_three_hours(
        tmp_path: Path, monkeypatch, used, an_hour, state) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    resets = clock.now + 4 * DAY
    for n in range(13):  # an hour
        usage["windows"] = _w((1.0, None), (used - an_hour * (12 - n) / 12, resets))
        _tick(w, clock)
    assert _pushed(op)[-1]["state"] == state


def test_86_percent_of_the_5_hours_isnt_near(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    usage["windows"] = _w((86.0, clock.now + 4 * 3600), (1.0, clock.now + 3 * DAY))
    _tick(w, clock)
    assert _pushed(op)[-1]["state"] == 0


def test_a_near_window_stays_near_until_it_falls(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)

    def state(used: float) -> int:
        usage["windows"] = _w((used, None))
        _tick(w, clock)
        return _pushed(op)[-1]["state"]

    for n in range(13):
        state(60.0 + 2 * n)  # 24% an hour: the mark is 90
    assert state(91.0) == 1
    # The agents pause: the rate falls, and the mark by itself would be over 91.
    assert [state(91.0) for _ in range(300)][-1] == 1
    assert state(91.5) == 1
    assert state(80.0) == 0  # it reset, or credit was given back
    for n in range(300):     # a day of slow rise from there
        last = state(80.0 + n / 25)
    assert last == 0         # 92% with days to go at that rate: today's rule again


def test_a_switch_of_account_starts_the_marks_afresh(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    _login(tmp_path, "uuid-a", "tok")
    usage["windows"] = _w((1.0, None), (95.0, clock.now + 3 * DAY))
    _tick(w, clock)
    assert _pushed(op)[-1]["state"] == 1
    w.near_from["seven_day"] = 95.0
    _login(tmp_path, "uuid-b", "tok")
    usage["windows"] = _w((1.0, None), (95.0, clock.now + 3600))  # as full, but at its end
    monkeypatch.setattr(ca, "near_mark", lambda at, kept: 99.0)
    _tick(w, clock)
    assert _pushed(op)[-1]["state"] == 0


def test_a_switch_of_account_forgets_the_readings(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    _login(tmp_path, "uuid-a", "tok")
    for n in range(13):
        usage["windows"] = _w((60.0 + n, None))
        _tick(w, clock)
    assert len(w.readings["five_hour"]) == 13
    _login(tmp_path, "uuid-b", "tok")
    usage["windows"] = _w((90.0, None))  # higher, so it doesn't look like a reset
    _tick(w, clock)
    assert [used for _, used in w.readings["five_hour"]] == [90.0]


def test_a_flat_first_hour_doesnt_hold_near(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    resets = clock.now + 5 * 3600
    seen = []
    for n in range(50):  # flat for 70 minutes at 96%, then slowly up
        usage["windows"] = _w((1.0, None), (96.0 + max(0, n - 14) / 30, resets))
        _tick(w, clock)
        seen.append(_pushed(op)[-1]["state"])
    assert seen[0] == 1 and seen[-1] == 0 and not w.near_from


def test_a_fall_over_a_day_without_reads_lets_near_go(tmp_path: Path, monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    for n in range(13):  # 24% an hour, so the mark is 90
        usage["windows"] = _w((1.0, None), (66.0 + 2 * n, clock.now + 2 * DAY))
        _tick(w, clock)
    assert w.near_from == {"seven_day": 90.0}
    clock.now += 2.5 * DAY
    usage["windows"] = _w((1.0, None), (5.0, clock.now + 6 * DAY))
    _tick(w, clock)
    assert _pushed(op)[-1]["state"] == 0 and w.near_from == {}


def test_a_lapsed_token_after_a_switch_isnt_the_old_accounts_usage(tmp_path: Path,
                                                                  monkeypatch) -> None:
    w, op, clock, usage = _pusher(tmp_path, monkeypatch)
    _login(tmp_path, "uuid-a", "tok")
    usage["windows"] = _w((1.0, None), (95.0, clock.now + 3 * DAY))
    _tick(w, clock)
    _login(tmp_path, "uuid-b", "tok")
    usage["windows"] = ca.TOKEN_EXPIRED
    _tick(w, clock)
    assert [p["state"] for p in _pushed(op)] == [1, 3] and w.near_from == {}


# --- one model's own limit ----------------------------------------------------------------


def _model_screen(line: str) -> str:
    return ("⏺ Working on it.\n  ⎿  You've hit your org's monthly spend limit\n"
            f"     {line}\n\n" + "─" * 40 + "\n> \n" + "─" * 40 + "\n  ? for shortcuts\n")


@pytest.mark.parametrize("line,kind", [
    ("Your Fable limit resets 4am (UTC). /model to switch models.",
     "model-limit, resets 04:00Z"),
    ("Your Fable limit resets Dec 21, 10pm (UTC). /model to switch models.",
     "model-limit, resets 12-21 22:00Z"),
    ("Your Opus 5.6 limit resets 12:30am (UTC).", "model-limit, resets 00:30Z"),
    ("Your Fable limit resets 12pm (UTC).", "model-limit, resets 12:00Z"),
    ("Your Fable limit resets 4am (Europe/London).", "model-limit"),
    ("Your Fable limit resets 44am (UTC).", "model-limit"),
    ("Your Fable limit resets Foo 3, 4am (UTC).", "model-limit"),
    ("Your weekly limit resets 4am (UTC).", "spend-limit"),
    ("Your Newmodel limit resets 4am (UTC).", "spend-limit"),
])
def test_one_models_limit_is_told_from_the_accounts(line: str, kind: str) -> None:
    assert ca.limit_kind(_model_screen(line)) == kind
    assert ca.switch_kind(None, _model_screen(line)) == f"stuck: {kind}"


def test_a_model_limit_quoted_in_a_reply_doesnt_count() -> None:
    screen = "⏺ It said that your Fable limit resets 4am (UTC).\n\n> \n"
    assert ca.limit_kind(screen) is None


def test_a_reply_that_begins_like_a_model_limit_doesnt_count() -> None:
    reply = "⏺ Your Opus limit resets 4am (UTC), so the builds can go on then.\n\n> \n"
    assert ca.limit_kind(reply) is None
    assert ca.limit_kind("⏺ Working on it.\n" + reply) is None
    # The account's own notice, further up, still says what it says.
    assert ca.limit_kind("  ⎿  Org spend limit reached\n⏺ One.\n⏺ Two.\n" + reply) == "spend-limit"


def test_a_model_limit_counts_below_a_notice_that_wraps() -> None:
    assert ca.limit_kind("  ⎿  You've hit your org's monthly spend limit\n     for now\n"
                         "     Your Fable limit resets 4am (UTC).\n\n> \n"
                         ) == "model-limit, resets 04:00Z"


@pytest.mark.parametrize("notice", ["You've hit your limit · resets 3pm (UTC)",
                                    "You've hit your org's monthly spend limit"])
@pytest.mark.parametrize("gap", ["", "\n", "\n\n"])
def test_a_model_limit_counts_below_either_notice_and_empty_lines(notice: str, gap: str) -> None:
    assert ca.limit_kind(f"  ⎿  {notice}\n{gap}     Your Fable limit resets 4am (UTC).\n\n> \n"
                         ) == "model-limit, resets 04:00Z"


def test_an_agent_that_is_removed_doesnt_count_as_able_to_go_on(home: Path, monkeypatch) -> None:
    sup, agent, _ = _watcher(home, monkeypatch)
    sup.limits = {agent.sid: "model-limit"}
    sup.running = {agent.sid, "00000000-0000-4000-8000-000000000000"}
    assert sup._host_at_limit() is False
    monkeypatch.setattr(ca, "pane", lambda sid: None)
    monkeypatch.setattr(ca, "live_session", lambda pid: {})
    monkeypatch.setattr(ca, "start", lambda *a, **k: None)
    monkeypatch.setattr(sup.usage_watch, "check", lambda *a, **k: None)
    sup.tick()
    assert "00000000-0000-4000-8000-000000000000" not in sup.running


def test_a_models_limit_is_the_hosts_only_when_nobody_can_go_on(home: Path,
                                                                monkeypatch) -> None:
    sup, agent, alerts = _watcher(home, monkeypatch)
    other = ca.create(sup.cfg, "Reader")
    monkeypatch.setattr(ca, "pane", lambda sid: ca.Pane(False, 1, ""))
    fable = _model_screen("Your Fable limit resets 4am (UTC). /model to switch models.")
    shown = {agent.sid: fable, other.sid: "> \n"}
    monkeypatch.setattr(ca, "screen", lambda sid: shown[sid])
    monkeypatch.setattr(ca, "live_session", lambda pid: {})
    seen = []
    monkeypatch.setattr(sup.usage_watch, "check",
                        lambda agents, at_limit=False, sign_in=False: seen.append(at_limit))
    for name in ("_account_dialog", "_close_rc_panel", "_follow"):
        monkeypatch.setattr(sup, name, lambda *a, **k: False)

    def says() -> bool:  # what the push is told once the screens were read
        sup.tick()
        sup.tick()
        return seen[-1]

    assert says() is False  # the other one goes on
    assert alerts.sent == [("limit", "Builder on host1 is stuck: model-limit, resets 04:00Z")]
    shown[other.sid] = fable
    assert says() is True
    shown[other.sid] = SIGNED_OUT
    assert says() is True
    shown[other.sid] = "> \n"
    assert says() is False
    other.update(stopped=True)  # stopped by request: it doesn't go on either
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: None)
    assert says() is True
    shown[agent.sid] = "> \n"
    assert says() is False
    assert ("limit", "Builder on host1 is past its model-limit") in alerts.sent
    shown[agent.sid] = SPEND
    assert says() is True


# --- changing the account by itself (#16) ----------------------------------------------


@pytest.fixture
def rotor(rot, monkeypatch):
    """rot's three accounts (a live), changed through a, b and c, with
    `start_switch` recorded instead of run: (watch, alerts, clock, usage,
    names started, their processes)."""
    started, procs = [], []

    def start(name):
        started.append(name)
        procs.append(argparse.Namespace(code=None, poll=lambda p=len(procs): procs[p].code,
                                        sent=[], send_signal=lambda s, p=len(procs):
                                        procs[p].sent.append(s)))
        return procs[-1]
    monkeypatch.setattr(ca, "start_switch", start)

    def make(order=("a", "b", "c"), accounts=(), **kw):
        r, alerts, clock, usage = rot(accounts=accounts, rotate=list(order),
                                       **{"encrypted_home": True, **kw})
        monkeypatch.setattr(r.rotation, "prove", lambda now: None)
        clock.now = time.time()  # the times of switches are the wall clock's
        return r, alerts, clock, usage, started, procs
    return make


def _switched_ago(seconds: float) -> None:
    ca.mark_switched()
    t = time.time() - seconds
    os.utime(ca.state_dir() / ca.SWITCHED_FILE, (t, t))


def _used_up(name: str, until: float, window: str = "seven_day") -> None:
    st = ca.read_json(ca.state_dir() / ca.ROTATE_FILE)
    st.setdefault("full", {})[f"uuid-{name}"] = [window, until]
    ca.state_dir().mkdir(parents=True, exist_ok=True)
    (ca.state_dir() / ca.ROTATE_FILE).write_text(json.dumps(st))


FULL_WEEK = ((20.0, None), (100.0, None))


def test_a_used_up_week_changes_to_the_next_account_at_once(rotor, capsys) -> None:
    r, alerts, clock, usage, started, procs = rotor()
    usage["windows"] = _w((99.0, None), (99.0, None))
    _tick(r, clock)
    assert started == []
    usage["windows"] = _w((20.0, None), (100.0, clock.now + 900))  # resets soon: all the same
    _tick(r, clock)
    assert started == ["b"]
    assert "a has used up its weekly window (all models); switching to b" in capsys.readouterr().out
    assert alerts.sent == []                        # nobody is moved before the proof
    ca.mark_switched()
    procs[0].code = 0
    _tick(r, clock)
    [(event, text)] = alerts.sent
    assert event == "rotate" and "used up its weekly window" in text


def test_usage_credits_dont_keep_it_on_a_used_up_account(rotor) -> None:
    r, _, clock, usage, started, _ = rotor()
    usage["windows"] = _w(*FULL_WEEK) + [ca.Window(ca.CREDITS_WINDOW, 1.0, None, True)]
    _tick(r, clock)
    assert started == ["b"]


def test_a_used_up_session_waits_if_it_resets_soon(rotor, capsys) -> None:
    r, alerts, clock, usage, started, _ = rotor()
    reset = clock.now + ca.USAGE_EVERY_S + 1800
    usage["windows"] = _w((100.0, reset), (50.0, None))
    _tick(r, clock)                                 # 30 minutes left
    _tick(r, clock)
    assert started == [] and alerts.sent == []
    assert capsys.readouterr().out.count("so waiting for that") == 1
    usage["windows"] = _w((100.0, clock.now + ca.USAGE_EVERY_S + 1801), (50.0, None))
    _tick(r, clock)
    assert started == ["b"]


def test_both_windows_used_up_count_as_the_week(rotor) -> None:
    r, _, clock, usage, started, _ = rotor()
    week = clock.now + 3 * DAY
    usage["windows"] = _w((100.0, clock.now + 600), (100.0, week))
    _tick(r, clock)
    assert started == ["b"]
    assert r.rotation._load()["full"] == {"uuid-a": ["seven_day", week]}


def test_a_nearly_full_week_doesnt_keep_a_used_up_session_out(rotor) -> None:
    """Left because of its session, an account is free again after that."""
    r, _, clock, usage, started, _ = rotor()
    session = clock.now + 7200
    usage["windows"] = _w((100.0, session), (95.0, clock.now + 3 * DAY))
    _tick(r, clock)
    assert r.rotation._load()["full"] == {"uuid-a": ["five_hour", session]}


def test_it_keeps_the_lists_order_and_goes_round(rotor, capsys) -> None:
    r, _, clock, usage, started, _ = rotor(order=("c", "x", "a", "b"))
    _used_up("b", clock.now + 7200)
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == ["c"]
    assert "switching to c, if its sign-in works; passed over: b (used up until " in capsys.readouterr().out


def test_a_used_up_account_is_free_after_its_reset(rotor) -> None:
    r, _, clock, usage, started, _ = rotor()
    _used_up("b", clock.now + ca.USAGE_EVERY_S)
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == ["b"]


def test_with_a_lapsed_token_too_an_account_is_free_after_its_reset(rotor) -> None:
    r, _, clock, usage, started, _ = rotor(order=("a", "b"))
    _used_up("a", clock.now + 3 * DAY)
    _used_up("b", clock.now + ca.USAGE_EVERY_S + 1)
    usage["windows"] = ca.TOKEN_EXPIRED
    _tick(r, clock)
    assert started == []
    _tick(r, clock)
    assert started == ["b"]


def test_an_account_whose_sign_in_has_ended_is_passed_over(rotor, capsys) -> None:
    r, _, clock, usage, started, _ = rotor(order=("x", "a", "b", "c"))
    p = ca.account_file("b")
    login = ca.read_json(p)
    login["claudeAiOauth"]["refreshTokenExpiresAt"] = (clock.now - 60) * 1000
    p.write_text(json.dumps(login))
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == ["c"] and "b (its sign-in ended" in capsys.readouterr().out


def test_none_free_is_said_once_with_the_time(rotor, capsys) -> None:
    r, alerts, clock, usage, started, _ = rotor(order=("a", "b", "c", "x"))
    first = clock.now + 90000
    _used_up("c", first + 5000)
    _used_up("b", first)
    usage["windows"] = _w((20.0, None), (100.0, clock.now + 3 * DAY))
    for _ in range(3):
        _tick(r, clock)
    out = capsys.readouterr().out
    assert started == [] and out.count("no account in AGENTS_ROTATE is free") == 1
    assert "x (not saved)" in out
    [(event, text)] = alerts.sent
    assert event == "rotate-none" and f"before {ca._clock_text(first)}" in text


def test_no_change_while_a_sign_in_is_needed(rotor, monkeypatch, capsys) -> None:
    r, alerts, clock, usage, started, _ = rotor()
    usage["windows"] = _w(*FULL_WEEK)
    clock.now += ca.USAGE_EVERY_S
    r.check([], sign_in=True)                       # an agent's screen asks for it
    assert started == [] and "a new sign-in is needed first" in capsys.readouterr().out
    monkeypatch.setattr(ca, "signed_out", lambda now=None: True)
    _tick(r, clock)
    assert started == [] and alerts.sent == []
    monkeypatch.setattr(ca, "signed_out", lambda now=None: False)
    _tick(r, clock)
    assert started == ["b"]


def test_the_tick_tells_the_usage_watch_of_a_sign_in_notice(home: Path, monkeypatch) -> None:
    sup = ca.Supervisor(_cfg(home))
    seen = []
    monkeypatch.setattr(sup.usage_watch, "check", lambda agents, **kw: seen.append(kw["sign_in"]))
    monkeypatch.setattr(sup, "_follow", lambda *a: None)
    a = _agent(home, "reviewer")
    monkeypatch.setattr(ca, "start", lambda *args: None)
    sup.tick()
    sup.limits[a.sid] = "usage-limit"
    sup.tick()
    sup.limits[a.sid] = ca.SIGN_IN
    sup.tick()
    assert seen == [None, None, True]               # too early to say there is none
    sup.limits.clear()
    sup.screens_since -= ca.SCREENS_S
    sup.tick()
    assert seen[-1] is False


def test_the_wait_for_the_screens_counts_from_the_first_look(home: Path, monkeypatch) -> None:
    sup = ca.Supervisor(_cfg(home))
    seen = []
    monkeypatch.setattr(sup.usage_watch, "check", lambda agents, **kw: seen.append(kw["sign_in"]))
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    for _ in range(4):                              # ticks go on in between
        sup.tick()
        clock[0] += ca.SCREENS_S / 2
    assert seen == [None, None, False, False]


def test_no_change_until_the_screens_have_been_read(rotor) -> None:
    r, _, clock, usage, started, _ = rotor()
    usage["windows"] = _w(*FULL_WEEK)
    clock.now += ca.USAGE_EVERY_S
    r.check([], sign_in=None)
    assert started == [] and "uuid-a" in r.rotation._load()["full"]
    _tick(r, clock)
    assert started == ["b"]


@pytest.fixture
def other_change(auth_home: Path):
    """Another process that holds the change lock, until it is ended."""
    ca.state_dir().mkdir(parents=True, exist_ok=True)
    p = subprocess.Popen(
        [sys.executable, "-c", "import fcntl, sys; f = open(sys.argv[1], 'w'); "
         "fcntl.flock(f, fcntl.LOCK_EX); print(flush=True); sys.stdin.read()",
         str(ca.state_dir() / ca.CHANGE_LOCK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    p.stdout.readline()

    def end() -> None:
        p.kill()
        p.communicate()
    yield end
    end()


def test_a_change_during_another_is_refused_with_nothing_stopped(
        auth_home: Path, monkeypatch, capsys, other_change) -> None:
    _saved(auth_home, "b", "uuid-b")
    _saved(auth_home, "a", "uuid-a")
    cfg = _cfg(auth_home)
    a = _agent(auth_home, "reviewer")
    stopped = []
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: stopped.append(sids))
    monkeypatch.setattr(ca, "pane", lambda sid: ca.Pane(False, 1, ""))
    monkeypatch.setattr(ca, "screen", lambda sid: "x")
    monkeypatch.setattr(ca, "account_dialog", lambda text: ["x"])
    ca.mark_switching(True)                         # the other's
    for change in (lambda: ca.cmd_auth(cfg, _args(name="b")), lambda: ca.cmd_reauth(cfg, _args()),
                   lambda: ca.cmd_auth(cfg, _args(name="b", action="delete")),
                   lambda: ca.cmd_recover(cfg, _args())):
        with pytest.raises(SystemExit) as got:
            change()
        assert got.value.code == ca.EXIT_BUSY
        assert "another change of the Claude account is under way" in capsys.readouterr().err
    assert stopped == [] and _live_name() == "a" and "b" in ca.saved_accounts()
    assert ca.switching_since() is not None and ca.switched_at() == 0
    ca.cmd_auth(cfg, _args(name=None))              # a look is always possible
    assert "in use: a" in capsys.readouterr().out
    other_change()                                  # gone, however it ended
    ca.cmd_auth(cfg, _args(name="b"))
    assert _live_name() == "b" and not ca.read_json(a.json_path).get("stopped")


def test_the_supervisors_change_gives_way_to_a_persons(rotor, capsys, other_change) -> None:
    r, alerts, clock, usage, started, procs = rotor(rotate_min_s=0.0)
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == []                            # a person's is under way
    other_change()
    _tick(r, clock)
    procs[0].code = ca.EXIT_BUSY                    # or began just before its own
    capsys.readouterr()
    usage["windows"] = _w((1.0, None), (1.0, None))
    _tick(r, clock)
    assert "a person's change was under way" in capsys.readouterr().out
    assert not r.rotation.busy() and "failed" not in r.rotation._load()
    assert alerts.sent == []


def test_a_failed_read_changes_nothing_and_a_lapsed_token_keeps_what_was_seen(rotor) -> None:
    r, _, clock, usage, started, _ = rotor(rotate_min_s=3600.0)
    _switched_ago(0)
    usage["windows"] = _w((20.0, None), (100.0, clock.now + 3 * DAY))
    _tick(r, clock)                                 # too soon after the last one
    assert started == []
    _switched_ago(3601)
    usage["windows"] = None
    _tick(r, clock)
    assert started == []
    clock.now += DAY                                # far past the hold of the last read
    usage["windows"] = ca.TOKEN_EXPIRED
    _tick(r, clock)
    assert started == ["b"]


def test_a_good_read_clears_what_was_seen(rotor) -> None:
    r, _, clock, usage, started, _ = rotor()
    _used_up("a", clock.now + 3 * DAY)              # its week was given back early
    _tick(r, clock)
    assert started == [] and r.rotation._load()["full"] == {}


def test_it_waits_the_least_time_after_any_switch(rotor, capsys) -> None:
    r, _, clock, usage, started, _ = rotor(rotate_min_s=3600.0)
    ca.cmd_auth(r.cfg, _args(name="a"))             # a person's
    assert time.time() - ca.switched_at() < 60
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == [] and "under 60 min ago" in capsys.readouterr().out
    _switched_ago(3601)
    _tick(r, clock)
    assert started == ["b"]


def test_one_change_at_a_time(rotor, capsys) -> None:
    r, _, clock, usage, started, procs = rotor(rotate_min_s=0.0)
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    _tick(r, clock)
    assert started == ["b"]                         # still running
    procs[0].code = 0
    _login(Path(os.environ["HOME"]), "uuid-b", "tok-b")
    usage["windows"] = _w((1.0, None), (1.0, None))
    _tick(r, clock)
    assert started == ["b"] and "rotation: switched to b" in capsys.readouterr().out
    assert not r.rotation.busy()


def test_a_failed_change_stops_it_until_a_person_has_switched(rotor, capsys) -> None:
    r, alerts, clock, usage, started, procs = rotor(rotate_min_s=0.0)
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    _switched_ago(1)                                # it swapped, but an agent didn't come back
    procs[0].code = 1
    _tick(r, clock)
    _tick(r, clock)
    assert started == ["b"]
    assert [e for e, _ in alerts.sent] == ["rotate-failed"]
    assert "`auth` exited 1" in capsys.readouterr().out
    again = ca.UsageWatch(r.cfg, read=r.read, clock=clock)  # a new supervisor
    _tick(again, clock)
    assert started == ["b"]
    time.sleep(0.02)
    ca.mark_switched()                              # a person's `auth` or `reauth`
    _tick(again, clock)
    assert started == ["b", "b"]


@pytest.mark.parametrize(("got_to", "said"), [
    ("the swap", ["rotate"]), ("the agents", ["rotate-failed"]), ("the proof", [])])
def test_a_change_cut_off_by_a_restart(rotor, got_to, said) -> None:
    r, alerts, clock, usage, started, _ = rotor()
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    again = ca.UsageWatch(r.cfg, read=lambda: _w((1.0, None)), clock=clock)
    held = ca._change_lock()
    _tick(again, clock)
    assert again.rotation.busy()                    # `auth` still runs
    os.close(held)
    if got_to != "the proof":
        ca.mark_switching(True)
    if got_to == "the swap":
        ca.mark_switched()
    _tick(again, clock)
    assert not again.rotation.busy()
    assert [e for e, _ in alerts.sent] == said
    assert ("failed" in again.rotation._load()) == (got_to == "the agents")


def test_stopping_the_supervisor_ends_a_proof(rotor, monkeypatch, capsys) -> None:
    r, alerts, clock, usage, started, procs = rotor()
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    prover = argparse.Namespace(sent=[], poll=lambda: None if len(slept) < 5 else 0)
    prover.send_signal = prover.sent.append
    r.rotation.prover, slept = prover, []

    def sleep(s):
        slept.append(s)
        if len(slept) == 2:
            procs[0].code = 128 + ca.STOP_PROOF
    monkeypatch.setattr(ca.time, "sleep", sleep)
    r.rotation.finish_swap()
    assert procs[0].sent == prover.sent == [ca.STOP_PROOF]
    assert len(slept) == 5                          # until both have ended
    assert not r.rotation.busy() and alerts.sent == []
    assert "before any agent was stopped" in capsys.readouterr().out


def _dead(*names: str) -> None:
    ca._save_proofs({"daily": 0, "dead": {
        f"uuid-{n}": {"file": ca._digest(ca.account_file(n)), "said": True} for n in names}})


@pytest.mark.parametrize("code", [ca.EXIT_DEAD, ca.EXIT_UNPROVED])
def test_an_account_that_fails_its_proof_gives_way_to_the_next_at_once(
        rotor, code, capsys) -> None:
    r, alerts, clock, usage, started, procs = rotor(rotate_min_s=0.0)
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == ["b"]
    if code == ca.EXIT_DEAD:
        _dead("b")
    procs[0].code = code
    clock.now += 5                                  # the next tick, not the next usage read
    r.check([])
    assert started == ["b", "c"] and alerts.sent == []
    assert "nothing was stopped" in capsys.readouterr().out
    procs[1].code = code
    if code == ca.EXIT_DEAD:
        _dead("b", "c")
    clock.now += 5
    r.check([])                                     # none left: it stays, and says so
    assert started == ["b", "c"] and [e for e, _ in alerts.sent] == ["rotate-none"]
    clock.now += ca.PROVE_LATER_S + 60
    _tick(r, clock)
    assert started == ["b", "c"] + ([] if code == ca.EXIT_DEAD else ["b"])


def test_a_dead_sign_in_counts_as_dead_only_until_it_is_saved_again(rotor) -> None:
    r, _, clock, usage, started, _ = rotor()
    _dead("b")
    ca.account_file("b").write_text(ca.account_file("b").read_text() + " ")
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == ["b"]


def test_no_change_by_itself_without_an_encrypted_home(rotor, capsys) -> None:
    r, _, clock, usage, started, _ = rotor(encrypted_home=False)
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == [] and "needs AGENTS_ENCRYPTED_HOME=yes" in capsys.readouterr().out


def test_the_proof_runs_once_a_day_and_for_a_leftover(rot, monkeypatch) -> None:
    ran = []

    def own(*args):
        ran.append(args)
        return argparse.Namespace(returncode=None, poll=lambda: ran[-1] and proc["code"])
    proc = {"code": None}
    monkeypatch.setattr(ca, "start_own", own)
    r, _, clock, _ = rot(accounts=(), rotate=["a", "b"], encrypted_home=True)
    clock.now = time.time()
    rotation = r.rotation
    rotation.prove(clock.now)
    assert ran == [("prove",)]
    rotation.prove(clock.now + 9000)                # it still runs
    assert len(ran) == 1
    proc["code"] = 0
    ca._save_proofs({"dead": {}, "daily": clock.now})
    rotation.prove(clock.now + ca.PROVE_EVERY_S - 60)
    assert len(ran) == 1
    rotation.prove(clock.now + ca.PROVE_EVERY_S)
    assert len(ran) == 2
    ca._save_proofs({"dead": {}, "daily": clock.now + ca.PROVE_EVERY_S})
    rotation.prover.returncode = 0
    ca.scratch_home().mkdir()
    later = clock.now + ca.PROVE_EVERY_S + 10
    rotation.prove(later)                           # never twice within PROVE_RETRY_S
    assert len(ran) == 2
    rotation.prove(later + ca.PROVE_RETRY_S)
    assert len(ran) == 3
    rotation.prover.returncode = ca.EXIT_UNPROVED   # a person's to look at
    rotation.prove(later + 3 * ca.PROVE_RETRY_S)
    assert len(ran) == 3


def test_stopping_the_supervisor_lets_the_swap_finish(rotor, monkeypatch) -> None:
    r, _, clock, usage, started, procs = rotor()
    slept = []

    def sleep(s):
        slept.append(s)
        if len(slept) == 3:
            ca.mark_switched()
    monkeypatch.setattr(ca.time, "sleep", sleep)
    r.rotation.finish_swap()                        # none under way
    assert slept == []
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    r.rotation.finish_swap()
    assert len(slept) == 3
    monkeypatch.setattr(ca.time, "sleep", slept.append)
    _switched_ago(3600)
    t = [0.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: t.__setitem__(0, t[0] + 1) or t[0])
    r.rotation.finish_swap()                        # never longer than its limit
    assert len(slept) < 3 + ca.FINISH_SWAP_S + 1
    procs[0].code = 1
    n = len(slept)
    r.rotation.finish_swap()
    assert len(slept) == n


def test_the_supervisor_waits_for_the_swap_before_it_stops_the_agents(
        home: Path, monkeypatch) -> None:
    done = []
    sup = ca.Supervisor(_cfg(home))
    sup.stopping = True
    monkeypatch.setattr(ca, "write_tmux_conf", lambda: None)
    monkeypatch.setattr(ca.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sup.usage_watch.rotation, "finish_swap", lambda: done.append("swap"))
    monkeypatch.setattr(ca, "tmux_sessions", lambda: [])
    monkeypatch.setattr(ca, "stop", lambda *sids, **kw: done.append("agents"))
    monkeypatch.setattr(ca, "tmux", lambda *a: None)
    sup.run()
    assert done == ["swap", "agents"]


def test_no_switch_by_hand_alert_during_a_change(rotor) -> None:
    r, alerts, clock, usage, started, _ = rotor(accounts=("a", "b", "c"))
    usage["windows"] = _w((95.0, None), (10.0, None))
    _tick(r, clock)
    assert "At 100% the supervisor changes to the next account by itself" in alerts.sent[0][1]
    r.said.clear()
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == ["b"] and [e for e, _ in alerts.sent] == ["usage-high"]


def test_no_alert_of_a_change_carries_a_login_email(rotor, monkeypatch, capsys) -> None:
    home = Path(os.environ["HOME"])
    _saved(home, "two@example.com", "uuid-2")
    _saved(home, "one@example.com", "uuid-1")       # live
    r, alerts, clock, usage, started, procs = rotor(order=("one@example.com", "two@example.com"),
                                                    rotate_min_s=0.0)
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    procs[0].code = 1
    _tick(r, clock)
    time.sleep(0.02)
    ca.mark_switched()
    _used_up("2", clock.now + DAY)
    _tick(r, clock)
    assert started == ["two@example.com"]
    assert [e for e, _ in alerts.sent] == ["rotate-failed", "rotate-none"]
    assert "@" not in "".join(text for _, text in alerts.sent)
    assert "one@example.com has used up" in capsys.readouterr().out


def test_a_name_that_cant_be_an_accounts_turns_it_off(rotor, capsys) -> None:
    r, _, clock, usage, started, _ = rotor(order=("a", "../b"))
    assert r.cfg.rotate == [] and "not account names: ../b" in capsys.readouterr().out
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == []


def test_a_weekly_reset_that_moves_is_logged(rotor, capsys) -> None:
    r, _, clock, usage, _, _ = rotor()
    reset = clock.now + DAY
    for at in (reset, reset + 7 * DAY, reset + 14 * DAY + 60):
        usage["windows"] = _w((1.0, None), (1.0, at))
        _tick(r, clock)
    assert "weekly reset" not in capsys.readouterr().out
    usage["windows"] = _w((1.0, None), (1.0, reset + 16 * DAY))
    _tick(r, clock)
    assert "the weekly reset of a moved from" in capsys.readouterr().out


def test_a_broken_rotation_file_is_as_none(rotor) -> None:
    r, _, clock, usage, started, _ = rotor()
    (ca.state_dir()).mkdir(parents=True, exist_ok=True)
    (ca.state_dir() / ca.ROTATE_FILE).write_text(json.dumps(
        {"full": {"uuid-b": "x", "uuid-c": ["other", 9e9], "uuid-a": ["other", 9e9]}, "week": [1], "pending": "x"}))
    assert r.rotation._load() == {"full": {}, "week": {}}
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    assert started == ["b"]


def test_a_switch_that_cannot_start_counts_as_failed(rotor, monkeypatch) -> None:
    r, alerts, clock, usage, _, _ = rotor()
    monkeypatch.setattr(ca, "start_switch", lambda name: (_ for _ in ()).throw(OSError("no")))
    usage["windows"] = _w(*FULL_WEEK)
    _tick(r, clock)
    _tick(r, clock)
    assert [e for e, _ in alerts.sent] == ["rotate-failed"]


def test_rotation_settings_load_from_the_config(tmp_path: Path) -> None:
    conf = tmp_path / "config.env"
    conf.write_text("AGENTS_ROTATE=W-1, me@Example.com\nAGENTS_ROTATE_MIN_MINUTES=90\n")
    cfg = ca.load_config(conf)
    assert cfg.rotate == ["w-1", "me@example.com"] and cfg.rotate_min_s == 5400.0
    conf.write_text("AGENTS_ROTATE_MIN_MINUTES=soon\n")
    cfg = ca.load_config(conf)
    assert cfg.rotate == [] and cfg.rotate_min_s == 3600.0


def test_start_switch_runs_auth_apart(auth_home: Path, monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(ca.subprocess, "Popen", lambda argv, **kw: seen.update(argv=argv, **kw))
    ca.start_switch("b")
    assert seen["argv"][-2:] == ["auth", "b"] and seen["start_new_session"] is True
    assert seen["stdin"] == ca.subprocess.DEVNULL


def test_auth_without_a_terminal_swaps_a_saved_login_but_never_logs_in(
        auth_home: Path, monkeypatch) -> None:
    _saved(auth_home, "b", "uuid-b")
    _saved(auth_home, "a", "uuid-a")
    monkeypatch.setattr(ca.sys, "stdin", argparse.Namespace(isatty=lambda: False))
    stopped = []
    monkeypatch.setattr(ca, "stop", lambda *sids, wait=20.0: stopped.append(sids))
    for kw in ({"name": "new"}, {"name": "a", "action": "force"}):
        with pytest.raises(SystemExit, match="needs a terminal"):
            ca.cmd_auth(_cfg(auth_home), _args(**kw))
    with pytest.raises(SystemExit, match="needs a terminal"):
        ca.cmd_reauth(_cfg(auth_home), _args())
    assert stopped == [] and _live_name() == "a" and ca.switched_at() == 0
    ca.cmd_auth(_cfg(auth_home), _args(name="b"))
    assert _live_name() == "b" and ca.switched_at() > 0


@pytest.mark.parametrize("ruled", [True, False])
def test_the_copy_alert_says_when_its_own_rules_are_lost(auth_home: Path, monkeypatch,
                                                         ruled: bool) -> None:
    _saved(auth_home, "b", "uuid-b")
    _saved(auth_home, "a", "uuid-a")
    a = _agent(auth_home, "reviewer")
    alerts = _Alerts()
    monkeypatch.setattr(ca, "send_alert", alerts)

    def settle(agents, copied, kinds, **kw):
        copied.append((agents[0], "old-id"))
        return [], True
    monkeypatch.setattr(ca, "settle", settle)
    ca.cmd_auth(_cfg(auth_home, alert_cmd="true",
                     agent_settings={"old-id": Path("x")} if ruled else {}), _args(name="b"))
    [text] = [t for e, t in alerts.sent if e == "session-copied"]
    assert ("AGENTS_AGENT_SETTINGS" in text) is ruled
