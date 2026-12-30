#!/bin/sh
# Does `claude-agents auth` switch back to an account used before, after
# hours away, with no new login? (issue #16, point 2)
#
# Runs in a scratch HOME, so it touches no running agent and no saved login
# of the host's own: the two logins in it are fresh ones, made once by hand.
# Run it only where /home is on encrypted storage: the logins sit
# on disk until it ends. `run` deletes the scratch HOME, both logins with it,
# when it ends, whatever the outcome; `clean` does that by hand.
#
#   export HOME=$HOME/switch-back-trial
#   sh trials/switch-back.sh setup        # two logins; prints the token life
#
# Then, unattended (about 2 x HOURS hours; HOURS must exceed the token life):
#
#   nohup sh trials/switch-back.sh run HOURS > trial.log 2>&1 &
#
# It prints one line per step and ends PASS, INCONCLUSIVE or FAIL. No token
# or account detail is printed: only the saved names trial-a and trial-b.
set -u
# Anything that would point claude or claude-agents past the scratch HOME,
# or let `claude -p` answer without the saved login (a false PASS).
unset CLAUDE_CONFIG_DIR CLAUDE_AGENTS_STATE CLAUDE_AGENTS_CONFIG \
    CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
real_home=$(getent passwd "$(id -un)" | cut -d: -f6)
case "$HOME" in
"$real_home" | "$real_home/") echo "FAIL: HOME is your real home; export HOME=\$HOME/switch-back-trial"
    exit 2 ;;
*/switch-back-trial) ;;
*) echo "FAIL: HOME must be the scratch .../switch-back-trial (it is deleted at the end)"
   exit 2 ;;
esac
here=$(cd "$(dirname "$0")/.." && pwd)
agents="$here/claude-agents"
real=$(PATH=$(printf %s "$PATH" | sed "s|$HOME/bin:||") command -v claude) || {
    echo "FAIL: no claude on PATH"; exit 1; }
mkdir -p "$HOME/bin" "$HOME/.config/claude-agents" "$HOME/agents"
# Its own name, so `auth` doesn't count the host's running agents as busy.
ln -sf "$real" "$HOME/bin/trial-claude"
printf 'AGENTS_ROOT=%s\nAGENTS_CLAUDE=%s\n' "$HOME/agents" "$HOME/bin/trial-claude" \
    > "$HOME/.config/claude-agents/config.env"

step() { echo "$(date -u +%Y-%m-%dT%H:%MZ) $*"; }

# Hours until NAME's saved access token expires (negative: expired), or "?".
token_hours() {
    python3 - "$HOME/.claude/claude-agents-account-$1.json" <<'EOF'
import json, sys, time
try:
    at = json.load(open(sys.argv[1]))["claudeAiOauth"]["expiresAt"]
    at = at / 1000 if at > 1e11 else at  # milliseconds or seconds
    print("%.1f" % ((at - time.time()) / 3600))
except Exception:
    print("?")
EOF
}

# One short prompt on the live account; no login allowed. Returns 0 ok,
# 1 any other reply, 124 no reply within two minutes.
works() {
    out=$(cd "$HOME" && timeout 120 "$HOME/bin/trial-claude" -p "Reply with the word ok." 2>&1)
    code=$?
    [ "$code" -eq 124 ] && return 124
    # The whole reply must be "ok": an error ("token expired") must not pass.
    printf %s "$out" | tr -d '[:space:].!' | grep -qix ok
}

check() {  # check NAME WHAT: `works`, as a step that ends the trial if not
    works
    case $? in
    0) return 0 ;;
    124) step "FAIL: $1 $2: no reply in 120 s"; exit 1 ;;
    *) step "FAIL: $1 $2"; exit 1 ;;
    esac
}

case "${1:-}" in
setup)
    echo "Log in to the first account (it is saved as trial-a):"
    python3 "$agents" auth trial-a || exit 1
    echo "Now the second account, a different one (saved as trial-b):"
    python3 "$agents" auth trial-b || exit 1
    python3 "$agents" auth
    "$HOME/bin/trial-claude" --version || { echo "FAIL: trial-claude doesn't run"; exit 1; }
    echo "access token life: trial-a $(token_hours trial-a) h, trial-b $(token_hours trial-b) h;"
    echo "give run more HOURS than that."
    ;;
clean)
    rm -rf -- "$HOME" && echo "deleted $HOME and both logins"
    ;;
run)
    hours=${2:-12}
    # Both logins go with the scratch HOME however this ends.
    trap 'rm -rf -- "$HOME"; echo "deleted the scratch HOME and both logins"' EXIT
    trap 'exit 1' HUP INT TERM
    for pair in "trial-a trial-b" "trial-b trial-a"; do
        set -- $pair
        python3 "$agents" auth "$1" </dev/null >/dev/null || { step "FAIL: auth $1"; exit 1; }
        check "$1" "before the gap"
        step "$1 works; moving to $2 for $hours h"
        python3 "$agents" auth "$2" </dev/null >/dev/null || { step "FAIL: auth $2"; exit 1; }
        h=0
        while [ "$h" -lt "$hours" ]; do
            check "$2" "during the gap"
            sleep 3600; h=$((h + 1))
        done
        # The point is the refresh token: with the access token still valid,
        # a working switch back proves nothing.
        left=$(token_hours "$1")
        case "$left" in
        -*) ;;
        *) step "INCONCLUSIVE: $1's access token isn't expired yet ($left h left); use more HOURS"
           exit 3 ;;
        esac
        python3 "$agents" auth "$1" </dev/null >/dev/null || { step "FAIL: auth back to $1"; exit 1; }
        check "$1" "after $hours h away (its access token expired)"
        step "$1 works again after $hours h away, by its refresh token"
    done
    step PASS
    ;;
*)
    echo "usage: sh trials/switch-back.sh setup | run [HOURS] | clean"; exit 2 ;;
esac
