"""Unit tests for claude-agents-unstick, the operator's forced command."""
from __future__ import annotations

import importlib.machinery
import json
import subprocess
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "claude-agents-unstick"
_loader = importlib.machinery.SourceFileLoader("claude_agents_unstick", str(SCRIPT))
_spec = importlib.util.spec_from_loader("claude_agents_unstick", _loader)
us = importlib.util.module_from_spec(_spec)
_loader.exec_module(us)
ca = us.ca

RULE = "▔" * 60
DIALOG = ("⏺ secret work: cat ~/client/plan.md\n" + RULE + "\n"
          "  This session belongs to another account\n\n"
          "  Started as    alice@example.com (Org)\n"
          "  Logged in as  bob@example.com (Org)\n\n"
          "  ❯ Exit Claude Code\n"
          "    Change login\n"
          "    Copy to bob@example.com (Org) and continue\n"
          "    Continue, and don't ask again for alice@example.com (Org) → bob@example.com (Org)\n\n"
          "  enter to confirm · esc to exit\n")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CLAUDE_AGENTS_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("AGENTS_ROOT", str(tmp_path / "agents"))
    (tmp_path / "agents").mkdir()
    monkeypatch.setattr(ca, "load_config", lambda: ca.Config(root=tmp_path / "agents", poll=0))
    return tmp_path


def test_the_dialogs_shape_keeps_its_words_and_masks_the_rest() -> None:
    shape = "\n".join(us.dialog_shape(DIALOG))
    assert "This session belongs to another account" in shape
    assert "enter to confirm · esc to exit" in shape            # the case shows
    assert "Continue, and don't ask again for" in shape
    for leak in ("alice", "bob", "example", "Org", "plan", "client", "secret"):
        assert leak not in shape
    assert RULE in shape


def test_a_long_screen_is_capped() -> None:
    shape = us.dialog_shape(RULE + "\n" + "\n".join(["Yes " * 80] * 35))
    assert len(shape) == us.MAX_LINES + 1 and all(len(s) <= us.MAX_WIDTH for s in shape)


def test_no_rule_no_dialog() -> None:
    assert us.dialog_shape("> \n  ? for shortcuts\n") == ["no dialog (2 lines, no rule)"]


@pytest.mark.parametrize("cmd", ["", "bash", "list; id", "restart", "restart a b",
                                 "restart ../x", "dialog $(id)", "cron now", "auth x",
                                 "list'"])
def test_anything_else_is_refused(home: Path, cmd: str, capsys) -> None:
    assert us.main(cmd.split() if cmd else [""]) == 2
    assert (ca.state_dir() / "unstick.log").read_text().split()[-1] == "refused"


def test_root_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(us.os, "getuid", lambda: 0)
    assert us.main(["list"]) == 2


def test_restart_takes_only_a_known_agent(home: Path, monkeypatch, capsys) -> None:
    cfg = ca.load_config()
    a = ca.create(cfg, "Builder")
    stopped = []
    monkeypatch.setattr(ca, "stop", lambda *sids, **kw: stopped.extend(sids))
    assert us.main(["restart", "Nobody"]) == 2 and stopped == []
    assert us.main(["restart", "Builder"]) == 0 and stopped == [a.sid]
    log = (ca.state_dir() / "unstick.log").read_text()
    assert "restart refused: no such agent" in log and "restart Builder" in log


def test_list_prints_fixed_words(home: Path, monkeypatch, capsys) -> None:
    cfg = ca.load_config()
    ca.create(cfg, "Builder")
    monkeypatch.setattr(ca, "pane", lambda sid: ca.Pane(False, 1, ""))
    monkeypatch.setattr(ca, "screen", lambda sid: DIALOG)
    assert us.main(["list"]) == 0
    assert capsys.readouterr().out == "Builder: running, stuck: account-dialog\n"


def test_cron_prints_tools_times_and_tokens_only(home: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(us, "LOG_DIR", home)
    logf = home / "forge-pr-check.log"
    logf.write_text("12:00 SYNC-FAILED fetch https://secret.example/repo token=abc\n"
                    "12:05 checked org/private-repo#12\n")
    tab = (f"*/5 * * * * forge-cron-run forge-pr-check --post >> {logf} 2>&1\n"
           "0 * * * * /home/x/client-backup.sh >> /tmp/client.log\n"
           "# */5 * * * * forge-merger >> /tmp/m.log\n")
    monkeypatch.setattr(us.subprocess, "run",
                        lambda *a, **k: us.subprocess.CompletedProcess(a, 0, tab, ""))
    us.do_cron()
    out = capsys.readouterr().out
    assert out.startswith("forge-pr-check: log changed ") and out.rstrip().endswith("SYNC-FAILED")
    assert out.count("\n") == 1
    for leak in ("secret", "token", "private", "client", "abc"):
        assert leak not in out


def test_recover_touches_only_agents_at_the_account_dialog(home: Path, monkeypatch,
                                                          capsys) -> None:
    cfg = ca.load_config()
    a, b = ca.create(cfg, "AtDialog"), ca.create(cfg, "Working")
    monkeypatch.setattr(ca, "pane", lambda sid: ca.Pane(False, 1, ""))
    monkeypatch.setattr(ca, "screen", lambda sid: DIALOG if sid == a.sid else "> \n")
    seen = []

    def settle(agents, kinds=None, **kw):
        seen.extend(x.name for x in agents)
        kinds.extend((x.name, "back") for x in agents)
        return [], True
    monkeypatch.setattr(ca, "settle", settle)
    monkeypatch.setattr(ca, "send_alert", lambda *a, **k: True)
    ca.cmd_recover(cfg, None)
    assert seen == ["AtDialog"]
    assert "AtDialog: back" in capsys.readouterr().out
    assert ca.switching_since() is None             # the marker is cleared after


def test_cron_names_only_known_tools_and_reads_only_its_logs(home: Path, monkeypatch,
                                                             capsys) -> None:
    logs = home / "cron-logs"
    logs.mkdir()
    monkeypatch.setattr(us, "LOG_DIR", logs)
    (home / "secret.log").write_text("SYNC-FAILED\n")
    tab = ("*/5 * * * * forge-acme-launch >> " + str(logs / "a.log") + "\n"
           "*/5 * * * * forge-cron-run forge-merger >> " + str(home / "secret.log") + "\n"
           "*/5 * * * * forge-cron-run forge-router >> " + str(logs / "../secret.log") + "\n")
    monkeypatch.setattr(us.subprocess, "run",
                        lambda *a, **k: us.subprocess.CompletedProcess(a, 0, tab, ""))
    us.do_cron()
    out = capsys.readouterr().out
    assert "acme" not in out                        # not a machinery tool: not reported
    assert out == "forge-merger: no log in cron-logs\nforge-router: no log in cron-logs\n"


def test_acting_verbs_refuse_without_a_log(home: Path, monkeypatch) -> None:
    cfg = ca.load_config()
    ca.create(cfg, "Builder")
    stopped = []
    monkeypatch.setattr(ca, "stop", lambda *sids, **kw: stopped.extend(sids))
    monkeypatch.setattr(us, "log_use", lambda text: False)
    assert us.main(["restart", "Builder"]) == 2 and stopped == []
    assert us.main(["recover"]) == 2


# --- the XMPP channel's install --------------------------------------------------------

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c", "init.defaultBranch=main"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run([*GIT, "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo: Path, text: str) -> str:
    (repo / "server.py").write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", text)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def xmpp(home: Path, monkeypatch: pytest.MonkeyPatch):
    """A mirror with two commits on main and one on a side branch, a source
    clone at the first, and stand-in uv and claude that record their argv."""
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    monkeypatch.delenv("UV_TOOL_DIR", raising=False)
    mirror = home / "mirror"
    mirror.mkdir()
    _git(mirror, "init", "-q")
    first = _commit(mirror, "one")
    second = _commit(mirror, "two")
    _git(mirror, "checkout", "-qb", "side")
    side = _commit(mirror, "side")
    _git(mirror, "checkout", "-q", "main")
    src = home / ".local/share/xmpp-mcp-src"
    subprocess.run([*GIT, "clone", "-q", str(mirror), str(src)], check=True)
    _git(src, "remote", "set-url", "origin", "https://user:secret@example.invalid/xmpp-mcp.git")
    _git(src, "checkout", "-q", "--detach", first)
    monkeypatch.setattr(us, "MIRROR_URL", str(mirror))
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True)
    calls = home / "calls"
    for tool in ("uv", "claude"):
        f = bindir / tool
        f.write_text(f'#!/bin/sh\necho "{tool} $*" >> {calls}\nexit ${{FAKE_{tool.upper()}_RC:-0}}\n')
        f.chmod(0o755)
    site = home / ".local/share/uv/tools/xmpp-mcp/lib/python3.12/site-packages"
    (site / "xmpp_mcp").mkdir(parents=True)
    (site / "xmpp_mcp/server.py").write_text("def keep_the_handshake(): pass\n")
    dist = site / "xmpp_mcp-0.1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.4\nName: xmpp-mcp\nVersion: 0.1.0\n")
    (dist / "direct_url.json").write_text(json.dumps(
        {"url": src.as_uri(), "dir_info": {}}))
    plugins = home / "claude/plugins"
    plugins.mkdir(parents=True)
    (plugins / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
        "xmpp@xmpp-mcp": [{"scope": "user", "version": "0.1.1", "installPath": "/x/secret",
                           "gitCommitSha": first}]}}))
    return {"src": src, "first": first, "second": second, "side": side, "calls": calls}


def test_xmpp_version_reports_fixed_facts_only(xmpp, capsys) -> None:
    assert us.main(["xmpp-version"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == [
        f"source clone: {xmpp['first']} from https://example.invalid/xmpp-mcp.git",
        "package xmpp-mcp: 0.1.0, from the source clone",
        "channel handshake fix: yes",
        f"plugin xmpp@xmpp-mcp (user): version 0.1.1, commit {xmpp['first']}",
    ]
    assert "secret" not in out and "user:" not in out


def test_xmpp_version_with_nothing_installed(home: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "none"))
    assert us.main(["xmpp-version"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "source clone: no clone", "package xmpp-mcp: not installed", "channel handshake fix: no",
        "plugin xmpp@xmpp-mcp: not installed"]


@pytest.mark.parametrize("url, shown", [
    ("https://ghs_tok@github.com/o/r.git", "https://github.com/o/r.git"),
    ("https://x-access-token:abc@github.com/o/r", "https://github.com/o/r"),
    ("git@github.com:o/r.git", "github.com:o/r.git"),
    ("https://github.com/o/r.git\nevil", "unreadable"),
])
def test_origin_loses_its_userinfo(url, shown) -> None:
    assert us.strip_userinfo(url) == shown


@pytest.mark.parametrize("cmd", ["xmpp-update", "xmpp-update main", "xmpp-update HEAD~1",
                                 "xmpp-update " + "A" * 40, "xmpp-update " + "a" * 39,
                                 "xmpp-update " + "a" * 41, "xmpp-update --upload-pack=x",
                                 "xmpp-update " + "a" * 40 + " https://evil.invalid/r.git",
                                 "xmpp-version now"])
def test_xmpp_verbs_take_only_a_full_sha(home: Path, cmd: str) -> None:
    assert us.main(cmd.split()) == 2
    assert (ca.state_dir() / "unstick.log").read_text().split()[-1] == "refused"


def test_xmpp_update_moves_to_a_commit_on_the_mirror(xmpp, capsys) -> None:
    assert us.main(["xmpp-update", xmpp["second"]]) == 0
    assert _git(xmpp["src"], "rev-parse", "HEAD") == xmpp["second"]
    calls = xmpp["calls"].read_text().splitlines()
    assert calls == [
        f"uv tool install --force --reinstall xmpp-mcp[webhook] @ {xmpp['src'].as_uri()}",
        "claude plugin marketplace update xmpp-mcp",
        "claude plugin update xmpp@xmpp-mcp"]
    out = capsys.readouterr().out
    assert f"{xmpp['first']} -> {xmpp['second']}" in out and "restart NAME" in out
    log = (ca.state_dir() / "unstick.log").read_text()
    assert f"xmpp-update {xmpp['second']}" in log
    assert f"xmpp-update done: {xmpp['first']} -> {xmpp['second']}; package 0.1.0" in log
    assert "secret" not in log and "secret" not in out


def test_xmpp_update_refuses_a_commit_off_the_mirrors_main(xmpp, capsys) -> None:
    assert us.main(["xmpp-update", xmpp["side"]]) == 1
    assert us.main(["xmpp-update", "f" * 40]) == 1
    assert _git(xmpp["src"], "rev-parse", "HEAD") == xmpp["first"]
    assert not xmpp["calls"].exists()
    assert "not on the mirror's main" in (ca.state_dir() / "unstick.log").read_text()


def test_xmpp_update_puts_the_old_commit_back_when_the_install_fails(xmpp, monkeypatch,
                                                                    capsys) -> None:
    monkeypatch.setenv("FAKE_UV_RC", "3")
    assert us.main(["xmpp-update", xmpp["second"]]) == 1
    assert _git(xmpp["src"], "rev-parse", "HEAD") == xmpp["first"]
    assert [c.split()[0] for c in xmpp["calls"].read_text().splitlines()] == ["uv"]
    assert f"install exited 3; clone back at {xmpp['first']}" in (
        ca.state_dir() / "unstick.log").read_text()


def test_xmpp_update_leaves_a_changed_clone_alone(xmpp, capsys) -> None:
    (xmpp["src"] / "server.py").write_text("local edit")
    assert us.main(["xmpp-update", xmpp["second"]]) == 1
    assert _git(xmpp["src"], "rev-parse", "HEAD") == xmpp["first"]
    assert not xmpp["calls"].exists()


def test_xmpp_update_with_no_clone(home: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(home))
    assert us.main(["xmpp-update", "a" * 40]) == 1
    assert "no source clone" in capsys.readouterr().err


def test_xmpp_update_refuses_without_a_log(xmpp, monkeypatch) -> None:
    monkeypatch.setattr(us, "log_use", lambda text: False)
    assert us.main(["xmpp-update", xmpp["second"]]) == 2
    assert _git(xmpp["src"], "rev-parse", "HEAD") == xmpp["first"]
