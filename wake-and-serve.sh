#!/usr/bin/env bash
# wake-and-serve.sh [--dry-run] CONFIG [HOST [IDLE_MINUTES]]
#
# The command for llmproxy's --wake-cmd: wake the PC that serves the model, wait until it accepts ssh, then run the
# "serve the model" command on it. Which PC, how to wake it and what to run there is all in CONFIG (see
# wake.conf.example); nothing about a particular machine is in this script.
#
#   llmproxy.py http://PC:PORT 8181 --wake-host PC --wake-cmd 'bash /path/to/wake-and-serve.sh /path/to/wake.conf {host}'
#
# It is run whenever the model is not answering, so every step must be safe to repeat: a magic packet to a running PC
# does nothing, and the serve command must leave a model that is already running alone (strata-launch run-default does).
# HOST on the command line (llmproxy passes {host}) overrides HOST in the config. IDLE_MINUTES (llmproxy passes
# {idle_minutes}; default 30) replaces {idle_minutes} in SERVE_ARGS, e.g. SERVE_ARGS=--no-ask --idle-minutes {idle_minutes}
# Exit status: that of the serve command; 1 when ssh never answered; 2 for a bad config or usage.
set -uo pipefail

die() { echo "wake-and-serve: $*" >&2; exit 2; }
dry=0
if [ "${1:-}" = "--dry-run" ]; then dry=1; shift; fi
conf=${1:-}
[ -n "$conf" ] || die "usage: wake-and-serve.sh [--dry-run] CONFIG [HOST]"
[ -r "$conf" ] || die "cannot read config $conf"

HOST='' MAC='' BROADCAST='' SSH_USER='' SSH_WAIT=60 SERVE_CMD='' SERVE_ARGS=''
n=0
while IFS= read -r line || [ -n "$line" ]; do
  n=$((n + 1))
  line=${line#"${line%%[![:space:]]*}"}                     # trim leading blanks
  case $line in ''|'#'*) continue ;; esac
  case $line in *=*) ;; *) die "$conf:$n: expected KEY=VALUE, got: $line" ;; esac
  key=${line%%=*}; val=${line#*=}
  key=${key%"${key##*[![:space:]]}"}                        # trim the key's trailing blanks
  val=${val#"${val%%[![:space:]]*}"}; val=${val%"${val##*[![:space:]]}"}
  case $val in \"*\") val=${val#\"}; val=${val%\"} ;; \'*\') val=${val#\'}; val=${val%\'} ;; esac
  case $key in
    HOST|MAC|BROADCAST|SSH_USER|SSH_WAIT|SERVE_CMD|SERVE_ARGS) printf -v "$key" '%s' "$val" ;;
    *) die "$conf:$n: unknown setting $key (known: HOST MAC BROADCAST SSH_USER SSH_WAIT SERVE_CMD SERVE_ARGS)" ;;
  esac
done < "$conf"

[ -n "${2:-}" ] && HOST=$2
IDLE=${3:-30}
case $IDLE in ''|*[!0-9]*) die "IDLE_MINUTES must be a whole number of minutes, got: $IDLE" ;; esac
SERVE_ARGS=${SERVE_ARGS//\{idle_minutes\}/$IDLE}
[ -n "$HOST" ] || die "$conf: HOST is not set"
[ -n "$SERVE_CMD" ] || die "$conf: SERVE_CMD is not set (the command that serves the model on $HOST)"
case $SSH_WAIT in ''|*[!0-9]*) die "$conf: SSH_WAIT must be a number of seconds, got: $SSH_WAIT" ;; esac
if [ -n "$MAC" ]; then
  printf '%s' "$MAC" | grep -Eq '^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$' || die "$conf: MAC must look like xx:xx:xx:xx:xx:xx (hex pairs), got: $MAC"
fi
target=${SSH_USER:+$SSH_USER@}$HOST
remote="$SERVE_CMD${SERVE_ARGS:+ $SERVE_ARGS}"
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=5)

if [ "$dry" = 1 ]; then
  echo "would send a magic packet to: ${MAC:-(MAC not set: no packet)}${BROADCAST:+ via $BROADCAST}"
  echo "would wait up to $SSH_WAIT s for: ssh $target"
  echo "would run there: $remote"
  exit 0
fi

# 1. wake. A failure here is reported, not fatal: the PC may be up already.
if [ -n "$MAC" ]; then
  if command -v wakeonlan >/dev/null 2>&1; then
    wakeonlan ${BROADCAST:+-i "$BROADCAST"} "$MAC" || echo "wake-and-serve: wakeonlan exited $?"
  else
    echo "wake-and-serve: wakeonlan is not installed, no magic packet sent"
  fi
fi

# 2. wait for ssh
deadline=$((SECONDS + SSH_WAIT))
until ssh "${ssh_opts[@]}" "$target" true 2>/dev/null; do
  [ "$SECONDS" -lt "$deadline" ] || { echo "wake-and-serve: ssh to $target did not answer within $SSH_WAIT s"; exit 1; }
  sleep "${SSH_POLL:-5}"
done

# 3. serve
echo "wake-and-serve: $target is up, running: $remote"
exec ssh "${ssh_opts[@]}" "$target" "$remote"
