# claude-agent-supervisor

`claude-agents`: one Python file (standard library only) that keeps a Claude
Code agent running per directory under `AGENTS_ROOT`, each an interactive
`claude --remote-control NAME [--channels …]` session in tmux, resumed into
the same conversation on every start. See README.md.

```
claude-agents                  the program (run, list, attach, new, fork, rename, adopt,
                               stop, start, restart, retire, revive, auth)
claude-agents.service          systemd unit (runs `claude-agents run`)
claude-agents-unstick          an operator key's forced command: fixed verbs
                               (list, restart, recover, dialog, cron, xmpp-version,
                               xmpp-update SHA), fixed-word output; README has why
config.example.env             host-wide settings; AGENTS_* are ours, the rest
                               goes into each agent's environment
tests/test_claude_agents.py    unit tests: python3 -m pytest tests
tests/test_unstick.py
```

Rule for what is written on GitHub:

- **In the text of any GitHub issue or pull request, comments included, a reference to an issue or pull request in another repository MUST be its full HTTPS link,** for example `https://github.com/OWNER/REPO/issues/123`. A bare `#123` is only for the same repository, because GitHub links it to that repository's own number 123.

Facts it depends on (Claude Code 2.1.281; re-check on upgrades):

- Conversations are filed under `~/.claude/projects/<slug>/<session>.jsonl`,
  slug = the directory's real path with every non-alphanumeric character
  replaced by `-`; `--resume <id>` only finds them under the current
  directory's slug. A copied conversation resumes in a new directory with
  the same session ID.
- A running session writes `~/.claude/sessions/<pid>.json` with its
  `sessionId`; the conversation file appears at startup.
- `--resume` keeps the session ID and rejoins the same claude.ai Remote
  Control session; `--fork-session` gives a new ID.
- Workspace trust is inherited by subdirectories of a trusted directory.
- `claude remote-control` (the server) rejects `--channels`; the interactive
  `--remote-control` accepts it. Unapproved channels need a confirmation on
  every start, so unattended agents need `allowedChannelPlugins`.
- SIGTERM is the clean stop: Claude Code exits, stops the session's background
  tasks and leaves no fork. Ctrl-C twice is not: with a background task
  running, 2.1.282 asks "Exit and stop tasks / Move to background and exit /
  Stay", and "move to background" forks the session (`"kind": "bg"` in its
  session file, a `continued-in` record in the parent's transcript) under
  Claude Code's daemon, with the agent's name, channels and directory. A
  first Ctrl-C can also only clear a suggested prompt.
- `--session-id <uuid>` names a new session, and combined with
  `--resume <parent> --fork-session` names the fork: agents' IDs are known
  before they first run, which is why the layout can be keyed by them.
- The session file's `name` follows `/rename` and renames made in the app;
  the supervisor copies it into the agent's JSON.
- Dialogs: up to 2.1.28x the choices were numbered (`❯ 1. Yes`) over the
  footer `Esc to cancel`. 2.1.33x draws some unnumbered (`❯ Yes`) over
  `Enter to confirm · Esc to exit`, among them "This session belongs to
  another account", which every `auth` switch meets. An unnumbered choice
  can only be reached with the arrow keys, so `settle` moves the cursor
  and presses Enter only once it sees the cursor on the choice.
- Limits: Claude Code shows "Org spend limit reached · …" or "You've hit
  your limit · resets …" (older: "Claude usage limit reached") where a reply
  would be, and the session then answers nothing. The spend limit is not in
  the usage API's windows; only the screen shows it (`limit_kind`).
