# LLMproxy — transparent OpenAI proxy + tok/sec dashboard

One file, Python stdlib only: `llmproxy.py`.

It sits in front of any OpenAI-compatible server (LM Studio, llama-server, ollama's
`/v1` endpoint, …) and does two things:

1. **Passes everything through byte-for-byte** — request bodies, headers, SSE streams,
   upstream 4xx/5xx. Clients see the same bytes they would see talking to the upstream
   directly, so any OpenAI-compatible client works unchanged.
2. **Measures generation speed** and shows it on a tiny web page.

## Install

No dependencies. Put it on your PATH once and call it from anywhere:

```bash
git clone https://github.com/w0nk0/llmproxy ~/projects/LLMproxy
ln -s ~/projects/LLMproxy/llmproxy.py ~/.local/bin/llmproxy
llmproxy http://127.0.0.1:8080 8181
```

## Run

```bash
python3 ~/projects/LLMproxy/llmproxy.py                                  # upstream :8080, proxy :8787
python3 ~/projects/LLMproxy/llmproxy.py http://localhost:11434 8790      # ollama, other port
python3 ~/projects/LLMproxy/llmproxy.py http://127.0.0.1:8899 8787 ~/logs
```

| Arg | Default | Meaning |
|-----|---------|---------|
| 1 `upstream` | `http://localhost:8080` | base URL of the LLM server |
| 2 `port` | `8787` | port the proxy listens on |
| 3 `logdir` | `~/.local/state/llmproxy` (or `$XDG_STATE_HOME/llmproxy`) | directory for the request/response log; it holds full prompts |

The proxy listens on all interfaces, IPv4 and IPv6.

Started with **no arguments**, it reuses the parameters of the most recent run (cached in
`~/.cache/llmproxy/last.json`, or under `$XDG_CACHE_HOME`) and says so on startup. Any run with
arguments, even just the first, replaces the cache; omitted trailing arguments fall back to the
defaults, not to the cached values. With no cache yet it uses the defaults. The log directory is
cached as an absolute path.

Then point the client at `http://localhost:<port>` (e.g. `base_url="http://localhost:8787/v1"`).

## HTTPS

`--ssl-cert CERT.pem --ssl-key KEY.pem` (both go together) makes the proxy serve TLS on its port. Make the pair
once, with every host name clients will use:

```bash
mkdir -p ~/.config/llmproxy/ssl
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout ~/.config/llmproxy/ssl/key.pem -out ~/.config/llmproxy/ssl/cert.pem \
  -subj "/CN=minipc" \
  -addext "subjectAltName=DNS:minipc,DNS:minipc.local,DNS:localhost,IP:127.0.0.1"
chmod 600 ~/.config/llmproxy/ssl/key.pem
```

Point clients at `https://host:<port>/v1` and make them trust `cert.pem` (curl: `--cacert cert.pem`, Node:
`NODE_EXTRA_CA_CERTS=cert.pem`, Python `ssl`/`httpx`: `cafile=cert.pem`). The flags are **not cached**: a
parameterless restart comes back up as plain HTTP, so repeat them. A second instance on another port can run
TLS next to an existing HTTP one; both forward to the same upstream independently.

## Sibling dashboard

`--sibling URL` merges another proxy's `/stats` into this dashboard: a background thread pulls `URL/stats`
every 5 s (server-side Python, so the browser never sees a second origin — an https sibling works from an
http dashboard, no mixed content) and the page shows both instances: uptime, requests, tokens, avg tok/s,
what it serves. Add `--sibling-ca FILE` to verify an https sibling's certificate; without it the fetch is
unverified (fine for read-only stats on loopback/LAN). Like the SSL flags, **not cached**. Example: the HTTP
instance on :8181 with `--sibling https://localhost:8443` shows the TLS instance in its dashboard.

## Ensure the model is served (`--serve-default`)

One flag; everything about the model's PC is in a config file (`llmproxy.conf.example`, default
`~/.config/llmproxy/llmproxy.conf`, or `--config FILE`): `WAKE_HOST`, `WAKE_CMD` (e.g. `wake-and-serve.sh`),
optional `WAKE_TIMEOUT`, optional `MODEL_ALIAS` (default `default`), optional `IDLE_MINUTES` (default 30; `{idle_minutes}` in `WAKE_CMD` becomes it and `wake-and-serve.sh` hands it to `strata-launch run-default --idle-minutes`, so a model the proxy started is unloaded from the GPU after that many idle minutes). With the flag the proxy

- starts the model on demand (see Wake on demand below: 503 + Retry-After while it starts), and
- rewrites `"model": "default"` in request bodies to the id the upstream really serves, and lists `default` first in
  `GET /v1/models`. A harness needs only: base URL = the proxy, model = `default`.

Other model names pass through untouched. The config path is remembered for a start without arguments.
The old `--wake-host/--wake-cmd/--wake-timeout` flags still work (no alias); prefer the config file.

## Wake on demand

For a model that lives on a PC that is switched off most of the time, or whose model server is not always running.
Give the proxy the PC's address and a command that gets the model served (wake the PC, start the server). On
**every request** the proxy checks the model's `/health`; when the model is not there it starts that command in
the background and answers **503** at once, until the model is up. Clients retry (see below).

```bash
python3 llmproxy.py http://192.168.0.175:8080 8181 \
  --wake-host 192.168.0.175 --wake-cmd 'bash /path/to/wake-and-serve.sh /path/to/wake.conf {host}' --wake-timeout 60
```

| Flag | Meaning |
|------|---------|
| `--wake-host HOST` | the PC the model runs on (IP or name); what `{host}` stands for. Required with `--wake-cmd`. |
| `--wake-cmd COMMAND` | a shell command that gets the model served; `{host}` in it becomes `HOST` (shell-quoted). Required with `--wake-host`. **It must be safe to run when the PC is already on and when the model is already starting**: it runs whenever the model is not answering, not only when the PC is off. |
| `--wake-timeout SECONDS` | how long one start attempt may last (default 60), counted from the first request that found the model down. Then the command is killed and the next request may start a new attempt (which runs the command again: it must be repeatable). A cold boot plus ssh plus a model load can take longer than 60 s; it then takes two or more attempts, and the 503 continues until `/health` answers. Optional. |

Before it forwards a request, the proxy asks the upstream's `/health` route:

- **Answers** (any HTTP status below 500, so also a 404 from a server without a health route): the request goes
  through as usual, with no delay.
- **503** (llama.cpp's "loading model"): the model is loading. Nothing is started; the client gets 503.
- **No answer, or another 5xx** (PC off, PC on but no server, server stopped or crashed): `COMMAND` is started in the
  background, once, and the client gets `503` with `Retry-After: 15` and an OpenAI-style error body
  (`error.type: model_unavailable`). `/health` is polled every 3 s until it answers or the timeout passes.

A request is **never held** while the model starts. Every request during the attempt gets the same 503 straight away
and does not start another command: one outage, one command. When the model answers, the next request is forwarded.
If it is stopped again later (by hand, or by an idle timeout in the future), the next request starts it again.
Progress is printed on stdout (`proxy: wake: ...`), including the command's exit code and output.

**Clients must retry a 503.** A cold start (boot, ssh, loading the weights) takes minutes, so a client that retries
twice and gives up will fail the first request after an idle period. Set the retry count/backoff of the agent (for
example `max_retries` and a long enough total timeout), or send a throwaway request to warm the model up first.

- Only the wake command's own exit code is ignored: a script that sends the packet and then fails on a later
  line still counts, because `/health` is what decides whether the model came up.
- Never wakes the PC: `GET /health` through the proxy (a monitor sees the real state), `OPTIONS`, `HEAD`, and the
  `%tps` chat commands. Any other request does, including a client that polls `/v1/models`.
- The start is not counted in time-to-first-token or the prefill and decode stats (a 503 is not a forwarded request).
- **The wake command must start the model server, not only the PC.** The proxy does not start the server itself. A
  wake command can do both, e.g. send the packet, wait for ssh, then run an idempotent "serve the default model"
  command on the PC (see SERVICE.md). The command is killed at the attempt timeout; a server it already launched
  detached (its own session) keeps running.
- A server that stays up but unloads its weights and answers `/health` 200 (Strata's `loaded:false`) counts as up:
  it loads on the next request, and that request waits inside the server, not behind a 503. For an idle unload that
  should end in a 503 and a restart, the unload has to stop the server process.
- `--wake-cmd` is run by a shell, as written on your own command line. Nothing from a request ever reaches it.
- Like the other parameters, the wake settings are cached for a start without arguments. A start *with* arguments
  replaces the cache: repeat the wake flags, or the wake is off (the startup line says which). Wake flags alone
  keep the cached upstream, port and log directory.

## Dashboard

- `http://localhost:8787/` — a live page (polls once a second, light or dark to match the system):
  - the big number is the **current decode speed** (while generating, averaged over the last 10+ tokens),
    or the average of the last requests when idle; a status chip shows **idle**, **prefill** (with the
    running time and the prompt size) or **generating**;
  - **Inference (decode) speed** graph: tok/s over a sliding window of **at least 10 tokens** (buttons for
    25 and 50), against the output token position. One band per recent request (the last 8, oldest left),
    the live one in amber, with that request's prefill tok/s as a blue bar on its own right-hand scale.
    The window is what keeps speculative-decoding bursts from spiking the line. A bright
    **20-sample moving average** is drawn over the dim raw rate, so the trend stays readable (`/stats` has
    both: each point is `[token, rate, moving average]`). The left scale follows the moving average and
    turns **logarithmic** (1, 10, 100, 1000, ...) once it goes above 1000 tok/s, so one spike can't
    flatten everything else;
  - **Prefill speed** graph: one bar per request, *new* prompt tokens (cache hits left out) ÷ time to first
    token. The prompt size is the server's own `usage.prompt_tokens` when it sends one; otherwise a
    chars/4 estimate, drawn fainter and marked with `~` in the table;
  - a table of the recent requests: prompt, cached, prefill tok/s, time to first token, output tokens,
    decode tok/s. Hover a graph for the exact numbers.
- `http://localhost:8787/stats` — the same numbers as JSON, for scripts. `?window=N` sets the decode
  window (default and minimum 10). Besides the earlier fields it has `pending` (requests still in prefill),
  `decode` (the curves), `prefill` (one entry per request) and totals since start.

Prefill and decode are only separable for **streaming** requests; a non-streaming request is one
number. Very small prompts show a low prefill rate because the fixed time to first token dominates.

These two paths (and the `%tps` chat command) are the only things **not** proxied. Everything else, including `/v1/models`,
goes to the upstream.

## Speed command: `%tps`

For harnesses that show no speed numbers. Type `%tps` (or `;tps`, `::tps`, `/tps`, `/tokens`) as an ordinary chat
message. Harnesses usually eat a leading `/` or `!`, so the default is a prefix none of them
use. The proxy matches the trigger as a whole word anywhere in the final user message of a
`chat/completions` request (so wrapped or prefixed messages still work),
answers it itself (streaming or not, matching the request) and does **not** forward it to the
LLM or log it. The reply lists the live request, the last five (tok/s, tokens, ttft, model)
and the running average. No harness changes needed, it only has to let you send the text.

`%tps_all` (also `;tps_all`, `::tps_all`) reports totals since the proxy started instead:
average generation speed, peak request, request and token counts, generation time, and
wall-clock throughput over the whole uptime (idle time included). The `%tps` reply hints at it.
The totals are kept in memory and reset on restart; `%tps` itself averages only the last 50 requests.

Caveats: the harness keeps the `%tps` exchange in its conversation history, so later requests
carry it; and a harness that intercepts your trigger will never
send it, in which case try another prefix, or use the dashboard or `/stats`.

## Log

One JSON line per successful completion (`200` on a path containing `completion`), appended
to `<logdir>/llmproxy-<start time>-<upstream port>.jsonl`. The filename is fixed when the proxy
starts, so separate runs never share a file:

```bash
tail -f ~/logs/llmproxy-20261112-031135-8080.jsonl
```

```json
{"t": "2026-11-12 03:11:35",
 "prompt": {"model": "...", "stream": true, "messages": [{"role": "user", "content": "ping"}]},
 "out": "full response text, streaming deltas reassembled",
 "model": "qwen3.8-flash-next-coder-iq1_m", "tokens": 40, "tok_s": 28.5, "ttft_ms": 1314,
 "prompt_tokens": 1200, "cached_tokens": 0, "prefill_tok_s": 913}
```

`prompt` is the parsed request body, so it contains the full incoming conversation.

## Notes / limits

- Token count is `usage.completion_tokens` when the server sends it; otherwise it falls back
  to counting SSE delta events (or chars/4, whichever is larger). Servers that batch deltas
  or use non-Latin scripts will be off.
- tok/s is measured **at the proxy**: first delta byte to last delta byte. Any buffering
  between the upstream and the proxy is folded into the number. Non-streaming tok/s includes
  prefill (the page says so).
- HTTP/1.1 only (no HTTP/2), no retry if the client hangs up mid-stream.
- Log writes are append-only, no rotation, and prompts/responses are stored in the clear.

## Selftest

```bash
python3 ~/projects/LLMproxy/llmproxy.py --selftest   # -> selftest ok
```

## Harness switch helpers

Point a harness at the proxy without changing which model it uses — same provider, same
model id, only the `baseUrl` moves.

| Script | What it does |
|--------|--------------|
| `pi-proxy.py [on\|off] [port]` | reads pi's `defaultProvider` from `~/.pi/agent/models.json`, starts the proxy in front of that upstream if nothing is listening, rewrites the provider's `baseUrl` to `http://localhost:<port>/v1`, and saves the original file as `models.json.orig`. `off` restores it. |

```bash
~/projects/LLMproxy/pi-proxy.py on      # pi now talks to the proxy; restart pi to pick it up
~/projects/LLMproxy/pi-proxy.py off     # pi back on its real upstream
```

Not covered: opencode (its `~/.config/opencode/opencode.jsonc` has no provider to rewrite —
adding one is a different edit), and claude / codex, whose clients speak the Anthropic or
Codex wire APIs that a byte-for-byte OpenAI proxy cannot serve. Ask if you want those wired
up; they need a translating proxy, not this one.

The upstream may be given with or without a trailing `/v1`: `http://host:8080/v1` and `http://host:8080` both work for clients that call `/v1/chat/completions`.
