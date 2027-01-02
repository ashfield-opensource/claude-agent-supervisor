# claude-agent-supervisor

Long-lived [Claude Code](https://code.claude.com) agents, one per directory,
kept running by systemd. Each agent is:

* an interactive `claude --remote-control NAME` session, so **claude.ai and
  the Claude app** list it and can open it;
* optionally listening on **channels** (`--channels`: Telegram, Discord, XMPP,
  your own), so events are pushed into it as they happen;
* in its own window of the supervisor's **tmux** server, for local access
  over ssh (`claude-agents attach NAME`): debugging, and commands that only
  work at the terminal;
* **resumed into the same conversation** whenever it starts: after a crash,
  a reboot, or Remote Control giving up during a network outage.

## Why not `claude remote-control`?

The Remote Control server (`claude remote-control --spawn …`) runs sessions
as headless children with a fixed command line. It rejects `--channels` and
cannot pass it to its sessions (`Error: Unknown argument: --channels`, Claude
Code 2.1.281), so **its sessions never receive channel events**. The
interactive form, `claude --remote-control NAME`, takes `--channels` like any
interactive session. It needs a terminal, which tmux provides, and something
to keep it running and resume it, which is this.

If you don't need channels, the Remote Control server may be all you need.
This adds channels, plus local terminal access and forks, while keeping its
property that nothing has to be recorded per agent.

## One agent, one session

An agent is two entries in `AGENTS_ROOT`, named by its Claude Code session
ID, which never changes:

```
~/agents/3f2a91c0-….json       its name, and what the supervisor notes about it
~/agents/3f2a91c0-….worktree   where it works: a directory, a git worktree,
                               or a symlink to one anywhere
```

* **The session ID is the key.** The conversation is that session: resumed by
  ID when it exists, otherwise started with that ID (`--session-id`), so the
  supervisor never has to guess which conversation belongs to which agent,
  and a directory never needs renaming.
* **The name lives in the JSON and follows the session.** Rename an agent
  anywhere (in the app, with `/rename`, or with `claude-agents rename`) and
  the supervisor copies the session's new name into the JSON within a poll.
  Every command takes the current name, the session ID, or an unambiguous
  prefix of it.
* **It appears in the app by itself.** Each session registers with claude.ai
  as it starts, under its name, and after a restart it rejoins the same
  claude.ai session.
* The JSON also records whether the agent is stopped, a fork waiting to
  start, and where an adopted agent came from.

**Only `AGENTS_ROOT` counts.** The supervisor never looks at git: a
repository can have any number of worktrees anywhere, and none is an agent
unless it has a pair in `AGENTS_ROOT`. Keep that directory for agents only.
Hidden entries (`.retired/`, …) are ignored.

**Converting the old layout.** Earlier versions used a directory named after
the agent (`~/agents/claude-dev`). The supervisor converts one of those by
itself: it stops the agent cleanly, moves its directory to
`<session-id>.worktree` (a git worktree by git), files its conversation
under the new path, writes the JSON, and resumes it.

## Commands

```
claude-agents list                          agents, state, session IDs, claude.ai links
claude-agents attach AGENT                  its terminal (tmux; detach with C-b d)

claude-agents new NAME [--dir PATH | --repo PATH] [--prompt-file FILE] [--model MODEL]
                                            a new agent: in a new directory, a symlink
                                            to PATH, or a new git worktree of PATH
                                            (FILE: its opening prompt, sent once)
                                            (MODEL: its own, on every start; "model" in its JSON)
                                            ("env" in its JSON: its own environment
                                            over config.env's, e.g. XMPP_AUTO_JOIN)
claude-agents fork AGENT NAME [--dir PATH]  a new agent from a copy of AGENT's conversation
claude-agents rename AGENT NAME
claude-agents stop AGENT                    pause it; it stays stopped
claude-agents start AGENT                   let it run again (resuming its conversation)
claude-agents restart AGENT                 clean stop; the supervisor resumes it at once
claude-agents retire AGENT                  stop it and move it to AGENTS_ROOT/.retired
claude-agents revive AGENT                  move it back; it resumes where it left off
claude-agents adopt (--session ID | --dir PATH) [--name NAME] [--move] [--dry-run] [--replace]
                                            take over a session running elsewhere
claude-agents auth [NAME [force|adopt|login|delete]]  the Claude account in use; switch every agent
                                            to saved account NAME, or log in and save it;
                                            force: log in afresh; delete: forget NAME;
                                            adopt: also move agents whose last account
                                            was never saved
claude-agents reauth                        log in again as the account in use
```

In tmux, each agent is a session named by its session ID, with its one
window named after the agent and renamed when the agent is. Once attached,
`C-b s` (sessions, shown by their agent's name) or `C-b w` (windows) lists
every agent by name and switches between them.

`AGENT` is a name, a session ID or an ID prefix. **Don't move an agent's
worktree by hand.** Its conversation is filed under the worktree's path, so a
moved agent would start afresh. `retire`/`revive` move it with its
conversation. Nothing is ever deleted: a retired agent keeps its files and
its conversation.

**Renaming.** `rename` types `/rename NAME` into a running agent's session,
so the session renames itself and the supervisor follows. For a stopped
agent it changes the JSON, and the session takes the name when it next
starts.

**Forking.** `fork AGENT NAME` makes the child's worktree: a new git worktree
of the parent's repository on a branch named NAME if the parent is in one,
else a plain directory, or `--dir`. It files a copy of the parent's
conversation under the child's worktree (`--resume` searches by directory),
and the child starts with `--resume <parent> --fork-session --session-id
<its own>`. The child has the parent's history but a session of its own: its
own claude.ai session, and its own identity on any channel that derives one
from the session. The parent carries on untouched. An agent can fork itself
by running the command.

**Stuck at a prompt.** Remote Control doesn't pass every dialog to the app:
auto mode's confirmation after repeated blocks ("4 consecutive actions were
blocked … Do you want to proceed?") appears only in the terminal, so the app
shows an agent that simply never answers. With `AGENTS_ALERT_CMD` set, the
supervisor looks at each agent's screen on every poll. When one has sat at a
dialog for `AGENTS_ALERT_AFTER` seconds, it runs the command once with a
message naming the agent, the host and what the dialog asks. It runs it once
more when the dialog goes. The command decides where alerts go: chat, mail, a
push service (`config.example.env` sends them to a chat room). Answer the
dialog with `claude-agents attach AGENT`.

**After an account switch.** `auth` records each agent's outcome in
`last-switch.json` in the state directory, shows it at the end of
`claude-agents list`, and runs the alert command once (`$ALERT_EVENT`
`switch`). It sends one line when every agent came back, and otherwise one
line per agent. Each outcome is one of a fixed set of words, never screen
text: `back`, `back, on a copy`, `stuck: account-dialog`, `stuck:
confirmation`, `stuck: feedback-draft`, `stuck: spend-limit`, `stuck:
usage-limit`, `stuck: model-limit` (with its reset), `stuck: sign-in`, `stuck: dialog`, `stuck:
unread-account-dialog`, `stuck: no-remote-control`, `stuck: not-running`,
`stopped: no-choice`, `stopped: cursor` or `stopped: copy-failed`. So the
alert can go to whoever looks after the supervisor without carrying the
agents' work.

**Recovering a switch without signing in.** `claude-agents recover` does
what `auth` does after its login, for agents a switch left at Claude Code's
account dialog or its confirmation: it answers "don't ask again" (or a copy),
restarts once so Remote Control starts, and wakes each agent with the fixed
wake line. It touches no agent at any other screen, types nothing else, and
reports (and alerts, event `switch`) in the same fixed words.

**An operator's key.** `claude-agents-unstick` is the forced command for a
key that may unstick the agents and do nothing else, in the agents' user's
`authorized_keys` (never root's):

    restrict,command="/path/to/claude-agents-unstick" ssh-ed25519 AAAA... operator

It takes exactly one of `list`, `restart NAME`, `recover`, `dialog NAME`,
`cron`, `xmpp-version` or `xmpp-update SHA` from `SSH_ORIGINAL_COMMAND`, and
refuses anything else. Its output is
in fixed words: `list` gives each agent's state, `dialog` the shape of a stuck
dialog with every word not in its own word list printed as `x`, and `cron`
each machinery job's tool, when its log last changed and the last status word
from a fixed set, never a log line. `cron` names only the machinery's own
tools and reads logs only under `~/cron-logs`. Every use is logged to
`unstick.log` in the state directory, and `restart`, `recover` and
`xmpp-update` refuse if that line can't be written.

`xmpp-version` and `xmpp-update` keep the XMPP channel's install current
(xmpp-mcp, installed with `uv tool install` from a clone in
`~/.local/share/xmpp-mcp-src`, with its plugin's marketplace on that clone).
`xmpp-version` prints the clone's commit and origin (without credentials),
the installed package's version and where it came from, whether it has the
channel handshake fix, and the plugin's version and commit. `xmpp-update SHA`
takes only a full 40-hex commit: it fetches the fixed public mirror's `main`
with no credential (the URL is in the wrapper, never an argument), refuses a
commit that isn't on it or a clone with local changes, checks the commit out
detached, reinstalls the package from that checkout (putting the old commit
back if the install fails), refreshes the plugin's marketplace, and logs the
old and new commit and versions. Running agents keep the old server until
each is restarted (`restart NAME`).

The filters keep the agents' work from the key's holder, not the key from
the agents: the wrapper and `claude-agents`, which it loads, are the agents'
user's own files. So add the key line only at a pinned version that the
host's reviewers have read, and have them read again before moving the pin.
A change to the wrapper, or to anything it calls (`screen`, `switch_kind` and
the dialog matchers, `settle`, `cmd_recover`, `stop`), is a new reading.

**Not answering.** An agent out of credit, or at a dialog the screen check
missed, goes on taking messages into its queue and never reads them. When an
idle agent's transcript has ended in a queued, unread message for 15 minutes,
the same command runs once (`$ALERT_EVENT` `not-answering`), and once more
(`answering`) when it reads again.

**Quiet.** A turn that hangs (a tool call that never returns, a lost API
stream) shows no prompt and leaves nothing unread, so neither check above
sees it. When an agent has been busy for 2 hours and nothing has been
written to its transcript, or to any of its subagents', for 30 minutes, the
same command runs once (`$ALERT_EVENT` `quiet`), and once more (`active`)
when it writes again or is no longer busy (its turn ended, or it stopped). A
long build or test run is busy and quiet too, which is why the wait is long.
Busy time alone is no alert: turns run back to back from a queue read as one
long busy spell.

**Spend and usage limits.** Claude Code says so where a reply would be when
the organisation's spend limit or a usage window stops it. The supervisor
reads the last 30 lines above each running agent's prompt for that notice
and, at each change, runs the same command (`$ALERT_EVENT` `limit`) with
fixed words: `NAME on HOST is stuck: spend-limit` (or `usage-limit`), and
`NAME on HOST is past its spend-limit` when it has gone. One model's own
limit ("Your Fable limit resets …") is `model-limit, resets 04:00Z`: it stops
only agents on that model, so it counts for the push only when no other agent
on the host can go on. A spend limit isn't
one of the account's usage windows, so while any agent shows one the usage
push (below) reports state 2.

**Signed out.** When the login is gone or refused, Claude Code answers every
message with a line such as "Not logged in · Please run /login". The
supervisor reads it the same way, and the status line under the prompt that
says so before any message comes, and runs the command (`$ALERT_EVENT`
`sign-in`) at the first agent that shows it: `NAME on HOST is stuck:
sign-in`. The login is shared, so the rest of the host is about to stop. The
supervisor sends this itself, so send these alerts to somebody who doesn't
run on the same login.

**Before the sign-in ends.** A Claude sign-in lasts about a month, and only a
person can make a new one. The supervisor reads the end of the one in use
from Claude Code's own file and runs the command (`$ALERT_EVENT` `sign-in`,
`$ALERT_AGENT` empty) 7 days before it, 2 days before it and when it has
come: `HOST: the Claude sign-in in use ends 2027-01-13 13:27Z, in 6 days. …`.
The alert never says which account; the host's log does. `claude-agents
list` shows the account in use and the same end, and
`claude-agents auth` that of each saved account too: a saved account brings
its old end back when you switch to it. `claude-agents reauth` renews the
one in use, `claude-agents auth NAME force` another. With a Claude Code that doesn't record the end, nothing is
said but one line in the log. Once the sign-in has run out, or while a session shows
a signed-out notice, the supervisor types `/remote-control` into it only every
30 minutes: it can't connect then.

**A memory ceiling per agent.** An agent's tests run as its children, so
one runaway test can take the whole host's memory and starve every other
agent (one reached 38 GB in four minutes). With `AGENTS_MEMORY_MAX` set (e.g.
`10G`), each agent runs in its own transient systemd scope with that
`MemoryMax`, swap capped and `OOMPolicy=continue`, so the kernel kills the
process that ran out and nothing else: not the agent's session, which
systemd's default policy would stop along with it. It needs a user manager with the memory
controller delegated; the supervisor tries a capped scope at startup and, if
it can't make one, logs that and runs agents uncapped. A cap applies as each
agent next starts (`claude-agents restart AGENT`).

**A CPU weight per agent.** Every build or test an agent starts sizes
itself to all the host's CPUs, so a few at once leave the host with far more
runnable threads than cores, and everything else on it (a CI runner, say)
gets a thin slice. With `AGENTS_CPU_WEIGHT` set (e.g. `25`; systemd's default
is 100), each agent's scope gets that `CPUWeight`: under contention the CPUs
are shared in proportion to weight instead. On an idle host it costs nothing.
It uses the same scope as the memory ceiling, and applies as each agent
next starts.

**Auto-mode rules for one agent.** The machine's `~/.claude/settings.json`
applies to every agent on it. `AGENTS_AGENT_SETTINGS="SESSION-ID=/path/file.json"`
(several separated by commas) gives one agent some auto-mode rules of its own,
which Claude Code adds to the machine's. It goes by the agent's whole session
ID (`claude-agents list` shows it), as a rename doesn't change that and a fork
gets a new one:

```json
{"autoMode": {"environment": ["Trusted repo: …"], "allow": ["…"]}}
```

- The file may hold `autoMode.environment` and `autoMode.allow` and nothing
  else. A permission, a hook, a variable or `soft_deny` in it refuses the whole
  file. `"$defaults"` is always put in front, so nothing is replaced.
- Its rules may take 8,000 bytes at most, as they go on the agent's command line.
- With a refused, broken or missing file the agent starts without its rules,
  and the supervisor logs why and alerts (event `settings`). An ID that no agent
  has is logged when the supervisor starts.
- It's read when the agent starts, so a change applies from its next start. To
  withdraw a rule at once, change the file and run `claude-agents restart AGENT`.
- An agent that goes on from a copy of its conversation (event
  `session-copied`) has a new session ID and starts without its rules: put the
  new ID in the setting.
- **It widens what that agent may do without asking.** Keep the file in a
  repository where a change needs approval, and have the reviewed version
  copied to the machine; the supervisor doesn't check where it came from. An
  agent that runs as the same user could write to it, as to `settings.json`.

**Remote Control after a login change.** When the machine's claude.ai login
changes (a new plan, logging out and in), every session's Remote Control drops
with "Remote Control disconnected … run /remote-control". The supervisor
reads that from the session's transcript, not its screen: a resumed session
repaints an old "disconnected" line before its new connection is up, and the
transcript carries a time, so only a record written since this process
started counts. Remote Control that never came up in this process counts
as down too, once the process is 3 minutes old with no "active" record of its
own: an account dialog answered by hand leaves it unstarted, and writes no
"disconnected" line. Once the agent is idle, Remote Control has read as down on two
checks 15 seconds apart, and no dialog is open, it types `/remote-control` for
it (at most every 2 minutes per agent), which reconnects it to the account now
logged in.

**Switching Claude accounts.** `claude-agents auth` shows the account in use
and the saved ones. `claude-agents auth NAME` switches every agent to saved
account NAME: it stops them all, saves the live login back under its own name
first (Claude replaces the refresh token as it runs), writes NAME's in, and
lets them resume. For a NAME not yet saved, it saves the live account, logs
out locally, runs `claude auth login` for you to complete, and saves the
result as NAME; if that fails, the previous account is put back, and if there
was none the agents stay stopped rather than resume at a login prompt. It
refuses while any other `claude` process of yours runs. NAME is best the
login's email, in any case (`claude-agents auth you@example.com`); it may also
be any name of a-z, 0-9, `.`, `_`, `+`, `@` and `-`, up to 64, not starting
with `.` or `-`. A live login with no saved name is saved under its email. A
saved account is
`~/.claude/claude-agents-account-NAME.json`, mode 600, holding the two parts
of the login that `~/.claude.json` and `~/.claude/.credentials.json` keep.
Like them, it is plain JSON on disk: on a host whose home directory isn't
on an encrypted volume, every saved account's refresh token sits there
unencrypted. Encrypt the volume that holds `/home`.

`claude-agents auth NAME force` logs in afresh as NAME, ignoring its saved
login (and replacing it), even when NAME is the account in use. A login as
any other account is refused and nothing is saved; to give NAME to another
account, delete it first.
`claude-agents reauth` does that for the account in use, so you needn't know
which it is; it also works when Claude Code has dropped the login. In both,
the login from before is put back when the new one is refused (the browser
was signed in as somebody else), if there was one. The agents stop for as
long as it takes, as in a switch.
Without `force`, naming the account in use renews nothing, so when every agent
already runs under it `auth` says so and stops none of them.
`claude-agents auth NAME login` signs in to a saved account again without
moving any agent (see "Proving a saved sign-in" below).

`claude-agents auth NAME delete` deletes NAME's saved login, switching
nothing; it refuses the account in use, and also drops the moves approved
for NAME (below) unless a `claude` runs, which rewrites that file itself.

**Every agent stays on the account it last ran under, unless `auth` moves
it.** Claude Code asks before resuming a session under an account other
than the one it started under ("This session belongs to another account"),
and an unattended agent sits at that question unseen; its "don't ask
again" answer is kept for the whole host, so it can't be the guard. So each
agent's JSON records `account`, the account it last started under, and the
supervisor starts an agent only under that account: one whose account
differs is held, logged, and reported once through `AGENTS_ALERT_CMD`
(`account-moved`) until `auth` moves it. Only a switch by `auth` moves
agents, and only to a saved account: it records the new account for
each and writes Claude Code's own approval of that one move
(`approvedAccountMoves` in `~/.claude.json`), so the agents resume with no
dialog. The log and the alert name an account that isn't saved by the start
of its ID. A saved one is named in the log and on the screen as it is saved,
login emails included; an alert says "a saved account" for such a name. While the live account isn't an agent's own, the supervisor also
doesn't type `/remote-control` into it if its Remote Control drops: Claude
Code would carry it on as a copy under the live account, with a new ID. It
says so once (`account-moved`), and `auth` moves the agent. An
`AGENTS_ALERT_CMD` that passes on only some kinds of `$ALERT_EVENT` must
include `account-moved`, or nobody hears of an agent held or left without
Remote Control.
An agent found at the dialog outside a switch is stopped and reported
(`account-dialog`), never answered.

**An agent moved here from another host** last ran under that host's
account. Copy its worktree and conversation, and last its JSON, with
`"stopped": true`, `"moved_from": "<the other host>"` and the `account` and
`account_org` it has there. Then `claude-agents start NAME --moved` lets
this one agent go on under this host's account: it records the account and
writes the same approval as `auth`. It refuses, and changes nothing, unless
the agent is stopped and has all of that and its conversation. No sign-in
changes and nobody else restarts. Claude Code knows no narrower approval
than these two accounts on the whole host; every other agent is still held
by its own record, and one with `moved_from` but no `account` is held too.
`moved_from` is dropped, so it works once per move.

**An account that was never saved.** Approving a move needs the old
account's two IDs, not its login. Each agent's JSON keeps them (`account`
and `account_org`), so `auth` can move an agent whose account was changed by
hand and never saved. A record from an older version has no `account_org`
until the agent next starts under its own account. If that account is gone,
the agent is held, and the message says to run `claude-agents auth NAME
adopt`. That is a switch like any other (every agent restarts, and NAME may
be the account in use), but it also moves those agents, without the
approval: each meets Claude Code's question, and `auth` answers it as below,
following a copy if that is all it offers. A stopped agent isn't adopted,
since nothing would watch it: `claude-agents start` it first.

If `auth` reports an adopted agent as stopped at that question, finish by
hand. In the agent's directory run `claude --resume SESSION-ID`, answer
"don't ask again" and quit, then `claude-agents start AGENT`: its record
already names the new account. If the question offers only a copy, take it,
quit, and run `claude-agents adopt --session NEW-ID --name AGENT --replace`.

**After a switch, `auth` checks that every agent comes back** (up to 4
minutes). It reads each agent's screen; inside its own switch it answers
the account dialog with "don't ask again" and confirms it (then restarts
the agent once, since remote control doesn't start while the dialog is up),
and discards an unsent feedback draft (Esc: nothing is sent). Where the
account dialog has no "don't ask again" (the account the session started
under isn't known to this one), it chooses "Copy to <account> and
continue", found by its words, not its place in the list, and confirms it if
asked. The copy is a new session with a new ID, so once its conversation is
filed `auth` moves the agent onto it: same name, same directory, every field
of its record but the ID, plus `copied_from`. The old record goes to
`.retired` (nothing is deleted), and the supervisor resumes the copy, which
also starts remote control. The agent's line in the report says it carries
on as a copy, and so under a new XMPP address, and with `$AGENTS_ALERT_CMD`
an alert (`session-copied`) names the old and new session IDs, since that
address is how its peers reach it. Rules of its own
(`AGENTS_AGENT_SETTINGS`) are listed by session ID, so the copy runs without
them until the list has the new ID; the alert says so. The new record is written before the
old one leaves, and a step that fails is undone, so the name always has an
agent (the old one, stopped, if the move didn't finish). A dialog with neither choice
stops the agent and leaves it for a person. Each agent that comes back at work with "/remote-control is
active" is sent a short message saying it was restarted. It then prints one
line per agent (name, session ID, remote control, state). For one left with
no remote control it says whether that dropped after the switch or has no
record since it. If any didn't come back, it exits 1 and its last line names
them, each with its outcome.

**An alert when the account is nearly used up.** With `AGENTS_ACCOUNTS`
(saved account names, in the order the alert lists them), the supervisor
reads the live account's usage every 5 minutes (`GET
https://api.anthropic.com/api/oauth/usage`, with the live access token in
the `Authorization` header only, through no proxy and following no
redirect). Only the 5-hour window and the weekly window for all models
count, since only they stop all work; a full per-model window, a full usage
credits window while the plan has room, or a window it doesn't know is named
in the log and no more. When one that counts reaches `AGENTS_USAGE_ALERT_AT`
percent (default 90), or, for a window rising slowly, the
higher level that still leaves 3 hours at its rate (from the first to the
last read of it over the past day, once they span an hour; a window that
fell starts again), it alerts once through `AGENTS_ALERT_CMD` (`usage-high`, with
`$ALERT_AGENT` empty), naming the account in use, when its window resets,
and each listed account with what it knows of it: in use, used up until a
time (an account it saw at the mark while in use, until its window resets;
an hour if the read gave no reset time; kept in the state directory's
`accounts.json`), not saved, or unknown until in use (only the live
account's usage can be read). A person then picks one and switches with
`claude-agents auth NAME`. **It switches by itself only with
`AGENTS_ROTATE`** (below). A window
at its mark counts as near until its percentage falls, however slowly the
agents work meanwhile. It alerts again only after that, or for another account. It
says `usage-unknown` once at the second failed read in a row (with
`AGENTS_USAGE_PUSH_URL` too, without `AGENTS_ACCOUNTS`); a failed read
is logged by its HTTP status, or its type, only. The access token it reads
with is renewed only by Claude Code, at an agent's next request, so with
every agent idle (at a usage limit, say) it lapses after some hours. The
supervisor then doesn't send it: no agent can have used the account since,
so the usage is taken as its last good read, with each window whose reset
has passed counted empty, and logged as such: for an hour after that read
(another machine on the account could spend it meanwhile), or, if the read
was at a limit, until 15 minutes past the last full window's reset, but
never more than six hours. After that it is unknown. Since alerts carry
the names, a name that looks
like a login email turns the alerts off at start, with a log line that
doesn't print it: save the accounts under plain names (`claude-agents auth
work-1`). Unset: no reads.

**Changing the account by itself.** With `AGENTS_ROTATE` (saved account
names, in order), the supervisor changes every agent to the next account
once the one in use is at 100% of its weekly or its 5-hour window, also
while usage credits could still pay for work. It runs `claude-agents auth
NAME` as a process of its own: the same stop, save, swap, restart and check
a person gets, with its output in the state directory's `rotate.log`.

- **Which one:** the list's order, from the account in use onwards and
  round at the end. List them by the time their week resets: a week comes
  back every seven days, so that order lasts, and the next one is always the
  one that resets first. It passes over an account that isn't saved, whose
  sign-in has ended, or that it has seen used up, until that window resets.
  It sees an account's usage only while it's in use, so one used up
  elsewhere is found out after the change.
- **When:** at once for the weekly window. For the 5-hour one too, unless it
  resets within 30 minutes: then it waits for that. Never within
  `AGENTS_ROTATE_MIN_MINUTES` (default 60) of any change, by hand or not.
- **Not when a new sign-in is needed.** While an agent's screen asks for
  one, or the sign-in in use has ended, it changes nothing: the alert
  `sign-in` says that a person is needed, and `claude-agents reauth` signs
  in. It never signs in itself. When the usage can't be read, it doesn't
  act either, nor in the first 5 minutes after the supervisor's start, when
  the screens may not show it yet.
- **Never two changes at once.** `auth NAME`, `reauth` and `recover` refuse,
  with nothing stopped, while another change runs, and so does the
  supervisor's own.
- **When a change fails** (`auth` exits non-zero, for instance because an
  agent didn't come back), it alerts (`rotate-failed`) and does nothing more
  until a person has run `auth NAME` or `reauth`.
- **When no account is free,** it says so once (`rotate-none`), with the
  time the next one is.

Each change is alerted (`rotate`). These alerts name no account; the host's
log names them, and says which were passed over and why. The list may hold
login emails. A name that can't be an account's turns it off at start, with
a log line. If the supervisor is stopped during a change, it lets the swap
of the login finish first. It needs `AGENTS_ENCRYPTED_HOME=yes` (below), and
is off without it. Unset: off.

**Proving a saved sign-in.** A saved sign-in can be dead although its end is
still ahead, and only Claude Code can tell. With `AGENTS_ENCRYPTED_HOME=yes`
in the config file, which says that the home is on encrypted storage:

- **Before a change stops any agent,** `auth NAME` proves NAME's saved
  sign-in. If it's dead, nothing is stopped or changed, and it exits 76; the
  supervisor's own change then takes the next account on its list. If it
  can't be told (no network, no answer within two minutes), a change by
  itself does nothing either (exit 77) and passes that account over for half
  an hour; a person's goes on, and says so.
- **Once a day** the supervisor proves every account of `AGENTS_ROTATE` that
  isn't in use (`claude-agents prove`, its output in `rotate.log`). A dead
  one is alerted once (`saved-sign-in`, without its name), and
  `claude-agents auth` shows which it is.
- **`claude-agents auth NAME login`** signs in to a saved account again, at a
  terminal. No agent is moved, and the saved sign-in is replaced only by a
  whole one of the same account.

*How:* the sign-in is copied into `~/.claude-agents-sign-in` (mode 700, its
files 600), marked as expired so that Claude Code has to renew it, and Claude
Code is asked for one word there, without tools, plugins, hooks or MCP
servers. What counts is the renewal, not the answer. The renewed sign-in goes
back into the saved file and the folder is deleted. **Leave that folder out of
any backup of the home.** After a kill or a power cut the supervisor's next
start puts the sign-in back, if it's whole, of the same account and newer than
the saved one; if that isn't certain it leaves both alone and alerts
(`saved-sign-in`, once), and `auth NAME` for that account changes nothing
until it's settled. Stopping the supervisor ends a proof and waits until the
sign-in is back. Don't open the files in the folder: once the sign-in is
given up, delete it, the same day, and log in again.

**Pushing the usage state.** With `AGENTS_USAGE_PUSH_URL` (an `https://`
URL; any other turns it off with a log line), each usage read, every 5
minutes, also POSTs `{"generated": <unix seconds>, "state": N}` there, with
N 0 when every window that counts is below its mark (above), 1 at or
above it (or at 100% with usage credits still to draw on), 2 at 100% without
any or while any agent's screen shows a spend or usage limit, and 3 when the
read failed or had neither window (a lapsed token isn't a failed read for a
while; see above). At 1 or 2 it adds `"window"`, the window
that set the state, as a number: 1 the 5-hour window, 2 the weekly one (it
wins a tie), 3 a screen's spend or usage limit while neither window is at
98% (a screen's limit is put down to a window only when that window is all
but full). For 1 and 2 it adds `"resets"` too, that window's
reset in unix seconds. A 5-hour limit passes by itself within hours; a weekly
or spend limit is what a seat switch is for, and the inbox can now tell them
apart. Each change of state is logged with every window's name, level and
reset. In every state it adds `"login_ends"`, when the sign-in in use ends
(unix seconds; left out when the login doesn't say), so that whoever collects
the pushes can warn by a route that needs no agent on this host. A switch
brings the other account's end with it. Every value is a number; it carries no account name and no other
key. It reads usage even without `AGENTS_ACCOUNTS`, which only adds the
alert. The bearer token is 64 hex digits (32 random bytes) in
`AGENTS_USAGE_PUSH_TOKEN_FILE` (default
`~/.config/claude-agents/usage-push.token`). The file must be the
supervisor's user's and mode 600, and belongs on encrypted storage. It is
read at each push, so a token put in place later is picked up without a
restart. Without a usable file nothing is sent, which is logged once. The
token goes in the `Authorization` header only, through no proxy and following
no redirect, with a 10-second timeout, as `User-Agent: claude-agents` (the inbox's tunnel
refuses urllib's default), and at most one push a minute. A
failed push is logged by its type only, never the token or the reply.

**Background forks.** Interrupting an agent at its terminal (Ctrl-C twice)
while it has a background task running makes Claude Code offer "move to
background and exit". That forks the session under Claude Code's daemon, and
the fork carries on with the agent's work, under its name, beside the agent
the supervisor restarts. The supervisor never stops agents that way: it uses
SIGTERM, which leaves no fork. It reports any fork of an agent it finds, once,
in its log and through `AGENTS_ALERT_CMD`, with the command to stop it. To
detach from an agent's terminal, use `C-b d`, not Ctrl-C.

**What can't be done**: creating an agent from the Claude app's "new
session". That belongs to the Remote Control server. Create agents by
command, or ask an agent to.

## Setup

1. Put `claude-agents` in `~/.local/bin/`, `config.example.env` in
   `~/.config/claude-agents/config.env` (then edit), and
   `claude-agents.service` in `/etc/systemd/system/` (adjust `User=` and the
   paths).
2. **Trust `AGENTS_ROOT` once**: run `claude` in it and accept the
   workspace-trust prompt. Directories created inside it are trusted from
   then on. A symlinked agent runs in its target, which needs the same (or a
   trusted parent).
3. **Channels must be approved** for unattended use. With
   `--dangerously-load-development-channels`, Claude Code asks for
   confirmation on every start, which nobody is there to give. Install the
   channel as a plugin, and approve it in `/etc/claude-code/managed-settings.json`:

   ```json
   { "channelsEnabled": true,
     "allowedChannelPlugins": [ { "plugin": "xmpp", "marketplace": "xmpp-mcp" } ] }
   ```

   This list replaces Claude Code's built-in list of approved channels, so
   include any official ones you use. Name the channels in `AGENTS_CHANNELS`.
   The supervisor enables those plugins for its agents only, not for every
   Claude session on the machine.
4. `systemctl enable --now claude-agents`.

## Adopting existing sessions

`adopt` takes over a session that runs elsewhere, the Remote Control
server's sessions included, with its conversation:

```
claude-agents adopt --session 3f2a…            # or --dir <its directory>
claude-agents adopt --session 3f2a… --move     # relocate it into AGENTS_ROOT
claude-agents adopt --session 3f2a… --dry-run
claude-agents adopt --session 3f2a… --name Builder --replace
```

With `--replace`, the session takes the place of the agent already called
NAME, typically a copy of that agent's own session (Claude Code's "Copy to
<account> and continue" makes one, under a new ID): it keeps that agent's
`model` and `env`, the old agent is stopped just before and retired just
after, so the name is never without an agent, and if adopting fails the old
agent resumes as it was.

It finds the session's directory, and the process running it, from Claude
Code's session files (`~/.claude/sessions/*.json` lists every running
session's ID, directory and name). Then it:

1. checks everything that could go wrong, before touching anything;
2. stops that process (`SIGTERM`, then `SIGKILL` after 30 s), so the
   conversation never runs in two processes;
3. with `--move`, files a copy of the conversation under the new path;
4. makes the pair: `<session-id>.worktree` as a symlink to the directory, or
   with `--move` the directory itself, moved into `AGENTS_ROOT`; then the
   JSON, named after the session's own name unless `--name` says otherwise. A git worktree is moved by
   git, keeping its branch and any uncommitted work, and is unlocked first:
   the Remote Control server locks its worktrees. The supervisor then resumes
   it within seconds.

**`--move` or not?** For a session of the Remote Control server, move it.
Afterwards, that server's copy of the session has no directory to run in, so
a stray message to the old session in the app cannot quietly start a second
copy of the conversation beside the adopted one. Nothing is left depending on
what the server does with its worktrees. A symlink leaves the directory
where it is. That's right for directories you own, and the only option for a
repository's main checkout, or across filesystems (`git worktree move`
cannot cross them; `adopt` says so before stopping anything).

**An agent can adopt itself** (`claude-agents adopt --dir "$PWD" --move`): `adopt` sees it is running inside the session it stops, detaches,
lets the current reply finish (`--grace`, 10 s), and carries on in the
background, logging to `~/.local/state/claude-agents/adopt-<session-id>.log`.

If the last step fails, `adopt` undoes what it prepared. The session is
left stopped where it was, and resumes there as before.

The adopted agent comes back as a new claude.ai session, with the same
conversation and session ID. Use it from then on.

## Tests

`HOME=$(mktemp -d) python3 -m pytest tests` (standard library only; needs
pytest and git). The empty home matters: tests/conftest.py refuses tests that
touch the machine's real login, but it can't see into a child process.
These cover what the supervisor decides, and `adopt`/`retire` against real
git worktrees. It has also been exercised end to end under systemd (Claude
Code 2.1.281): adding agents, channel delivery, forks, supervisor restart,
`kill -9` of an agent, retiring, adopting a session from outside by symlink,
and a session in a locked worktree adopting itself with `--move`. In each
case the agent came back with the same session ID and remembered what it
had been told.
