#!/usr/bin/env bash
# Stop llmproxy, however it was started:
#  - as the transient user service llmproxy-relaunch (see SERVICE.md), and/or
#  - by hand (./llmproxy.py ..., nohup python3 llmproxy.py ...).
# Exits 0 if something was stopped or nothing was running.
set -u

stopped=0

if systemctl --user is-active --quiet llmproxy-relaunch.service 2>/dev/null; then
  systemctl --user stop llmproxy-relaunch.service && stopped=1 && echo "stopped llmproxy-relaunch.service"
fi

# Proxies started outside systemd, owned by this user: a python interpreter whose script
# argument is llmproxy.py. Checked per argv entry so shells or editors that only mention
# the file name in their command line are left alone.
is_proxy() {
  local -a argv
  mapfile -d '' argv < "/proc/$1/cmdline" 2>/dev/null || return 1
  [ "${#argv[@]}" -ge 2 ] || return 1
  case "${argv[0]##*/}" in python|python3|python3.*) ;; *) return 1 ;; esac
  local a
  for a in "${argv[@]:1}"; do
    case "$a" in
      -*) continue ;;                       # interpreter options like -u
      *) [ "${a##*/}" = llmproxy.py ]; return ;;  # first non-option = the script
    esac
  done
  return 1
}
pids=""
for pid in $(pgrep -u "$(id -u)" -f 'llmproxy\.py'); do
  [ "$pid" != "$$" ] && is_proxy "$pid" && pids="$pids $pid"
done
pids=${pids# }
if [ -n "$pids" ]; then
  for pid in $pids; do
    echo "stopping pid $pid: $(tr '\0' ' ' < /proc/"$pid"/cmdline 2>/dev/null)"
  done
  kill $pids 2>/dev/null
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    alive=""
    for pid in $pids; do kill -0 "$pid" 2>/dev/null && alive="$alive $pid"; done
    [ -z "$alive" ] && break
    sleep 0.5
  done
  if [ -n "$alive" ]; then
    echo "still running after 5 s, sending SIGKILL:$alive"
    kill -9 $alive 2>/dev/null
  fi
  stopped=1
fi

[ "$stopped" = 1 ] || echo "no llmproxy running"
exit 0
