# Status

_Last updated 2026-12-08_

- `llmproxy.py`: a single-file logging proxy for an OpenAI-compatible LLM server, with token-speed
  stats (`/stats`), a live dashboard (`/`) and chat commands (`/tps`, `%tps_all`, ...).
- Dashboard (page v6 in the reviewed renders): one band per request on the decode graph, the decode curve on the left scale
  and prefill as a bar on the right scale. The left scale turns logarithmic above 1000 tok/s.
  There is also a separate prefill chart, a live status chip and a per-request table.
- Started with no arguments, it reuses the last start parameters (`~/.cache/llmproxy/last.json`).
- Tests: `python3 llmproxy.py --selftest` (it also runs the dashboard script under node when node is installed).

- Prefill: cache hits (< 128 uncached tokens) are left out of the prefill charts and labelled in the table; the effective rate over all prompt tokens is shown next to it (2026-11-24). The running proxy picks this up at its next restart.

## Dashboard follow-up (2026-12-02)

- Added explicit scale labels, rounded linear ticks, request-backed time labels, and high/low
  annotations. Kept effective prefill on one line in the request table and simplified recent-output
  ticker transitions.
- Verification on 2026-12-08 passed: `python3 llmproxy.py --selftest`; `python3 -m py_compile llmproxy.py pi-proxy.py`; `git diff --check`.

## Wake on demand (2026-12-08, built on the MiniPC)

- New flags `--wake-host`, `--wake-cmd`, `--wake-timeout`; see README "Wake on demand" and DECISIONS. Off unless
  host and command are both given.
- Tested: selftest (flags, cache, health states, one shared attempt for 4 concurrent requests, timeout path,
  `/health`/OPTIONS/`%tps` never wake, wake wait not counted as TTFT; 7 mutations of the code were all caught), and a
  dress rehearsal of the real CLI on the MiniPC with the real `~/wake-nobara.sh` (magic packet to an awake Nobara) and
  a fake model that came up 8 s after the command: first request held 14 s then answered, second 3.6 ms.
- **Not tested: a real power-off and Wake-on-LAN of Nobara.** Verified only that the wired NIC `enp11s0` has
  `Wake-on: g` and that its MAC matches the script. BIOS/UEFI WoL and the sleep state used are unverified.
- **Starting the model after the wake (2026-12-09):** Nobara does not start a model server at boot, and a bare wake
  would end every request in the 503. Nobara's `strata-launch run-default` serves the profile whose `model_id` is
  `default` (now on PATH there; `~/Strata/launch/strata-launch`). It was changed to be safe to repeat: a server of that
  model on any port is left alone (the profile said :8086 on loopback, the running one was on 0.0.0.0:8080, so it would
  have started a second copy), one that is still loading is waited for, concurrent calls start one.
  `wake-and-serve.sh CONFIG [HOST]` (this repo, config-driven since 2026-12-09, no machine-specific value in the
  script; `test_wake_and_serve.sh`: 27 checks with fake ssh/wakeonlan, 11 mutations caught) does wake packet, wait for
  ssh, then `ssh HOST <SERVE_CMD> <SERVE_ARGS>`, all from the config file (`wake.conf.example`; the real one is
  `~/.config/llmproxy/nobara.conf` on the MiniPC, outside the repo). It replaces the hard-coded
  `~/wake-nobara-and-serve.sh`. The first version of that script, run for real against the live server: 0.8 s,
  "already running", same pid and GPU memory before and after. The branch that really starts a model is covered by
  tests with a fake only, not by a live start: Nobara's model was not stopped for it.
- **2026-12-09:** `--wake-timeout` default is now 60 s (was 300), by the user. Fixed a real race found by a flaky selftest
  (1 in 4 runs): an attempt whose poll had not yet noticed the model coming up stayed open and blocked a restart when
  the model went away again; a request that finds the model up now closes the attempt. 12 consecutive selftest runs ok.
- **Changed 2026-12-09 (user spec): start on every outage, 503 while it loads.** The ping gate is removed (the
  command runs whenever `/health` does not answer, also with the PC on), and a request is never held: it gets a 503
  with `Retry-After: 15` at once while the command runs in the background. Selftest rewritten for it (3 consecutive
  runs ok; 9 code mutations caught after adding a long-running-command test: hold, no command when down, command
  while loading, no one-attempt guard, no restart after a finished attempt, /health or OPTIONS starting the model,
  no Retry-After, command blocking the poller). The older "held request" rehearsal above no longer describes the
  behaviour. Not run against the real chain yet: proxy started, Nobara's model stopped, request, 503, model loaded,
  retry 200 (needs the model stopped on Nobara: the user's call).
- **Client risk:** a cold start takes minutes; a client with two quick retries gives up. Hermes/OpenAI-SDK retry
  settings must be raised, or an optional `--wake-hold` built.
- Not running on Nobara: `llmproxy-relaunch.service` is masked, but `strata-launch` started its own proxy on
  Nobara :8181 at 2026-12-09 10:16 (`~/projects/LLMproxy`, the old checkout). Left running.
- `~/wake-nobara.sh` (and its copy in `~/.local/bin`) exits 127: `ether-wake` is not installed on the MiniPC. The
  packet is sent first, so it works, and the proxy ignores the exit code; the script should still be cleaned up.

## Host handoff (2026-12-08)

- GitHub `main` is updated; the MiniPC clone is `/home/nico/projects/LLMproxy`. It was cloned at
  the published commit, is clean, and passed `python3 llmproxy.py --selftest` plus bytecode compile.
  The proxy was not started there.
- Nobara's `llmproxy-relaunch.service` is masked and inactive (`~/.config/systemd/user/llmproxy-relaunch.service`
  points to `/dev/null`); no proxy process or listener on port 8181 remained at verification.
  The model server on port 8080 was left running. Nobara source and request logs were retained;
  runtime logs were not copied to the MiniPC.
- Before running on the MiniPC, review exposure and log handling: the proxy binds all interfaces
  and stores full prompts/responses in clear text.

## Open
- `pi-proxy.py` points the pi agent through the proxy; `tsp.js` (unrelated leftover) was removed.
- Public at https://github.com/w0nk0/llmproxy; on the PATH as `llmproxy` (symlink in `~/.local/bin`). Default log dir `~/.local/state/llmproxy`; an upstream ending in `/v1` no longer doubles the path (2026-11-25).
