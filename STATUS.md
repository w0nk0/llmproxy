# Status

_Last updated 2026-12-14 (decode-speed measurement fix + all-in tok/s stat; dev on Nobara, deploy via GitHub)_

## Where things stand (read this first)

**2026-12-14: decode tok/s was inflated on tool-call requests — fixed; all-in tok/s added.** `sse()` ignored
tool-call name/argument deltas, so `usage.completion_tokens` counted tokens the timeline never saw:
`tok_s = tokens / (text-only span)` exploded (logged peaks 722 … 49,138 tok/s on a ~115 tok/s model) and the
decode graph scaled its curve by tokens/seen ≈ 232×. Fix: tool-call deltas count as decode tokens, and when the
engine sends `timings` (Strata/llama.cpp do) the decode rate comes from `predicted_n/predicted_ms` instead of
the arrival span. New per-request `all_in_tok_s` = output tokens / total wall time (prefill included), shown as
a table column and in `/stats`. `selftest_stats` pins both. Workflow: edit on Nobara → push → MiniPC pull + restart.

**2026-12-09 14:01: MiniPC service restarted with `--serve-default`.** `~/.config/llmproxy/llmproxy.conf` created from
the example; unit `llmproxy-relaunch` now runs `llmproxy.py http://192.168.0.175:8080 8181 --serve-default --config
~/.config/llmproxy/llmproxy.conf` (SERVICE.md). Verified live: `/v1/models` lists `default`, a chat request with
model `default` returned 200 (served id `qwen4-ista-iq3-xxs`). Still not done: the full chain with the model stopped.

**2026-12-09 (later): `--serve-default` + model alias built on the MiniPC, committed, not pushed, service NOT restarted.**
`--serve-default [--config FILE]` reads WAKE_HOST/WAKE_CMD/WAKE_TIMEOUT/MODEL_ALIAS from the config file (example:
`llmproxy.conf.example`), turns on wake on demand and rewrites model `default` to the served id (+ lists it in
`/v1/models`). `python3 llmproxy.py --selftest` ok (new `selftest_ensure`; two mutations caught). Not done: live test
against the real model, create the real `~/.config/llmproxy/llmproxy.conf`, switch the service unit from the old flags
(SERVICE.md still shows them), push via the Mac checkout.


**Code, at `911c616` on GitHub `main`, the Mac clone and the MiniPC checkout (`/home/nico/projects/LLMproxy`):**
- Wake on demand is built and tested: `--wake-host`, `--wake-cmd`, `--wake-timeout` (default 60 s). On every request the
  proxy checks the model's `/health`; if the model is not served it starts the wake command in the background and
  answers 503 + `Retry-After: 15` at once, never holding the request. Details: README "Wake on demand", DECISIONS.md.
- `wake-and-serve.sh CONFIG [HOST]` is the wake command: magic packet, wait for ssh, run the serve command on the PC.
  Everything about the PC (HOST, MAC, SSH_USER, SSH_WAIT, SERVE_CMD, SERVE_ARGS) is in a config file, format in
  `wake.conf.example`. The real one is `~/.config/llmproxy/nobara.conf` on the MiniPC (outside the repo; copy in the
  MiniPC's `~/SETUP/llmproxy-wake/nobara.conf`).
- Tests: `python3 llmproxy.py --selftest` (12 consecutive runs ok) and `bash test_wake_and_serve.sh` (27 checks, fake
  ssh/wakeonlan, no network). Mutation checks: 11 on the proxy and 11 on the script, all caught.
- On Nobara, `strata-launch run-default` (the serve command) is idempotent and tested (`~/Strata/launch`, commits
  `80cb5e8`, `b66e11b`, `a4015e8`).

**Running right now:**
- MiniPC: since 2026-12-09 12:33 the user service `llmproxy-relaunch` (current code, `f44a580`), **with the wake
  flags**: `llmproxy.py http://192.168.0.175:8080 8181 --wake-host ... --wake-cmd "bash .../wake-and-serve.sh
  ~/.config/llmproxy/nobara.conf {host}"` (exact command in SERVICE.md). `/v1/models` via :8181 answered 200. It
  replaced the old hand-started proxy (pid 3837261, no wake flags), stopped by the user's request.
- Nobara: its own old proxy on :8181 (pid 724883, started 10:16 by `strata-launch`; the masked
  `llmproxy-relaunch.service` does not stop that path) and the model server on :8080 (pid 737230, 15 GB VRAM).

**Not done / not verified:**
1. No full-chain run: proxy with wake flags, Nobara's model stopped, request, 503, model loaded by `run-default`, retry 200.
   The branch of `run-default` that really starts a model was tested with a fake only.
2. No real power-off and Wake-on-LAN test. Only seen: NIC `enp11s0` reports `Wake-on: g`, MAC in the config matches;
   BIOS/UEFI WoL and the power state are unverified.
3. Clients (Hermes, other agents) need a retry policy that lasts minutes: a cold start is longer than the 60 s attempt
   and longer than two quick retries. An optional `--wake-hold SECONDS` is the alternative, not built.
4. Nobara's `~/SETUP` was not updated for this work (needs the user's go-ahead; an earlier attempt timed out on approval):
   `Strata-Launch.md` (idempotent `run-default`), `LLMproxy.md` (exists, still describes the ping-gate gap and 300 s),
   `Pi-Harness.md` pointer, `reinstall/strata-launch.sh` test line, `./index.sh`, commit. The prepared edit script is
   `~/.hermes/cache/scratch/setup-docs/nobara/apply.py` on the Mac.
5. The MiniPC has no GitHub credentials; pushes go through the Mac checkout (pull from `ssh://nico@minipc/...`, push).
   Editing over the Mac's SMB mount strips the executable bit: check `git diff --summary`.
6. `wake-nobara.sh` (the user's own script) still hard-codes the MAC and exits 127 (`ether-wake` missing); the proxy no
   longer uses it.
7. Clients that poll `/v1/models` will keep starting the model after an idle unload.
8. A future idle unload must stop the server process. A server that stays up with `loaded:false` answers `/health` 200,
   counts as up, and loads inside the next request with no 503.

**To start the proxy with wake on the MiniPC (it is not running that way yet):**
```
cd ~/projects/LLMproxy && python3 -u llmproxy.py http://192.168.0.175:8080 8181 --wake-host 192.168.0.175 \
  --wake-cmd "bash $HOME/projects/LLMproxy/wake-and-serve.sh $HOME/.config/llmproxy/nobara.conf {host}"
```
The upstream port must match `--port` in `SERVE_ARGS`. As a service: SERVICE.md.

**Next, in order:** full-chain test with the model stopped (user's call, it
interrupts Nobara's :8080/:8181 users); set client retry policies; real power-off test; Nobara `~/SETUP` edits.

The rest of this file is the dated log, newest items first within each topic.

- **Sibling dashboard (2026-12-27):** `--sibling URL` (+ optional `--sibling-ca FILE`) merges another proxy's
  `/stats` into this dashboard via a server-side 5 s poller — the browser never sees a second origin, so an
  https sibling works from an http dashboard. Tested locally with a live HTTP+HTTPS pair (unverified and
  CA-verified fetch both ok); selftest + node harness pass. Not cached. On the MiniPC the :8181 service now runs
  `--sibling https://localhost:8443 --sibling-ca .../ssl/cert.pem` (deployed 2026-12-27, owner-approved; both
  services restarted onto current code, verified: sibling ok, pi's :8181 endpoint alive).

- **HTTPS on the proxy (2026-12-27):** `--ssl-cert`/`--ssl-key` (both go together) wrap the listening socket
  in TLS via `ssl.SSLContext`; selftest ok, flags deliberately not cached. On the MiniPC a second **systemd
  user service `llmproxy-tls.service` listens on :8443 (HTTPS), enabled**, next to the untouched HTTP :8181
  `llmproxy.service`; self-signed cert/key (SANs: minipc.local, minipc, localhost, 127.0.0.1, valid to 2036)
  in `~/.config/llmproxy/ssl/`. TLS clients use `https://minipc.local:8443/v1` and trust `cert.pem`.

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
