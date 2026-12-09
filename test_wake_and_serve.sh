#!/usr/bin/env bash
# Tests for wake-and-serve.sh. Fake `ssh` and `wakeonlan` on PATH: nothing touches a network, no packet is sent.
#   bash test_wake_and_serve.sh [path/to/wake-and-serve.sh]
set -uo pipefail
SCRIPT=$(cd "$(dirname "${1:-$0}")" && pwd)/$(basename "${1:-wake-and-serve.sh}")
[ -n "${1:-}" ] || SCRIPT=$(cd "$(dirname "$0")" && pwd)/wake-and-serve.sh
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir "$T/bin"; LOG=$T/calls.log; : > "$LOG"
# fake wakeonlan: logs its arguments. fake ssh: the "true" probe fails PROBE_FAILS times, then works; any other command
# is logged and exits with SERVE_EXIT.
cat > "$T/bin/wakeonlan" <<'EOF'
#!/usr/bin/env bash
echo "wakeonlan $*" >> "$LOG"; exit "${WOL_EXIT:-0}"
EOF
cat > "$T/bin/ssh" <<'EOF'
#!/usr/bin/env bash
cmd=${*: -1}
if [ "$cmd" = true ]; then
  n=$(cat "$T/probes" 2>/dev/null || echo 0); echo $((n + 1)) > "$T/probes"
  [ "$n" -lt "${PROBE_FAILS:-0}" ] && exit 255
  echo "probe $*" >> "$LOG"; exit 0
fi
echo "ssh $*" >> "$LOG"; exit "${SERVE_EXIT:-0}"
EOF
chmod +x "$T/bin/"*
export LOG T PATH="$T/bin:$PATH" SSH_POLL=0.05

pass=0; fail=0
ok()  { pass=$((pass + 1)); }
bad() { fail=$((fail + 1)); echo "FAIL: $1"; }
check() { if eval "$2"; then ok; else bad "$1  [$2]"; echo "--- log:"; cat "$LOG"; echo "--- out:"; cat "$T/out" 2>/dev/null; fi; }
run() { : > "$LOG"; rm -f "$T/probes"; bash "$SCRIPT" "$@" > "$T/out" 2>&1; rc=$?; }
conf() { printf '%s\n' "$@" > "$T/c.conf"; }

FULL=("# a comment" "" "HOST=pc.example" "MAC=aa:bb:cc:dd:ee:ff" "SSH_USER=me" "SSH_WAIT=5"
      "SERVE_CMD=serve-it now" 'SERVE_ARGS=--port 9999 --bind 0.0.0.0')

# 1. everything from the config: packet to the MAC, ssh probe until it answers, then the serve command with its parameters
conf "${FULL[@]}"; PROBE_FAILS=3 run "$T/c.conf"
check "wakes the configured MAC"        'grep -qx "wakeonlan aa:bb:cc:dd:ee:ff" "$LOG"'
check "waits through failed probes"     '[ "$(cat "$T/probes")" = 4 ]'
check "runs command + params on user@host" 'grep -q "^ssh .* me@pc.example serve-it now --port 9999 --bind 0.0.0.0$" "$LOG"'
check "packet before the serve command" '[ "$(grep -n "^wakeonlan" "$LOG" | cut -d: -f1)" -lt "$(grep -n "^ssh" "$LOG" | cut -d: -f1)" ]'
check "exit 0"                          '[ $rc = 0 ]'

# 1b. {idle_minutes} in SERVE_ARGS: the third argument, 30 when absent, a number only
conf "${FULL[@]:0:6}" 'SERVE_CMD=serve-it' 'SERVE_ARGS=--no-ask --idle-minutes {idle_minutes}'
run "$T/c.conf" pc.example 7
check "idle minutes substituted"        'grep -q "serve-it --no-ask --idle-minutes 7$" "$LOG"'
run "$T/c.conf" pc.example
check "idle minutes default to 30"      'grep -q "serve-it --no-ask --idle-minutes 30$" "$LOG"'
run "$T/c.conf" pc.example soon
check "junk idle minutes refused"       '[ $rc = 2 ] && ! grep -q "^ssh" "$LOG"'

# 2. the serve command's exit status is the script's
SERVE_EXIT=3 run "$T/c.conf"
check "serve exit status passed on"     '[ $rc = 3 ]'

# 3. HOST argument (llmproxy's {host}) overrides the config
run "$T/c.conf" other.example
check "HOST argument overrides config"  'grep -q "me@other.example serve-it" "$LOG" && ! grep -q "pc.example" "$LOG"'

# 4. no MAC: no packet, still serves. BROADCAST: -i. quotes and '#' inside a value survive.
conf "HOST=h" "SERVE_CMD=\"quoted cmd\"" "SERVE_ARGS='--tag a#b'"; run "$T/c.conf"
check "no MAC: no wakeonlan"            '! grep -q "^wakeonlan" "$LOG"'
check "quotes stripped, # kept"         'grep -q "^ssh .* h quoted cmd --tag a#b$" "$LOG"'
check "no SSH_USER: bare host"          'grep -q "^ssh .* h quoted" "$LOG"'
conf "HOST=h" "MAC=aa:bb:cc:dd:ee:ff" "BROADCAST=10.0.0.255" "SERVE_CMD=x"; run "$T/c.conf"
check "BROADCAST passed with -i"        'grep -qx "wakeonlan -i 10.0.0.255 aa:bb:cc:dd:ee:ff" "$LOG"'

# 5. wakeonlan failing is reported but does not stop the serve step (the PC may be up already)
conf "${FULL[@]}"; WOL_EXIT=1 run "$T/c.conf"
check "wakeonlan failure not fatal"     'grep -q "^ssh .* serve-it" "$LOG" && grep -q "wakeonlan exited 1" "$T/out"'

# 6. ssh never answers: exit 1 after SSH_WAIT, the serve command is not run
conf "HOST=h" "SSH_WAIT=1" "SERVE_CMD=x"; PROBE_FAILS=999 run "$T/c.conf"
check "ssh timeout: exit 1, no serve"   '[ $rc = 1 ] && ! grep -q "^ssh " "$LOG"'

# 7. bad configs: exit 2 with a message naming the problem, nothing run
badconf() {   # badconf MESSAGE LINE...
  msg=$1; shift; conf "$@"; run "$T/c.conf"
  check "bad config -> exit 2: $msg"    '[ $rc = 2 ] && grep -q "$msg" "$T/out" && [ ! -s "$LOG" ]'
}
badconf "SERVE_CMD is not set"   "HOST=h"
badconf "HOST is not set"        "SERVE_CMD=x"
badconf "unknown setting BOGUS"  "HOST=h" "SERVE_CMD=x" "BOGUS=1"
badconf "MAC must look like"     "HOST=h" "SERVE_CMD=x" "MAC=nope"
badconf "SSH_WAIT must be"       "HOST=h" "SERVE_CMD=x" "SSH_WAIT=soon"
badconf "expected KEY=VALUE"     "HOST=h" "SERVE_CMD=x" "just words"
run "$T/missing.conf"; check "missing file -> exit 2" '[ $rc = 2 ]'
run;                    check "no args -> usage, exit 2" '[ $rc = 2 ] && grep -q usage "$T/out"'

# 8. --dry-run: says what it would do, does nothing
conf "${FULL[@]}"; run --dry-run "$T/c.conf"
check "dry run touches nothing"         '[ $rc = 0 ] && [ ! -s "$LOG" ]'
check "dry run names MAC, target, command" 'grep -q "aa:bb:cc:dd:ee:ff" "$T/out" && grep -q "me@pc.example" "$T/out" && grep -q "serve-it now --port 9999" "$T/out"'

# 9. nothing about a particular machine is in the script: no address, MAC, port or user name
check "script has no IP address"        '! grep -Eq "[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+" "$SCRIPT"'
check "script has no MAC"               '! grep -Eq "([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}" "$SCRIPT"'
check "script has no port number"       '! grep -Eq ":[0-9]{4,5}\b|--port [0-9]+" "$SCRIPT"'
check "script has no user or host name" '! grep -Eiq "nico|nobara|minipc" "$SCRIPT"'

echo "$pass checks passed, $fail failed"
[ "$fail" = 0 ]
