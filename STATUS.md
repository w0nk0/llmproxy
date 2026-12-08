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
