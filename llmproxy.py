#!/usr/bin/env python3
"""llmproxy: transparent OpenAI-compatible LLM proxy + tok/sec dashboard.

    python3 llmproxy.py [upstream] [port] [logdir]  # default http://localhost:8080 8787 .
    python3 llmproxy.py                             # no arguments: reuse the last run's parameters

Point any OpenAI-compatible client at http://localhost:PORT. Every request is
forwarded byte-for-byte (streaming included); the only path not proxied is /
(the dashboard) and /stats (the same numbers as JSON).

Ensure the model is served: --serve-default [--config FILE]
    Everything about the model's PC is in a config file (default ~/.config/llmproxy/llmproxy.conf), KEY=VALUE lines:
        WAKE_HOST=192.168.0.175      the PC that serves the model (required)
        WAKE_CMD=bash /path/wake-and-serve.sh /path/nobara.conf {host}     (required; {host} becomes WAKE_HOST, {idle_minutes} IDLE_MINUTES)
        WAKE_TIMEOUT=60              seconds one start attempt lasts (optional)
        IDLE_MINUTES=30              minutes without a request before the model is unloaded from the GPU (default 30,
                                     0 = never); {idle_minutes} in WAKE_CMD becomes this, so the model the proxy
                                     starts does not hold the GPU memory for good
        MODEL_ALIAS=default          the model id clients may use whatever the server calls its model (optional;
                                     "default" when absent, empty switches the alias off)
    With the flag, the proxy (1) starts the model on demand (below) and (2) rewrites "model": "<alias>" in every
    request body to the id the upstream really serves, and lists the alias in GET /v1/models. A client is
    configured once: base URL = this proxy, model = default.
    (--wake-host/--wake-cmd/--wake-timeout still work as before, without the alias; prefer the config file.)

Wake on demand (what --serve-default does with WAKE_HOST/WAKE_CMD/WAKE_TIMEOUT):
    Before EVERY request is forwarded, the proxy asks the upstream's /health route. If the model server does not
    answer (PC off, or PC on and no server), it starts COMMAND in the background (a shell command; {host} in it
    becomes HOST) and answers 503 + Retry-After at once; it never holds a request while the model starts. Requests
    that arrive meanwhile get the 503 too and share the one attempt (one command per outage, for up to SECONDS,
    default 60; then the next request tries again). When /health answers again requests are forwarded as usual,
    so a model that is stopped later (by hand, by an idle timeout) is started again by the next request.
    GET /health itself and OPTIONS never start anything.

HTTPS: --ssl-cert CERT.pem --ssl-key KEY.pem   (both go together; the proxy then speaks TLS on its port)
    Make your own pair once, with the host names clients will use in the certificate:
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -keyout key.pem -out cert.pem -subj "/CN=minipc" \
      -addext "subjectAltName=DNS:minipc,DNS:minipc.local,DNS:localhost,IP:127.0.0.1"
    Then point clients at https://host:PORT and make them trust cert.pem (or skip verification). The flags are
    not cached: every start that should speak TLS must repeat them.

Sibling dashboard: --sibling URL   (plus --sibling-ca FILE to verify an https sibling's certificate)
    Merge another proxy's /stats into this dashboard: a background thread pulls URL/stats every 5 s and the page
    shows both instances (uptime, requests, tokens, tok/s, what it serves). The pull is server-side Python, so
    the browser never sees a second origin — an https sibling works from an http dashboard, no mixed content.
    Not cached, like the SSL flags.

Speed command: send `%tps` (also `;tps`, `::tps`, `/tps`) as a chat message from any client. The proxy
answers it itself with the current tok/s stats as an assistant reply; nothing reaches the LLM.

Each completion is appended to logdir/llmproxy-<start time>-<llm port>.jsonl (default: current dir) as
one JSON line: prompt in, response out, token stats.
"""
import os, sys, json, re, html, time, socket, ssl, urllib.request, urllib.error, urllib.parse, itertools, collections
import threading, subprocess, shlex, signal, tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# logs hold full prompts: keep them in one private place, not in whatever directory the proxy was started from
STATE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "llmproxy")
DEFAULTS = ["http://localhost:8080", "8787", STATE]
CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                     "llmproxy", "last.json")


def load_cached():
    """Start parameters of the most recent run, or None."""
    try:
        with open(CACHE) as f:
            c = json.load(f)
        return [str(c["upstream"]), str(c["port"]), str(c["logdir"])]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_cached_wake():
    """Wake settings of the most recent run ({} when it had none, or the cache predates them)."""
    try:
        with open(CACHE) as f:
            w = json.load(f).get("wake")
        return {str(k): str(v) for k, v in w.items()} if isinstance(w, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def load_cached_ensure():
    """The config file of the most recent --serve-default run ('' when it had none)."""
    try:
        with open(CACHE) as f:
            return str(json.load(f).get("ensure") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def save_cached(upstream, port, logdir, wake=None, ensure=""):
    try:
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        with open(CACHE, "w") as f:
            json.dump({"upstream": upstream, "port": port, "logdir": os.path.abspath(logdir), "wake": wake or {}, "ensure": ensure}, f)
    except OSError as e:
        print(f"proxy: cannot cache start parameters in {CACHE}: {e}")


def take_opt(args, *names):
    """--name VALUE or --name=VALUE (any of the names): returns (value or None, the rest)."""
    for i, a in enumerate(args):
        if a in names and i + 1 < len(args):
            return args[i + 1], args[:i] + args[i + 2:]
        for n in names:
            if a.startswith(n + "="):
                return a.split("=", 1)[1], args[:i] + args[i + 1:]
    return None, args


def take_css(args):
    """--css NAME (a file in the proxy directory or its themes dir): returns (theme, the rest)."""
    css, rest = take_opt(args, "--css", "--theme")
    return (css.removesuffix(".css") if css is not None else None), rest


def take_flag(args, name):
    """A bare --name flag: returns (given, the rest)."""
    return name in args, [a for a in args if a != name]


CONF_KEYS = ("WAKE_HOST", "WAKE_CMD", "WAKE_TIMEOUT", "MODEL_ALIAS", "IDLE_MINUTES")
CONF_DEFAULT = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                            "llmproxy", "llmproxy.conf")


def read_conf(path):
    """The KEY=VALUE lines of the proxy's config file (blank lines and #comments ignored, quotes stripped)."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError as e:
        raise SystemExit(f"proxy: --serve-default: cannot read the config file {path}: {e.strerror}") from None
    conf = {}
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, eq, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if not eq or key not in CONF_KEYS:
            raise SystemExit(f"proxy: {path}:{n}: expected KEY=VALUE with KEY one of {', '.join(CONF_KEYS)}: {line}")
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        conf[key] = val
    return conf


def ensure_settings(path):
    """(wake settings, model alias or None) from the config file; the host and the command are required."""
    c = read_conf(path)
    if not (c.get("WAKE_HOST") and c.get("WAKE_CMD")):
        raise SystemExit(f"proxy: {path}: WAKE_HOST and WAKE_CMD must both be set")
    idle = c.get("IDLE_MINUTES") or "30"
    if not idle.isdigit():
        raise SystemExit(f"proxy: {path}: IDLE_MINUTES must be whole minutes (0 = never unload), not {idle!r}")
    wake = {"host": c["WAKE_HOST"], "cmd": c["WAKE_CMD"].replace("{idle_minutes}", idle)}
    if c.get("WAKE_TIMEOUT"):
        wake["timeout"] = c["WAKE_TIMEOUT"]
    return wake_settings(wake, {}), (c.get("MODEL_ALIAS", "default") or None)


def take_wake(args):
    """--wake-host, --wake-cmd, --wake-timeout: returns ({the ones given}, the rest)."""
    found = {}
    for key in ("host", "cmd", "timeout"):
        value, args = take_opt(args, "--wake-" + key)
        if value is not None:
            found[key] = value
    return found, args


def take_ssl(args):
    """--ssl-cert, --ssl-key: returns ({the ones given}, the rest)."""
    found = {}
    for key in ("cert", "key"):
        value, args = take_opt(args, "--ssl-" + key)
        if value is not None:
            found[key] = value
    return found, args


def wake_settings(flags, cached):
    """The wake settings of this run: the cached ones with the flags on top. Host and command go together."""
    w = {**cached, **flags}
    if not w:
        return {}
    if not (w.get("host") and w.get("cmd")):
        raise SystemExit("proxy: --wake-host and --wake-cmd must be given together (and --wake-timeout needs both)")
    try:
        if "timeout" in w and not float(w["timeout"]) > 0:
            raise ValueError
    except ValueError:
        raise SystemExit(f"proxy: --wake-timeout must be a number of seconds above 0, not {w['timeout']!r}") from None
    return w


ARGS = sys.argv[1:]
SELFTEST = ARGS[:1] == ["--selftest"]
CSS, ARGS = take_css(ARGS)                   # --css dashboard-dark: a css file the dashboard also loads
WAKE_FLAGS, ARGS = take_wake(ARGS)           # --wake-host/--wake-cmd/--wake-timeout: wake the model's PC on demand
SSL_FLAGS, ARGS = take_ssl(ARGS)             # --ssl-cert/--ssl-key: serve HTTPS on the proxy's port
if len(SSL_FLAGS) == 1:
    raise SystemExit("proxy: --ssl-cert and --ssl-key must be given together")
for p in SSL_FLAGS.values():
    if not os.path.isfile(p):
        raise SystemExit(f"proxy: --ssl file not found: {p}")
SIB_URL, ARGS = take_opt(ARGS, "--sibling")      # --sibling URL: merge that proxy's /stats into this dashboard
SIB_CA, ARGS = take_opt(ARGS, "--sibling-ca")    # --sibling-ca FILE: verify the sibling's certificate (https siblings)
if SIB_CA and not SIB_URL:
    raise SystemExit("proxy: --sibling-ca goes with --sibling")
if SIB_CA and not os.path.isfile(SIB_CA):
    raise SystemExit(f"proxy: --sibling-ca file not found: {SIB_CA}")
ENSURE, ARGS = take_flag(ARGS, "--serve-default")   # model PC, wake command and model alias: from the config file
CONF_PATH, ARGS = take_opt(ARGS, "--config")
FROM_CACHE = not ARGS and load_cached()      # started without parameters: reuse the last ones
if CONF_PATH and not ENSURE and not SELFTEST:
    raise SystemExit("proxy: --config FILE goes with --serve-default")
ENSURE_CONF = ""                             # the config file of this run, when it ensures the model is served
if ENSURE or (FROM_CACHE and load_cached_ensure() and not SELFTEST):
    ENSURE_CONF = os.path.abspath(os.path.expanduser(CONF_PATH or (FROM_CACHE and load_cached_ensure()) or CONF_DEFAULT))
if ENSURE_CONF and not SELFTEST:
    _wake, ALIAS = ensure_settings(ENSURE_CONF)
    WAKE = wake_settings(WAKE_FLAGS, _wake)
else:
    ALIAS = None                             # the model id clients may use (MODEL_ALIAS), only with --serve-default
    WAKE = wake_settings(WAKE_FLAGS, load_cached_wake() if FROM_CACHE else {})
# missing trailing arguments fall back to the defaults
UPSTREAM, PORT, LOGDIR = (FROM_CACHE or ARGS + DEFAULTS[len(ARGS):])[:3]
PORT = int(PORT)
UPSTREAM = UPSTREAM.rstrip("/")
if UPSTREAM.endswith("/v1") and not SELFTEST:
    print(f"proxy: upstream {UPSTREAM} ends in /v1; fixing it: /v1/... requests go to {UPSTREAM[:-3]}/v1/..., "
          f"requests without /v1 get it added")
os.makedirs(LOGDIR, exist_ok=True)
P = urllib.parse.urlparse(UPSTREAM)
LOGFILE = (LOGDIR.rstrip("/") + f"/llmproxy-{time.strftime('%Y%m%d-%H%M%S')}-"
           f"{P.port or (443 if P.scheme == 'https' else 80)}.jsonl")
DROP = {"content-length", "transfer-encoding", "connection", "keep-alive", "host"}

# The dashboard also loads <proxy dir>/dashboard.css (and themes/<name>.css): user styles on top of the
# built-in ones, so a design can be tried out by editing that file and reloading the page.
HERE = os.path.dirname(os.path.abspath(__file__))
THEMES = os.path.join(HERE, "themes")
THEME_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")   # a theme, not a path: no "/", no ".."


def theme_names():
    """Theme names of every css file the dashboard may load, the active default first."""
    found = set()
    for d in (THEMES, HERE):
        try:
            found |= {f[:-4] for f in os.listdir(d) if f.endswith(".css") and THEME_NAME.match(f[:-4])}
        except OSError:
            pass
    return sorted(found, key=lambda n: (n != (CSS or "default"), n))


def theme_css(name):
    """One theme as css text, re-read whenever the file changes; "" if there is none."""
    name = name if THEME_NAME.match(name or "") else (CSS or "default")
    for d in (THEMES, HERE):
        path = os.path.join(d, name + ".css")
        try:
            stamp = os.stat(path)[:8]                      # mtime, size: enough to notice an edit
        except OSError:
            continue
        if theme_css.cache.get("name") != name or theme_css.cache.get("stamp") != stamp:
            try:
                with open(path, encoding="utf-8") as f:
                    theme_css.cache = {"name": name, "stamp": stamp, "css": f.read()}
            except OSError as e:
                return f"/* {path}: {e} */"
        return theme_css.cache["css"]
    return ""


theme_css.cache = {}

LOG = collections.deque(maxlen=50)  # finished requests
TOTAL = {"requests": 0, "tokens": 0, "dec_tokens": 0, "secs": 0.0, "peak": 0.0, "since": time.time()}  # since start
LIVE = {}                           # in-flight requests that are streaming, keyed by counter
PENDING = {}                        # requests sent upstream, no response yet (prefill phase)
KEY = itertools.count()
KEEP_EV = 8                         # finished requests that keep their per-token timeline (for the decode graph)
MIN_WINDOW = 10                     # the decode graph averages over at least this many tokens
MA_PERIOD = 20                      # samples in the moving average drawn over the decode curve


def record(entry):
    """Add a finished request to the recent list and the since-start totals."""
    LOG.append(entry)
    TOTAL["requests"] += 1
    TOTAL["tokens"] += entry["tokens"]
    if entry["secs"] > 0:               # secs is decode time only; 0 = no decode timing (never prefill time)
        TOTAL["dec_tokens"] += entry["tokens"]
        TOTAL["secs"] += entry["secs"]
    TOTAL["peak"] = max(TOTAL["peak"], entry["tok_s"] or 0.0)
    for old in list(LOG)[:-KEEP_EV]:    # only the newest few keep their timeline
        old.pop("ev", None)
        old.pop("text", None)
        old.pop("snippets", None)


def dump(prompt, entry, out):
    try:
        prompt = json.loads(prompt)
    except (ValueError, TypeError):
        prompt = str(prompt)
    try:
        with open(LOGFILE, "a") as f:
            f.write(json.dumps({"t": time.strftime("%F %T"), "prompt": prompt, "out": out,
                                "model": entry["model"], "tokens": entry["tokens"],
                                "tok_s": entry["tok_s"], "ttft_ms": entry["ttft_ms"],
                                "prompt_tokens": entry.get("prompt_tokens"),
                                "cached_tokens": entry.get("cached"),
                                "prefill_tok_s": entry.get("prefill_tok_s"),
                                "effective_tok_s": entry.get("effective_tok_s")},
                               ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"proxy: cannot write {LOGFILE}: {e}")

# shortcut: 1 SSE delta event = 1 token, with max(events, chars/4) as fallback
# for servers that batch deltas. upgrade: trust usage.completion_tokens only.
def sse(line):
    """-> (delta_events, delta_text, usage dict or None, timings dict or None) for one SSE line."""
    if not line.startswith(b"data:"):
        return 0, "", None, None
    try:
        d = json.loads(line[5:].strip())
    except ValueError:
        return 0, "", None, None
    tim = d.get("timings") if isinstance(d, dict) else None
    if isinstance(d, dict) and d.get("usage"):
        return 0, "", d["usage"], tim
    txt = ""
    for c in d.get("choices", []) if isinstance(d, dict) else []:
        delta = c.get("delta") or c
        txt += delta.get("content") or delta.get("reasoning_content") or delta.get("text") or ""
        for tc in delta.get("tool_calls") or []:   # tool-call name/argument deltas are decode tokens too:
            fn = tc.get("function") or {}          # without them usage counts tokens the timeline never sees,
            txt += fn.get("name") or ""
            txt += fn.get("arguments") or ""
    return (1 if txt else 0), txt, None, tim


def usage_numbers(u):
    """-> (completion_tokens, prompt_tokens, cached_prompt_tokens), each 0/None when the server did not say."""
    u = u or {}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
    return u.get("completion_tokens") or 0, u.get("prompt_tokens"), cached


def est(text):
    return max(1, len(text) // 4)


def prompt_estimate(body):
    """Rough prompt size (chars/4) from a request body, for servers that report no prompt_tokens."""
    try:
        j = json.loads(body)
        chars = len(j["prompt"]) if isinstance(j.get("prompt"), str) else 0
        for m in j.get("messages") or []:
            c = m.get("content")
            chars += (sum(len(x.get("text", "")) for x in c if isinstance(x, dict)) if isinstance(c, list)
                      else len(c) if isinstance(c, str) else 0)
        if j.get("tools"):
            chars += len(json.dumps(j["tools"]))
        return max(1, chars // 4) if chars else 0
    except (ValueError, TypeError, AttributeError):
        return 0


def event_tokens(txt):
    """Tokens in one SSE delta: one, unless the server batches (long text per event)."""
    return 1 if len(txt) <= 12 else max(1, len(txt) // 4)


def capture_snippet(e, now, final=False):
    if e["first"] is None or not e["out"]:
        return
    elapsed = now - e["first"]
    snippets = e["snippets"]
    text = e["out"][-120:]
    if (final or elapsed - (snippets[-1][0] if snippets else 0) >= 10) and (not snippets or snippets[-1][1] != text):
        snippets.append((elapsed, text))


def rate(e):
    return e["tokens"] / (e["last"] - e["first"]) if e["first"] and e["last"] > e["first"] else 0.0


def decode_stats(e, tim):
    """-> (decode seconds, tok/s): the engine's own timings when it sends them, else the arrival span.
    The arrival span alone lies when the server batches deltas or counts tokens the deltas never show."""
    if tim and tim.get("predicted_ms"):
        secs = tim["predicted_ms"] / 1000
        return secs, round((tim.get("predicted_n") or e["tokens"]) / secs, 1) if secs > 0 else 0.0
    secs = (e["last"] - e["first"]) if e["first"] and e["last"] > e["first"] else 0.0
    return secs, round(e["tokens"] / secs, 1) if secs > 0 else 0.0


MIN_PREFILL_NEW = 128   # below this many uncached tokens the time to first token is fixed overhead, not reading speed


def prefill_stats(prompt, cached, ttft_ms):
    """-> (new prompt tokens, prefill tok/s or None, effective tok/s or None).

    prefill tok/s = uncached prompt tokens / time to first token: how fast the server reads. None when fewer than
    MIN_PREFILL_NEW tokens were new (a cache hit: the rate would only measure overhead, e.g. 1 token / 117 ms = 9 tok/s).
    effective tok/s = all prompt tokens / time to first token: the speed a user feels, cache included."""
    new = max(0, (prompt or 0) - (cached or 0))
    sec = ttft_ms / 1000 if ttft_ms and ttft_ms > 0 else 0
    pre = round(new / sec) if sec and new >= MIN_PREFILL_NEW else None
    eff = round(prompt / sec) if sec and prompt else None
    return new, pre, eff


def split_timings(j, tok):
    """Non-streaming response -> (decode seconds, decode tok/s or None, prefill ms).

    Uses llama.cpp's `timings` {prompt_ms, predicted_ms, predicted_n}. Without them the decode rate is unknown:
    (0.0, None, 0), so the entry stays out of the decode average and the peak."""
    t = (j or {}).get("timings") if isinstance(j, dict) else None
    if not isinstance(t, dict):
        return 0.0, None, 0
    pms, dms = t.get("prompt_ms") or 0, t.get("predicted_ms") or 0
    n = t.get("predicted_n") or tok
    secs = dms / 1000 if dms > 0 else 0.0
    return secs, (round(n / secs, 1) if secs and n else None), round(pms) if pms > 0 else 0


def curve(ev, scale=1.0, win=MIN_WINDOW, maxpts=200):
    """Decode speed along one request: [(output token index, tok/s over the last >= win tokens, moving average)].

    The moving average is the mean of the last MA_PERIOD of those samples (fewer at the start of a request).

    ev is [(seconds since the first token, tokens so far), ...]. A window always spans at least `win`
    tokens, so one slow or one bursty token (speculative drafts arrive together) does not spike the line.
    """
    win = max(MIN_WINDOW, int(win))
    pts, j, recent, total = [], 0, collections.deque(), 0.0
    for i in range(1, len(ev)):
        t, c = ev[i][0], ev[i][1] * scale
        while j + 1 < i and c - ev[j + 1][1] * scale >= win:
            j += 1
        tj, cj = ev[j][0], ev[j][1] * scale
        if c - cj >= win and t > tj:
            v = (c - cj) / (t - tj)
            recent.append(v); total += v
            if len(recent) > MA_PERIOD:
                total -= recent.popleft()
            pts.append((round(c), round(v, 1), round(total / len(recent), 1), round(t, 3)))   # (token, rate, moving average, elapsed seconds)
    if len(pts) > maxpts:
        step = -(-len(pts) // maxpts)
        pts = pts[::step] + ([pts[-1]] if (len(pts) - 1) % step else [])
    return pts


def clean(e):
    """A request entry for JSON: rounded, without the raw timeline and the response text."""
    return {k: (round(v, 1) if isinstance(v, float) else v) for k, v in e.items()
            if k not in ("t0", "ev", "out", "text", "snippets", "scaled", "prompt_guess")}


def snapshot(window=MIN_WINDOW):
    window = max(MIN_WINDOW, int(window))
    done = list(LOG)
    live = [e for e in list(LIVE.values()) if e["first"]]
    now = time.time()
    pending = [{"id": e["id"], "path": e["path"], "model": e["model"], "prompt_guess": e["prompt_guess"],
                "elapsed_s": round(now - e["t0"], 1)}
               for e in list(PENDING.values()) + [e for e in list(LIVE.values()) if not e["first"]]]
    tok = sum(r["tokens"] for r in done)
    sec = sum(r["secs"] for r in done if r["secs"] > 0)
    dtok = sum(r["tokens"] for r in done if r["secs"] > 0)
    decode = []
    for e, is_live in [(r, False) for r in done[-KEEP_EV:]] + [(e, True) for e in live]:
        if e.get("ev"):
            scale = (e["tokens"] / e["ev"][-1][1]) if (not is_live and e.get("scaled") and e["ev"][-1][1]) else 1.0
            decode.append({"id": e.get("id"), "live": is_live, "start": round(e.get("start", 0), 1),
                           "model": e["model"], "tokens": e["tokens"],
                           "first": e.get("first") or e.get("start", 0),
                           "text": e.get("text") or (e.get("out") or "")[-120:],
                           "snippets": e.get("snippets", []),
                           "points": curve(e["ev"], scale, window)})
    roll = [p[1] for d in decode for p in d["points"]]
    out = {
        "requests": len(done),
        "tokens": tok,
        "avg_tok_s": round(dtok / sec, 1) if sec else 0.0,   # decode only: tokens / decode seconds
        "window": window,
        "uptime_s": round(now - TOTAL["since"]),
        "served": SERVED,
        "ensure": {"wake": bool(WAKER), "host": WAKER.host if WAKER else None, "alias": ALIAS},   # wake mode + id rewrite state, for the dashboard
        "started_at": TOTAL["since"],
        "total_requests": TOTAL["requests"],
        "total_tokens": TOTAL["tokens"],
        "peak_request_tok_s": TOTAL["peak"],
        "peak_rolling_tok_s": max(roll) if roll else 0.0,
        "pending": pending,
        "live": [clean(e) | {"ttft_ms": round((e["first"] - e["t0"]) * 1000), "tok_s": round(rate(e), 1)}
                 for e in live],
        "last": [clean(r) for r in reversed(done)],
        "decode": decode,
        "prefill": [{k: r.get(k) for k in ("id", "start", "prompt_tokens", "cached", "new_tokens", "ttft_ms",
                                           "prefill_tok_s", "effective_tok_s", "prompt_est", "model")}
                    for r in done if r.get("prefill_tok_s") is not None],
    }
    if SIB_URL:                                   # the sibling's stats, merged into this dashboard
        sib = SIB["stats"] or {}
        out["sibling"] = {"url": SIB_URL, "ok": SIB["ok"], "stale": SIB["stale"], "checked": SIB["checked"],
                          **{k: sib.get(k) for k in ("uptime_s", "total_requests", "total_tokens", "avg_tok_s",
                                                     "peak_rolling_tok_s", "requests", "tokens", "served")}}
    return out


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>llmproxy</title>
<link id="css" rel="stylesheet" href="/dashboard.css?theme=__CSS__">
<style>
:root{
--bg:#101214;--panel:#181b1f;--raise:#21262b;--sel:#303841;--line:#2d3239;--row:#22272d;--grid:#272c32;
--text:#eceff3;--dim:#a5afbb;--faint:#8b97a4;
--accent:#49ccb1;--live:#f0ba61;--prefill:#7eafff;--bad:#ff8389;--snippet:#e6a5c8;
--radius:10px;--shadow:0 10px 30px #00000080;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:light){:root{
--bg:#f5f6f8;--panel:#fff;--raise:#f0f2f5;--sel:#e5ebf2;--line:#d8dfe7;--row:#eef1f5;--grid:#e7ebf0;
--text:#181d24;--dim:#526071;--faint:#647282;
--accent:#087b69;--live:#885100;--prefill:#245eb2;--bad:#b32636;--snippet:#8f0f57;
--shadow:0 8px 22px #0000001c}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:13px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;
-webkit-font-smoothing:antialiased}
main{max-width:1240px;margin:0 auto;padding:0 24px 28px}
@media (max-width:640px){main{padding:0 14px 24px}}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}

header{position:sticky;top:0;z-index:6;display:flex;align-items:center;gap:12px;flex-wrap:wrap;
padding:10px 0 9px;margin-bottom:20px;border-bottom:1px solid var(--line);
background:color-mix(in srgb,var(--bg) 86%,transparent);backdrop-filter:blur(9px)}
h1{font-size:17px;margin:0;font-weight:650;letter-spacing:-.015em}
.route{font:12px/1.4 var(--mono);color:var(--faint);white-space:nowrap}
.route b{color:var(--dim);font-weight:600}
.chip{display:inline-flex;align-items:center;gap:7px;padding:3px 9px;border-radius:999px;
border:1px solid var(--line);background:var(--panel);font-size:12px;color:var(--dim)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--faint)}
.chip.gen .dot{background:var(--live);animation:p 1s infinite}.chip.pre .dot{background:var(--prefill);animation:p .7s infinite}
.chip.err{border-color:var(--bad);color:var(--bad)}.chip.err .dot{background:var(--bad)}
.chip.up .dot{background:var(--live)}#served{cursor:pointer}#mtext{max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
@keyframes p{50%{opacity:.25}}
.spacer{flex:1}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:7px;overflow:hidden;background:var(--panel)}
.seg button,.seg select{background:transparent;color:var(--dim);border:0;padding:6px 11px;font:inherit;cursor:pointer;
min-height:30px;transition:background .15s,color .15s}
.seg button+button,.seg button+select,.seg select+button{border-left:1px solid var(--line)}
.seg button:hover,.seg select:hover{background:var(--raise);color:var(--text)}
.seg button.on{background:var(--sel);color:var(--text);font-weight:600}
.sub{color:var(--faint);font-size:11.5px}
.seg.ghost{background:transparent;border-color:transparent}
.seg.ghost button{color:var(--faint)}

.hero{display:grid;grid-template-columns:minmax(192px,1fr) minmax(0,5fr);gap:16px;margin-bottom:16px}
@media (max-width:820px){.hero{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);padding:16px}
.big{font:600 36px/1 var(--mono);font-variant-numeric:tabular-nums;letter-spacing:-.03em}
.big.live{color:var(--live)}
.bigl{color:var(--faint);font-size:12px;margin-top:4px}
.cards{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:14px 12px}
@media (max-width:1100px){.cards{grid-template-columns:repeat(3,minmax(0,1fr))}}
.card b{display:block;font:600 20px/1.2 var(--mono);font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.card span{display:block;color:var(--faint);font-size:11px;margin-top:2px}

.grid2{display:grid;grid-template-columns:minmax(0,var(--left,1fr)) 16px minmax(0,var(--right,1fr));margin-bottom:16px}
.splitter{cursor:col-resize;touch-action:none;position:relative}
.splitter:after{content:"";position:absolute;inset:calc(50% - 14px) 7px;background:var(--line);border-radius:3px;transition:background .15s}
.splitter:hover:after,.splitter:focus-visible:after{background:var(--accent)}
@media (max-width:900px){.grid2{grid-template-columns:1fr;gap:12px}.splitter{display:none}}
.panel h2{margin:0;font-size:14px;font-weight:600;letter-spacing:-.01em}
details.why{margin:4px 0 8px}
details.why>summary{display:inline-flex;align-items:center;gap:6px;cursor:pointer;list-style:none;
color:var(--faint);font-size:11.5px;padding:2px 0;transition:color .15s}
details.why>summary::-webkit-details-marker{display:none}
details.why>summary:before{content:"";border:3.5px solid transparent;border-left-color:currentColor;transition:transform .15s}
details.why[open]>summary:before{transform:rotate(90deg)}
details.why>summary:hover{color:var(--text)}
.panel .hint{color:var(--dim);font-size:12px;line-height:1.55;max-width:66ch}
.ticker{display:flex;align-items:center;gap:8px;height:28px;margin-top:12px;border-top:1px solid var(--row);
color:var(--dim);font:12px/1.3 var(--mono)}
.ticker:before{content:"recent output";flex:none;color:var(--faint);font:10px/1 system-ui,sans-serif;
letter-spacing:.06em;text-transform:uppercase}
.ticker span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;animation:fade .4s ease-out}
@keyframes fade{from{opacity:0}}
.chartwrap{position:relative;height:232px}
canvas{width:100%;height:100%;display:block}
.tip{position:absolute;pointer-events:none;background:var(--panel);border:1px solid var(--line);border-radius:8px;
padding:8px 10px;font-size:12px;line-height:1.5;white-space:nowrap;display:none;z-index:2;box-shadow:var(--shadow)}
.empty{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:var(--faint);font-size:12px}
.legend{display:flex;gap:4px 12px;flex-wrap:wrap;font-size:12px;color:var(--dim);margin-top:8px}
.legend i{display:inline-block;width:9px;height:3px;border-radius:2px;margin-right:6px;vertical-align:middle}
table{width:100%;border-collapse:collapse;font-size:13px}
th{color:var(--faint);font-weight:600;font-size:11px;letter-spacing:.03em;text-transform:uppercase;
text-align:right;padding:6px 10px;border-bottom:1px solid var(--line)}
td{padding-block:4px;line-height:1.25;text-align:right;font-variant-numeric:tabular-nums;border-bottom:1px solid var(--row)}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
tbody tr:hover td{background:var(--raise)}
.sub2{font-size:11px;color:var(--faint)}
td.m{max-width:230px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
tr.l td{background:color-mix(in srgb,var(--live) 8%,transparent)}
td .now{color:var(--live);font-weight:600}
.tw{overflow-x:auto}
footer{color:var(--faint);font-size:11.5px;margin-top:18px;display:flex;gap:16px;flex-wrap:wrap;align-items:baseline}
footer a{color:var(--dim);text-decoration:underline}
</style></head><body><main>
<header>
 <h1>llmproxy</h1><span class="route">:__PORT__ &rarr; <b>__UPSTREAM__</b></span>
 <span class="chip" id="status"><span class="dot"></span><span id="stext">connecting</span></span>
 <span class="chip" id="served" title="what the upstream's /v1/models lists, checked every 15 s"><span class="dot"></span><span id="mtext">model: ?</span></span>
 <span class="chip" id="alias" style="display:none" title=""></span>
 <span class="spacer"></span>
 <span class="sub">decode window</span>
 <span class="seg" id="win"><button data-w="25">25 tok</button><button data-w="100">100 tok</button><button data-w="250">250 tok</button></span>
 <span class="seg ghost"><button id="clear" title="Clear the graphs in this browser tab only">Clear charts</button></span>
 __THEME__
</header>

<section class="hero">
 <div class="panel"><div class="big" id="big">-</div><div class="bigl" id="bigl">tok/s</div></div>
 <div class="panel"><div class="cards" id="cards"></div></div>
</section>

<section id="sibsec" style="display:none">
 <div class="panel"><h2 id="sibhead">sibling instance</h2><div class="cards" id="sibcards"></div></div>
</section>

<section class="grid2" id="charts">
 <div class="panel">
  <h2>Inference (decode) speed</h2>
  <details class="why"><summary>How to read this chart</summary>
   <p class="hint" id="dhint">tok/s over a sliding window of at least 25 tokens, against the output token position. Newest request is brightest.</p></details>
  <div class="chartwrap"><canvas id="dc"></canvas><div class="empty" id="de">no request measured yet</div><div class="tip" id="dt"></div></div>
  <div class="legend" id="dl"></div>
  <div class="ticker" id="ticker" aria-label="Recent generated text"></div>
 </div>
 <div id="splitter" class="splitter" role="separator" tabindex="0" aria-label="Resize charts" aria-orientation="vertical" aria-valuemin="20" aria-valuemax="80" aria-valuenow="50" title="Drag or use arrow keys to resize charts"></div>
 <div class="panel">
  <h2>Prefill speed</h2>
  <details class="why"><summary>How to read this chart</summary>
   <p class="hint">uncached prompt tokens / time to first token, one bar per request. Requests with fewer than 128 uncached tokens (cache hits) are left out: their time to first token is overhead, not reading speed. Hover shows the effective rate over all prompt tokens.</p></details>
  <div class="chartwrap"><canvas id="pc"></canvas><div class="empty" id="pe">no prefill measured yet</div><div class="tip" id="pt"></div></div>
  <div class="legend"><span><i style="background:var(--prefill)"></i>rate from reported token count</span>
   <span><i style="background:var(--prefill);opacity:.4"></i>rate from estimated token count</span></div>
 </div>
</section>

<section class="panel">
 <h2>Recent requests</h2>
 <div class="tw"><table><thead><tr><th>time</th><th>model</th><th>prompt</th><th>cached</th><th>prefill tok/s</th>
 <th>ttft</th><th>out tok</th><th>decode tok/s</th><th>all-in tok/s</th></tr></thead><tbody id="rows"></tbody></table></div>
</section>
<footer><span id="ver"></span><span>Token counts come from the server's usage when it sends it. Decode speed comes from the server's own timings when it sends them (streaming and non-streaming), otherwise from token arrivals at the proxy; without timings a non-streaming request shows no decode speed.</span>
 <a href="/stats">/stats</a></footer>
</main>
<script>
"use strict";
const $=id=>document.getElementById(id);
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const MA=20;
let win=25;try{const w=+localStorage.getItem("llmproxy.win");if([25,100,250].includes(w))win=w}catch(e){}
let S=null,clearAt=null;
try{clearAt=JSON.parse(sessionStorage.getItem("llmproxy.clear"))}catch(e){}
$("clear").onclick=()=>{if(!S)return;
  clearAt={id:Math.max(-1,...[...S.last,...S.live,...S.pending,...S.decode,...S.prefill].map(e=>e.id)),
           started_at:S.started_at};
  try{sessionStorage.setItem("llmproxy.clear",JSON.stringify(clearAt))}catch(e){}
  $("dt").style.display="none";$("pt").style.display="none";render(S);
};
function displayed(s){
  if(!clearAt)return s;
  if(s.started_at!==clearAt.started_at){clearAt=null;try{sessionStorage.removeItem("llmproxy.clear")}catch(e){};return s}
  return {...s,decode:s.decode.filter(e=>e.id>clearAt.id),prefill:s.prefill.filter(e=>e.id>clearAt.id)};
}
const fmt=(n,d=1)=>n==null?"-":(+n).toLocaleString(undefined,{maximumFractionDigits:d});
const tick=n=>n>=1e6?(n/1e6).toFixed(n%1e6?1:0)+"M":n>=1e3?(n/1e3).toFixed(n%1e3?1:0)+"k":fmt(n,n<10?1:0);
const hms=t=>new Date(t*1000).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit",second:"2-digit"});
const dur=s=>s<90?s+" s":s<5400?Math.round(s/60)+" min":(s/3600).toFixed(1)+" h";
const median=a=>{if(!a.length)return null;a=[...a].sort((x,y)=>x-y);return a[a.length>>1]};
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

for(const b of document.querySelectorAll("#win button")){
  b.onclick=()=>{win=+b.dataset.w;try{localStorage.setItem("llmproxy.win",win)}catch(e){};mark();poll()};
}
function mark(){for(const b of document.querySelectorAll("#win button"))b.classList.toggle("on",+b.dataset.w===win);
  $("dhint").textContent="one band per request, oldest on the left. Decode: tok/s over a sliding window of at least "+win+" tokens, against the output token position, with a "+MA+"-sample moving average in front (left scale, logarithmic above "+LOG_ABOVE+" tok/s). The blue bar is prefill tok/s on the right scale."}

function nice(max){if(max<=0)return 10;const p=10**Math.floor(Math.log10(max)),f=max/p;
  return (f<=1?1:f<=2?2:f<=2.5?2.5:f<=5?5:10)*p}

// left y scale: linear, but logarithmic (1 .. next power of 10) once the data exceeds LOG_ABOVE tok/s
const LOG_ABOVE=1000;
function yscale(max,T,ph,canLog){
  if(canLog&&max>LOG_ABOVE){const top=10**Math.ceil(Math.log10(max*1.08)),dec=Math.log10(top),ticks=[];
    for(let k=0;k<=dec;k++)ticks.push(10**k);
    return{log:true,max:top,ticks,Y:y=>T+ph-Math.log10(Math.max(y,1))/dec*ph}}
  const ymax=nice(max*1.08),step=nice(ymax/4),top=Math.ceil(ymax/step)*step;
  const ticks=[];for(let v=0;v<=top+1e-9;v+=step)ticks.push(v);   // a round step, not ymax/4
  return{log:false,max:top,ticks,Y:y=>T+ph-(y/top)*ph}}

// chart geometry: a second scale (m.ymax2) needs room for tick labels on the right too
function pad(m){return{L:48,R:m.ymax2?52:12,T:18,B:24}}

// ---- a small canvas chart: lines (decode) or bars (prefill) with hover read-out
function Chart(canvas,tip,empty){
  const c=canvas.getContext("2d");let model=null;
  function size(){const r=canvas.getBoundingClientRect(),d=devicePixelRatio||1;
    if(canvas.width!==Math.round(r.width*d)||canvas.height!==Math.round(r.height*d)){
      canvas.width=Math.round(r.width*d);canvas.height=Math.round(r.height*d)}
    c.setTransform(d,0,0,d,0,0);return[r.width,r.height]}
  function draw(m,hover){
    model=m;const[w,h]=size();c.clearRect(0,0,w,h);
    const has=m&&m.items.length;empty.style.display=has?"none":"flex";if(!has)return;
    const{L,R,T,B}=pad(m),pw=w-L-R,ph=h-T-B;
    const ys=yscale(m.ymax,T,ph,m.canLog),ymax=ys.max,ymax2=m.ymax2?nice(m.ymax2*1.08):null;
    const xmin=m.xmin,xmax=m.xmax>m.xmin?m.xmax:m.xmin+1;
    const X=x=>L+(x-xmin)/(xmax-xmin)*pw,Y=ys.Y;
    c.font="11px system-ui,sans-serif";c.textBaseline="middle";
    c.strokeStyle=css("--grid");c.lineWidth=1;
    ys.ticks.forEach(v=>{const y=Math.round(Y(v))+.5;
      c.beginPath();c.moveTo(L,y);c.lineTo(w-R,y);c.stroke();
      c.textAlign="right";c.fillStyle=css("--dim");c.fillText(tick(v),L-6,y)});
    if(ymax2)for(let i=0;i<=4;i++){const y=Math.round(T+ph-ph*i/4)+.5;
      c.textAlign="left";c.fillStyle=css("--prefill");c.fillText(tick(ymax2*i/4),w-R+6,y)}
    c.textBaseline="top";c.fillStyle=css("--dim");
    const xt=m.xticks||[];let last="";
    xt.forEach((x,i)=>{const lbl=m.xfmt(x);if(!lbl||lbl==last)return;last=lbl;
      c.textAlign=i?"right":"left";                       // the first and last sit on their edge
      c.fillText(lbl,X(x),T+ph+6)})
    // name the two scales above the plot: which number is which, and when the left one goes logarithmic
    c.textAlign="left";c.textBaseline="alphabetic";c.font="10px system-ui,sans-serif";
    c.fillStyle=css("--faint");c.fillText("decode \u00b7 tok/s"+(ys.log?" \u00b7 log":""),2,T-7);
    if(ymax2){c.textAlign="right";c.fillStyle=css("--prefill");c.fillText("prefill \u00b7 tok/s",w-2,T-7)}
    m.draw(c,X,Y,{L,T,pw,ph,hover,Y2:y=>ymax2?T+ph-(y/ymax2)*ph:Y(y)});
  }
  canvas.onmousemove=ev=>{if(!model)return;const r=canvas.getBoundingClientRect(),mx=ev.clientX-r.left,my=ev.clientY-r.top;
    const hit=model.hit(mx,my,r.width,r.height);
    if(!hit){tip.style.display="none";draw(model,null);return}
    tip.innerHTML=hit.html;tip.style.display="block";
    tip.style.left=Math.min(r.width-tip.offsetWidth-4,Math.max(4,hit.x+12))+"px";
    tip.style.top=Math.max(2,hit.y-tip.offsetHeight-8)+"px";draw(model,hit)};
  canvas.onmouseleave=()=>{tip.style.display="none";if(model)draw(model,null)};
  return{draw,redraw:()=>model&&draw(model,null)};
}
const dchart=Chart($("dc"),$("dt"),$("de")),pchart=Chart($("pc"),$("pt"),$("pe"));

// one band per request, oldest on the left: decode curve on the left scale, prefill bar on the right scale
function decodeModel(s){
  const series=s.decode.filter(d=>d.points.length).map((d,i)=>({d,i}));
  if(!series.length)return null;
  const pf={};for(const p of s.prefill)pf[p.id]=p;
  const n=series.length;
  let ymax=0,ymax2=0;
  for(const{d}of series)for(const p of d.points)ymax=Math.max(ymax,p[2]);   // scale on the moving average: a bursty raw sample stays off it
  for(const{d}of series){const q=pf[d.id];if(q)ymax2=Math.max(ymax2,q.prefill_tok_s)}
  const col=d=>d.live?css("--live"):css("--accent");
  const alpha=i=>d=>d.live?1:0.28+0.72*((i+1)/n);
  const bx=(i,d,p)=>i+(d.tokens?Math.min(1,p[0]/d.tokens):0);   // output token position inside the request's band
  const barw=pw=>Math.max(3,pw/n*.16);
  return{items:series.map(x=>x.d),ymax,ymax2:ymax2||null,canLog:true,xmin:0,xmax:n,
    xticks:[0,(n-1)/2,n-1],
    xfmt:x=>{const d=series[Math.min(n-1,Math.max(0,Math.round(x)))];return d?hms(d.d.start):""},
    draw(c,X,Y,g){
      c.lineJoin="round";const bw=barw(g.pw);
      series.forEach(({d,i})=>{const q=pf[d.id];if(!q)return;                     // prefill, own scale, at the start of the band
        c.globalAlpha=.55;c.fillStyle=css("--prefill");const y=g.Y2(q.prefill_tok_s);c.fillRect(X(i+.05),y,bw,g.T+g.ph-y)});
      c.globalAlpha=1;
      series.forEach(({d,i})=>{c.globalAlpha=Math.max(0.2,alpha(i)(d)*0.5);c.strokeStyle=col(d);c.lineWidth=1.3;   // raw rate: dim, cut off at the top
        c.beginPath();d.points.forEach((p,k)=>k?c.lineTo(X(bx(i,d,p)),Y(p[1])):c.moveTo(X(bx(i,d,p)),Y(p[1])));c.stroke()});
      series.forEach(({d,i})=>{c.globalAlpha=alpha(i)(d);c.strokeStyle=col(d);c.lineWidth=d.live?2.6:2;  // moving average: bright, in front
        c.beginPath();d.points.forEach((p,k)=>k?c.lineTo(X(bx(i,d,p)),Y(p[2])):c.moveTo(X(bx(i,d,p)),Y(p[2])));c.stroke();
        if(d.live){const p=d.points[d.points.length-1];c.fillStyle=col(d);c.beginPath();c.arc(X(bx(i,d,p)),Y(p[2]),3.5,0,7);c.fill()}});
      c.globalAlpha=1;
      // the extremes of the line you can actually read: one high and one low over the whole window
      let hi=null,lo=null;
      series.forEach(({d,i})=>d.points.forEach(p=>{
        if(!hi||p[2]>hi.p[2])hi={d,i,p};if(!lo||p[2]<lo.p[2])lo={d,i,p}}));
      c.font="600 10px ui-monospace,Menlo,monospace";c.textBaseline="middle";
      for(const[t,name,dy]of [[hi,"avg high",-11],[lo,"avg low",11]]){if(!t)continue;
        const px=Math.min(Math.max(X(bx(t.i,t.d,t.p)),g.L+34),g.L+g.pw-34),
              py=Math.min(Math.max(Y(t.p[2])+dy,g.T+7),g.T+g.ph-7);
        c.globalAlpha=.9;c.fillStyle=css("--text");c.beginPath();
        c.arc(X(bx(t.i,t.d,t.p)),Y(t.p[2]),2.5,0,7);c.fill();
        c.globalAlpha=1;c.textAlign="center";c.fillStyle=css("--dim");
        c.fillText(name+" "+fmt(t.p[2]),px,py)}
      c.globalAlpha=1;
      if(g.hover){c.strokeStyle=css("--dim");c.setLineDash([3,3]);c.beginPath();c.moveTo(g.hover.px,g.T);c.lineTo(g.hover.px,g.T+g.ph);c.stroke();c.setLineDash([])}},
    hit(mx,my,w,h){const{L,R,T,B}=pad({ymax2}),pw=w-L-R,ph=h-T-B;
      if(my<T||my>T+ph)return null;
      const X=x=>L+x/n*pw,Y=yscale(ymax,T,ph,true).Y,bw=barw(pw);
      const Y2=v=>ymax2?T+ph-v/nice(ymax2*1.08)*ph:null;
      for(const{i,d}of series){const q=pf[d.id],x0=X(i+.05);          // the bar is narrow: read it before the lines
        if(q&&mx>=x0-2&&mx<=x0+bw+2&&my>=Y2(q.prefill_tok_s)-2)
          return{x:x0+bw/2,y:Y2(q.prefill_tok_s),
            html:"<b>"+fmt(q.prefill_tok_s,0)+" tok/s</b> prefill (right scale)<br>"+fmt(q.new_tokens,0)+" new tokens"+(q.prompt_est?" (est.)":"")+
            (q.cached?", "+fmt(q.cached,0)+" cached":"")+(q.effective_tok_s?"<br>"+fmt(q.effective_tok_s,0)+" tok/s effective (all prompt tokens)":"")+"<br>ttft "+fmt(q.ttft_ms,0)+" ms<br><span style='color:var(--dim)'>"+hms(q.start)+"</span>"}}
      let best=null,bd=1e9;
      for(const{d,i}of series)for(const p of d.points){const px=X(bx(i,d,p)),dd=Math.abs(mx-px)+Math.abs(my-Y(p[2]))*.35;
        if(dd<bd){bd=dd;best={d,p,px}}}
      if(!best||bd>40)return null;const{d,p,px}=best;
      return{x:px,y:Y(p[2]),px,
        html:"<b>"+fmt(p[2])+" tok/s</b> decode (left scale)<br>"+fmt(p[1])+" tok/s raw<br>token "+fmt(p[0],0)+" of "+fmt(d.tokens,0)+
        "<br><span style='color:var(--dim)'>"+hms(d.start)+(d.live?" - live":"")+"</span>"}}};
}
function prefillModel(s){
  const items=s.prefill.slice(-30);if(!items.length)return null;
  const ymax=Math.max(...items.map(p=>p.prefill_tok_s)),n=items.length;
  return{items,ymax,xmin:0,xmax:n,xticks:[0,(n-1)/2,n-1],
    xfmt:x=>{const p=items[Math.min(n-1,Math.max(0,Math.round(x)))];return p?hms(p.start):""},
    draw(c,X,Y,g){const bw=Math.max(2,g.pw/n*.7);
      items.forEach((p,i)=>{const x=X(i+.5)-bw/2,y=Y(p.prefill_tok_s);
        c.globalAlpha=p.prompt_est?.4:(g.hover&&g.hover.i===i?1:.85);c.fillStyle=css("--prefill");c.fillRect(x,y,bw,g.T+g.ph-y)});c.globalAlpha=1},
    hit(mx,my,w,h){const{L,R,T,B}=pad({}),pw=w-L-R,ph=h-T-B,i=Math.floor((mx-L)/pw*n);if(i<0||i>=n||my<T||my>T+ph)return null;
      const p=items[i],ymax2=nice(ymax*1.08);
      return{i,x:L+(i+.5)/n*pw,y:T+ph-p.prefill_tok_s/ymax2*ph,
        html:"<b>"+fmt(p.prefill_tok_s,0)+" tok/s</b> prefill<br>"+fmt(p.new_tokens,0)+" new tokens"+(p.prompt_est?" (est.)":"")+
        (p.cached?", "+fmt(p.cached,0)+" cached":"")+(p.effective_tok_s?"<br>"+fmt(p.effective_tok_s,0)+" tok/s effective (all prompt tokens)":"")+"<br>ttft "+fmt(p.ttft_ms,0)+" ms<br><span style='color:var(--dim)'>"+hms(p.start)+"</span>"}}};
}

function card(label,val,color){return"<div class='card'"+(color?" style='color:"+color+"'":"")+"><b>"+val+"</b><span>"+label+"</span></div>"}

const tickerHistory=[],tickerSeen=new Set();let tickerNext=0,tickerRunning=false,tickerStart=null,tickerItem=null,tickerText="";
function updateTicker(s){
  if(tickerStart!==s.started_at){tickerStart=s.started_at;tickerSeen.clear()}
  const incoming=[];
  for(const d of s.decode)for(const [t,text] of d.snippets||[]){
    const key=JSON.stringify([s.started_at,d.id,t]);
    if(text&&!tickerSeen.has(key)){tickerSeen.add(key);incoming.push({time:d.first+t,text})}}
  incoming.sort((a,b)=>a.time-b.time);
  if(incoming.length){tickerHistory.push(...incoming);tickerHistory.splice(0,Math.max(0,tickerHistory.length-3));tickerNext=tickerHistory.length-1}
  if(!tickerRunning&&tickerHistory.length)scrollTicker();
}
function scrollTicker(){
  tickerRunning=true;const target=tickerHistory[tickerNext].text;
  tickerNext=(tickerNext-1+tickerHistory.length)%tickerHistory.length;tickerText=target;
  if(tickerItem)tickerItem.remove();          // a fresh node restarts the css fade-in
  tickerItem=document.createElement("span");tickerItem.textContent=target;$("ticker").appendChild(tickerItem);
  setTimeout(scrollTicker,5000);
}

function render(s){
  S=s;updateTicker(s);
  const live=s.live[0],pend=s.pending[0];
  const lv=s.decode.find(d=>d.live),lp=lv&&lv.points.length?lv.points[lv.points.length-1][1]:null;
  const chip=$("status");chip.className="chip";
  if(pend&&!live){chip.classList.add("pre");$("stext").textContent="prefill "+fmt(pend.elapsed_s,1)+" s"+(pend.prompt_guess?" (~"+fmt(pend.prompt_guess,0)+" tok)":"")}
  else if(live){chip.classList.add("gen");$("stext").textContent="generating, "+fmt(live.tokens,0)+" tok"}
  else $("stext").textContent="idle";
  const sv=s.served||{},mc=$("served");mc.className="chip";
  const ids=(sv.models||[]).map(m=>m.id+(m.status&&m.status!=="loaded"?" ("+m.status+")":""));
  if(sv.state==="up"){mc.classList.add("up");$("mtext").textContent="serving "+ids[0]+(ids.length>1?" (+"+(ids.length-1)+")":"")}
  else if(sv.state==="down"){mc.classList.add("err");$("mtext").textContent="upstream down"+(sv.last?", last served "+sv.last:", no model")}
  else $("mtext").textContent=sv.state==="none"?"upstream up, no model listed":"model: ?";
  mc.title=(sv.checked?"upstream /v1/models, checked "+hms(sv.checked):"not checked yet")+(sv.last?". Click to copy the model id":"");
  mc.dataset.id=(sv.models&&sv.models[0]&&sv.models[0].id)||sv.last||"";
  const en=s.ensure||{},ac=$("alias");
  if(en.wake||en.alias){ac.style.display="";ac.className="chip"+(en.wake?" pre":"");
    const real=(sv.models&&sv.models[0]&&sv.models[0].id)||"?";
    ac.textContent=(en.wake?"wake ":"")+(en.alias?en.alias+" \u2192 "+real:"no rewrite");
    ac.title=(en.wake?"wake on demand ("+(en.host||"?")+")":"wake off")+
      (en.alias?"; requests for \""+en.alias+"\" are rewritten to the id the server serves":"; no model id rewrite");
  }else ac.style.display="none";
  const big=$("big");
  if(live){big.textContent=fmt(lp!=null?lp:live.tok_s);big.className="big live";$("bigl").textContent="tok/s now (last "+s.window+"+ tokens)"}
  else{big.textContent=fmt(s.avg_tok_s);big.className="big";$("bigl").textContent="tok/s, average of last "+s.requests+" requests"}
  const ttft=median(s.last.map(r=>r.ttft_ms).filter(x=>x>0)),pf=s.prefill.length?s.prefill[s.prefill.length-1].prefill_tok_s:null;
  $("cards").innerHTML=card("peak, rolling "+s.window+" tok",fmt(s.peak_rolling_tok_s),css("--accent"))+
    card("last prefill tok/s",fmt(pf,0),css("--prefill"))+card("median time to first token",ttft==null?"-":fmt(ttft,0)+" ms")+
    card("requests since start",fmt(s.total_requests,0))+card("tokens since start",fmt(s.total_tokens,0))+card("uptime",dur(s.uptime_s));
  const sibsec=$("sibsec");
  if(s.sibling){const b=s.sibling;sibsec.style.display="";
    $("sibhead").textContent="sibling instance: "+s.sibling.url+(b.ok?"":(b.stats?" (unreachable - showing its last stats)":" (unreachable yet)"));
    const bs=b.served||{},bm=(bs.models&&bs.models[0]&&bs.models[0].id)||"-";
    $("sibcards").innerHTML=card("uptime",b.uptime_s!=null?dur(b.uptime_s):"-")+card("requests",fmt(b.total_requests,0))+
      card("tokens",fmt(b.total_tokens,0))+card("avg tok/s",fmt(b.avg_tok_s||0,1))+
      card("serving",bs.state==="up"?bm:(bs.state==="down"?"down":"unknown"));}
  else sibsec.style.display="none";
  const graphs=displayed(s);dchart.draw(decodeModel(graphs),null);pchart.draw(prefillModel(graphs),null);
  $("dl").innerHTML="<span><i style='background:var(--accent)'></i>finished</span><span><i style='background:var(--live)'></i>live</span><span><i style='height:2px;background:var(--dim)'></i>"+MA+"-sample average</span><span><i style='height:1px;background:var(--dim);opacity:.5'></i>raw rate</span><span><i style='background:var(--prefill);height:8px;opacity:.55'></i>prefill (right scale)</span>";
  const rows=[];
  for(const e of s.live)rows.push("<tr class='l'><td>"+esc(hms(e.start))+"</td><td class='m'>"+esc(e.model)+"</td><td>"+fmt(e.prompt_tokens,0)+"</td><td>"+fmt(e.cached,0)+"</td><td>-</td><td>"+fmt(e.ttft_ms,0)+" ms</td><td>"+fmt(e.tokens,0)+"</td><td><span class=\"now\">"+(lp!=null?fmt(lp):fmt(e.tok_s))+" tok/s</span></td></tr>");
  for(const e of s.last.slice(0,15))rows.push("<tr><td>"+esc(e.start?hms(e.start):"")+"</td><td class='m' title='"+esc(e.path)+"'>"+esc(e.model||e.path)+"</td><td>"+(e.prompt_tokens!=null?(e.prompt_est?"~":"")+fmt(e.prompt_tokens,0):"-")+"</td><td>"+(e.cached?fmt(e.cached,0):"-")+"</td><td>"+(e.prefill_tok_s!=null?fmt(e.prefill_tok_s,0):(e.prompt_tokens&&e.ttft_ms?"<span style='color:var(--dim)' title='fewer than 128 uncached tokens: the time to first token is overhead, not reading speed'>cache hit</span>":"-"))+(e.effective_tok_s?"<span class='sub2' title='all prompt tokens / time to first token'> \u00b7 "+fmt(e.effective_tok_s,0)+" eff.</span>":"")+"</td><td>"+(e.ttft_ms?fmt(e.ttft_ms,0)+" ms":"-")+"</td><td>"+fmt(e.tokens,0)+"</td><td>"+fmt(e.tok_s)+"</td><td title='all-in: output tokens / total wall time of the request, prefill included'>"+(e.all_in_tok_s!=null?fmt(e.all_in_tok_s,1):"-")+"</td></tr>");
  $("rows").innerHTML=rows.join("")||"<tr><td colspan='8' style='text-align:center;color:var(--dim)'>no requests yet</td></tr>";
}
$("served").onclick=()=>{const id=$("served").dataset.id;if(!id)return;
  const done=()=>{$("mtext").textContent="copied: "+id};
  if(navigator.clipboard&&window.isSecureContext)navigator.clipboard.writeText(id).then(done,()=>prompt("model id",id));
  else prompt("model id (copy it)",id)};
let busy=false;
function poll(){if(busy||document.hidden)return;busy=true;
  fetch("/stats?window="+win,{cache:"no-store"}).then(r=>r.json()).then(render).catch(()=>{
    const chip=$("status");chip.className="chip err";$("stext").textContent="proxy unreachable"}).finally(()=>busy=false)}
const splitter=$("splitter"),charts=$("charts");let split=50;
try{split=+localStorage.getItem("llmproxy.split")||50}catch(e){}
function setSplit(value){
  split=Math.max(20,Math.min(80,value));charts.style.setProperty("--left",split+"fr");charts.style.setProperty("--right",(100-split)+"fr");
  splitter.setAttribute("aria-valuenow",Math.round(split));
  try{localStorage.setItem("llmproxy.split",split)}catch(e){}
  dchart.redraw();pchart.redraw();
}
splitter.onpointerdown=e=>{splitter.setPointerCapture(e.pointerId);e.preventDefault()};
splitter.onpointermove=e=>{if(!splitter.hasPointerCapture(e.pointerId))return;const r=charts.getBoundingClientRect();setSplit((e.clientX-r.left)/r.width*100)};
splitter.onkeydown=e=>{if(e.key==="ArrowLeft"||e.key==="ArrowRight"){setSplit(split+(e.key==="ArrowLeft"?-5:5));e.preventDefault()}};
setSplit(split);
addEventListener("resize",()=>{dchart.redraw();pchart.redraw()});
document.addEventListener("visibilitychange",poll);
const link=$("css"),themeSel=$("theme");
const defTheme=decodeURIComponent((String(link.href).match(/theme=([^&]*)/)||[,""])[1]);
let theme=defTheme;
function applyTheme(name){
  theme=name||defTheme;
  link.href="/dashboard.css?theme="+encodeURIComponent(theme);
  try{theme==defTheme?localStorage.removeItem("llmproxy.theme"):localStorage.setItem("llmproxy.theme",theme)}catch(e){}
  themeSel&&(themeSel.value=theme);dchart.redraw();pchart.redraw()}
link.onload=()=>{dchart.redraw();pchart.redraw()};
themeSel&&(themeSel.onchange=()=>applyTheme(themeSel.value));
try{const asked=new URLSearchParams(location.search).get("theme")||localStorage.getItem("llmproxy.theme");
  if(asked&&asked!=defTheme)applyTheme(asked)}catch(e){}
mark();$("ver").textContent="page v6";poll();setInterval(poll,1000);
</script></body></html>
"""


def page():
    """The dashboard with the upstream, its own port and the themes it can switch between."""
    esc = lambda s: urllib.parse.quote(str(s), safe="")
    names = theme_names()
    options = "".join(f'<option value="{esc(t)}"{" selected" if t == (CSS or "default") else ""}>'
                      f"{esc(t)}</option>" for t in names)
    # the dropdown is only worth showing when there is more than one style sheet to choose from
    selector = (f'<span class="seg"><select id="theme" title="style sheet in themes/ in the proxy '
                f'directory, or --css NAME at start">{options}</select></span>'
                if len(names) > 1 else "")
    # the route is read by humans, so it is escaped for HTML, not percent-encoded
    route = html.escape(re.sub(r"^\w+://", "", UPSTREAM), quote=False)
    return (PAGE.replace("__UPSTREAM__", route).replace("__PORT__", str(PORT))
            .replace("__CSS__", esc(CSS or "default")).replace("__THEME__", selector))


# Harnesses swallow most leading "/" or "!" input, so the trigger is a plain word with a
# prefix no harness uses, matched as a whole token anywhere in the last message.
# "/tps" stays for clients that pass it through.
TRIGGERS = {p + w for p in ("%", ";", "::") for w in ("tps", "tps_all")} | {"/tps", "/tokens"}


def command(body):
    """Return the trigger if the final message of a chat request contains one."""
    try:
        last = (json.loads(body).get("messages") or [])[-1]
        if last.get("role") != "user":    # e.g. tool result: an agent loop is mid-turn
            return None
    except (ValueError, IndexError, AttributeError):
        return None
    c = last.get("content")
    if isinstance(c, list):               # content-parts form
        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return next((t for t in (c or "").lower().split() if t in TRIGGERS), None)


def report_all():
    t = TOTAL
    up = time.time() - t["since"]
    if not t["requests"]:
        return f"llmproxy since start ({up / 60:.0f} min): no completions measured yet."
    return "\n".join([
        f"llmproxy tok/s since start ({time.strftime('%F %T', time.localtime(t['since']))}, up {up / 60:.0f} min)",
        f"- generation speed: {t['dec_tokens'] / t['secs']:.1f} tok/s average (decode only)" if t["secs"] else
        "- generation speed: n/a",
        f"- peak request: {t['peak']} tok/s",
        f"- {t['requests']} requests, {t['tokens']} tok, {t['dec_tokens']} of them timed in {t['secs']:.0f} s of generation",
        f"- wall-clock throughput: {t['tokens'] / up:.2f} tok/s over the whole uptime (includes idle time)"])


def report():
    s = snapshot()
    if not (s["live"] or s["last"]):
        return "llmproxy: no completions measured yet.\n(send %tps_all for totals since start)"
    lines = ["llmproxy tok/s"]
    for e in s["live"]:
        lines.append(f"- live: {e['tok_s']} tok/s, {e['tokens']} tok so far, {e['ttft_ms']} ms ttft")
    for i, e in enumerate(s["last"][:5]):
        lines.append(f"- {'last' if i == 0 else f'-{i}  '}: {e['tok_s'] if e['tok_s'] is not None else 'n/a'} tok/s, {e['tokens']} tok, "
                     f"{e['ttft_ms']} ms ttft, {e['model']}")
    lines.append(f"- average over the last {s['requests']} requests: {s['avg_tok_s']} tok/s ({s['tokens']} tok)")
    lines.append("(send %tps_all for totals since the proxy started)")
    return "\n".join(lines)


def completion(text, model, stream):
    """Synthetic OpenAI chat completion (or SSE stream) carrying `text`."""
    base = {"id": "llmproxy-cmd", "created": int(time.time()), "model": model or "llmproxy"}
    if not stream:
        return json.dumps({**base, "object": "chat.completion", "choices": [{
            "index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}).encode()
    ev = lambda delta, fin=None: b"data: " + json.dumps({**base, "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}).encode() + b"\n\n"
    return (ev({"role": "assistant", "content": ""}) + ev({"content": text}) + ev({}, "stop")
            + b"data: [DONE]\n\n")


DEFAULT_WAKE_TIMEOUT = 60.0      # seconds one start attempt lasts; then the next request may start a new one
WAKER = None                     # a Waker once --wake-host and --wake-cmd are given
SIB = {"stats": None, "ok": False, "stale": False, "checked": 0.0}   # the sibling proxy's stats, pulled in the background


def sibling_poll():
    """Pull the sibling proxy's /stats every 5 s so this dashboard can show both instances. Server-side only:
    the browser never sees a second origin, so an https sibling works from an http dashboard."""
    while True:
        try:
            ctx = None
            if SIB_URL.startswith("https"):
                ctx = ssl.create_default_context(cafile=SIB_CA) if SIB_CA else ssl.create_default_context()
                if not SIB_CA:                      # no CA given: trust nothing, verify nothing (loopback/LAN stats only)
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(urllib.request.Request(SIB_URL.rstrip("/") + "/stats"), timeout=3,
                                        context=ctx) as r:
                SIB["stats"], SIB["ok"], SIB["stale"] = json.loads(r.read()), True, False
                SIB["checked"] = time.time()
        except Exception:
            SIB["stale"] = True                     # keep the last good snapshot, marked stale
        time.sleep(5)


def say(msg):
    print(f"proxy: wake: {msg}", flush=True)


class Attempt:
    """One start attempt, running in the background: `done` is set when /health answered or the timeout passed."""
    def __init__(self):
        self.done, self.ok = threading.Event(), False


class Waker:
    """Starts the PC and the model server when a request finds the model not there.

    ensure() asks the upstream's /health route and returns True when the server answers. If it does not, ensure()
    starts one attempt in the background (when none is running) and returns False at once, so the caller can answer
    503. The attempt runs the wake command (whether or not the PC answers ping: a PC that is on but serves no model
    needs the command too, so it must be safe to repeat) and polls /health until it answers or `timeout` seconds have
    passed. Requests during an attempt only get False: one outage, one command."""
    POLL = 3.0                       # seconds between health checks while waiting

    def __init__(self, host, cmd, timeout=DEFAULT_WAKE_TIMEOUT, health_url=None, poll=None):
        self.host, self.cmd, self.timeout = host, cmd, float(timeout)
        base = UPSTREAM[:-3] if UPSTREAM.endswith("/v1") else UPSTREAM
        self.health_url = health_url or base + "/health"
        self.poll = poll or self.POLL
        self.lock = threading.Lock()
        self.attempt = None          # the Attempt in progress (or the last one)

    def status(self):
        """'up': the server answers (a 404 or 401 means no health route or a locked one: it is there, and it is
        not for the proxy to judge the body, a lazy-loading server reports loaded:false with 200 and loads on the
        next request). 'loading': 503, the server is up and the model is still loading. 'down': no answer, other 5xx."""
        try:
            with urllib.request.urlopen(self.health_url, timeout=3):
                return "up"
        except urllib.error.HTTPError as e:
            return "loading" if e.code == 503 else "up" if e.code < 500 else "down"
        except Exception:
            return "down"

    def send_wake(self, timeout):
        """Run the wake command ({host} in it becomes the shell-quoted host). Returns its exit code, or None when
        it was still running after `timeout` seconds and was killed. A non-zero exit is not an error here: the
        packet may well have gone out (a script that sends it and then trips on a later line), the health check decides."""
        cmd = self.cmd.replace("{host}", shlex.quote(self.host))
        with tempfile.TemporaryFile() as out:       # a file, not a pipe: a command that leaves a helper running cannot block us
            p = subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True)
            try:
                p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()
                say(f"command still running after {timeout:.0f} s: killed")
                return None
            out.seek(0)
            text = out.read().decode(errors="replace").strip()
        say(f"command exited {p.returncode}" + (f": {text[-300:]}" if text else ""))
        return p.returncode

    def ensure(self):
        """True when the model server answers. False when it does not: an attempt to start it is then running
        (started here if none was), and the caller answers 503. Never blocks on the attempt."""
        if self.status() == "up":
            with self.lock:              # the model answers, so a running attempt has done its job, whether or not its own
                a = self.attempt         # poll has noticed yet; left open it would block the restart if the model goes away
                if a is not None and not a.done.is_set():   # again before the next poll
                    a.ok = True
                    a.done.set()
            return True
        with self.lock:
            if self.attempt is None or self.attempt.done.is_set():
                self.attempt = Attempt()
                threading.Thread(target=self._run, args=(self.attempt,), daemon=True).start()
        return False

    def _run(self, a):
        try:
            a.ok = self._wake_and_wait(a) or a.ok
        except Exception as e:           # whatever happens, the next request must be able to start a new attempt
            say(f"attempt failed: {e!r}")
        finally:
            a.done.set()

    def _wake_and_wait(self, a):
        t0 = time.time()
        deadline = t0 + self.timeout
        state = self.status()
        if state == "loading":
            say(f"{self.health_url} says 503: the model is loading, waiting")
        elif state == "down":
            say(f"{self.health_url} does not answer: running the wake command for {self.host}")
            # in its own thread: the command may run long (wait for ssh, load the model); /health says when it is done
            threading.Thread(target=lambda: self.send_wake(max(deadline - time.time(), 0.1)), daemon=True).start()
        last = state
        while state != "up" and not a.done.is_set():     # done: a request has seen the model answer
            if state != last:
                say(f"model server {state} after {time.time() - t0:.0f} s")
                last = state
            if time.time() >= deadline:
                say(f"{self.health_url} still not answering after {self.timeout:.0f} s: giving up")
                return False
            time.sleep(min(self.poll, max(deadline - time.time(), 0)))
            state = self.status()
        say(f"{self.health_url} answers after {time.time() - t0:.0f} s")
        return True


class DualStackServer(ThreadingHTTPServer):
    """Listen on every interface, IPv4 and IPv6 (one dual-stack socket on ::)."""
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class H(BaseHTTPRequestHandler):
    def chunk(self, data):
        self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def route(self):
        route, _, query = self.path.partition("?")
        if route == "/dashboard.css":     # the user css on top of the built-in one, empty if there is none
            name = urllib.parse.parse_qs(query).get("theme", [None])[0]
            body = theme_css(name).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if route in ("/", "/stats"):
            if route == "/stats":          # /stats?window=N: decode curve averaged over >= N tokens (min 10)
                try:
                    window = int(urllib.parse.parse_qs(query).get("window", [MIN_WINDOW])[0])
                except ValueError:
                    window = MIN_WINDOW
                body = json.dumps(snapshot(window)).encode()
            else:
                body = page().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/json" if route == "/stats" else "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)

        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        trigger = command(body) if self.command == "POST" and "chat/completions" in self.path else None
        if trigger:
            try:                           # answered here, never sent upstream, not logged
                req = json.loads(body)
            except ValueError:
                req = {}
            stream = bool(req.get("stream"))
            data = completion(report_all() if trigger.endswith("_all") else report(), req.get("model"), stream)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)

        # model not there? start it in the background and answer 503 now; clients retry (Retry-After)
        if WAKER and self.command not in ("OPTIONS", "HEAD") and route != "/health" and not WAKER.ensure():
            msg = json.dumps({"error": {"type": "model_unavailable", "message":
                              f"{UPSTREAM} is not serving a model; it is being started (up to {WAKER.timeout:.0f} s). "
                              f"Retry shortly."}}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "15")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            return self.wfile.write(msg)

        body = rewrite_alias(body)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in DROP}
        req = urllib.request.Request(upstream_url(self.path), body or None, headers, method=self.command)
        t0 = time.time()
        model = ""
        try:
            model = json.loads(body).get("model", "")
        except Exception:
            pass
        key = next(KEY)
        p_est = prompt_estimate(body) if self.command == "POST" else 0
        if self.command == "POST" and "completion" in self.path:
            PENDING[key] = {"id": key, "path": self.path, "model": model, "t0": t0, "prompt_guess": p_est,
                            "first": None}      # shown as "prefill" on the dashboard until the first token
        try:
            resp = urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            resp = e                      # pass upstream 4xx/5xx through untouched
        except Exception as e:
            PENDING.pop(key, None)
            msg = f"proxy 502: upstream {UPSTREAM} unreachable: {e}".encode()
            self.send_response(502)
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            return self.wfile.write(msg)

        code = getattr(resp, "status", None) or resp.code
        ctype = resp.headers.get("content-type", "")
        self.send_response(code)
        for k, v in resp.headers.items():
            if k.lower() not in DROP:
                self.send_header(k, v)

        if "event-stream" in ctype:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            e = LIVE[key] = {"id": key, "path": self.path, "model": model, "tokens": 0, "start": t0,
                             "t0": t0, "first": None, "last": None, "out": "", "ev": [], "snippets": [],
                             "prompt_guess": p_est}
            PENDING.pop(key, None)          # from here on LIVE carries it (a pending row until its first token)
            events = chars = usage = cum = 0
            tim = None
            try:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    n, txt, u, t = sse(line)
                    tim = tim or t
                    comp, prompt, cached = usage_numbers(u)
                    events, chars = events + n, chars + len(txt)
                    usage = max(usage, comp)                # cumulative in llama.cpp
                    if prompt is not None:
                        e["prompt_tokens"], e["cached"] = prompt, cached or 0
                    e["out"] += txt
                    if n:
                        now = time.time()
                        if e["first"] is None:
                            e["first"] = now
                            e["ev"].append((0.0, 0))        # the decode timeline starts at the first token
                        e["last"] = now
                        cum += event_tokens(txt)
                        e["ev"].append((now - e["first"], cum))
                        capture_snippet(e, now)
                    e["tokens"] = usage or max(events, chars // 4)
                    self.chunk(line)
                self.wfile.write(b"0\r\n\r\n")
                capture_snippet(e, e["last"] or time.time(), final=True)
                e["secs"], e["tok_s"] = decode_stats(e, tim)
                e["ttft_ms"] = round((e["first"] - t0) * 1000) if e["first"] else 0
                e["all_in_tok_s"] = round(e["tokens"] / (time.time() - e["start"]), 1) if e["tokens"] else 0.0
                e["scaled"] = bool(usage)             # the server's own count calibrates the per-event estimate
                if "prompt_tokens" not in e and p_est:
                    e["prompt_tokens"], e["cached"], e["prompt_est"] = p_est, 0, True
                else:
                    e["prompt_est"] = False
                e["new_tokens"], e["prefill_tok_s"], e["effective_tok_s"] = prefill_stats(e.get("prompt_tokens"), e.get("cached"), e["ttft_ms"])
                record({k: v for k, v in e.items() if k not in ("t0", "out", "prompt_guess")} | {"text": e["out"][-120:]})
                dump(body, e, e["out"])
            finally:
                LIVE.pop(key, None)
        else:
            try:
                data = resp.read()
                if ALIAS and code == 200 and self.command == "GET" and urllib.parse.urlparse(self.path).path in (
                        "/v1/models", "/models"):
                    data = add_alias_model(data)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                PENDING.pop(key, None)
            usage_j = j = None
            try:
                j = json.loads(data)
                out = ""
                for c in j.get("choices", []):
                    m = c.get("message") or c
                    out += m.get("content") or m.get("reasoning_content") or m.get("text") or ""
                usage_j = j.get("usage")
                tok = (usage_j or {}).get("completion_tokens") or est(out)
            except Exception:
                out, tok = "", 0
            if code == 200 and "/completion" in self.path:
                _, prompt, cached = usage_numbers(usage_j)
                # The proxy only sees the whole request here, prefill and decode together. Split them with the
                # server's own timings (llama.cpp); without them there is no decode rate, never tokens / total time.
                secs, tok_s, ttft_ms = split_timings(j, tok)
                entry = {"id": key, "path": self.path, "model": model, "tokens": tok, "secs": secs, "start": t0,
                         "tok_s": tok_s, "ttft_ms": ttft_ms,
                         "all_in_tok_s": round(tok / (time.time() - t0), 1) if tok else 0.0,
                         "prompt_tokens": prompt if prompt is not None else (p_est or None),
                         "cached": cached or 0, "prompt_est": prompt is None}
                entry["new_tokens"], entry["prefill_tok_s"], entry["effective_tok_s"] = prefill_stats(
                    entry["prompt_tokens"], entry["cached"], ttft_ms)
                record(entry)
                dump(body, entry, out)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = route


def upstream_url(path):
    """UPSTREAM + path, without a doubled /v1 when the upstream was given as http://host:port/v1."""
    if UPSTREAM.endswith("/v1") and (path == "/v1" or path.startswith("/v1/")):
        return UPSTREAM[:-3] + path
    return UPSTREAM + path


SERVED = {"state": "unknown", "models": [], "checked": 0.0, "last": None}   # what the upstream serves, filled by watch_served()
SERVED_EVERY = 15                                               # seconds between two looks


def served_models(data):
    """The model ids (and llama.cpp/strata 'loaded' status when given) in a /v1/models answer."""
    out = []
    for m in (data or {}).get("data") or []:
        if isinstance(m, dict) and m.get("id"):
            st = m.get("status")
            st = st.get("value") if isinstance(st, dict) else st
            out.append({"id": str(m["id"]), "status": st if isinstance(st, str) else None})
    return out


def check_served(timeout=3.0):
    """Ask the upstream directly (not through the proxy, so it never wakes anything) which models it serves."""
    try:
        with urllib.request.urlopen(upstream_url("/v1/models"), timeout=timeout) as r:
            models = served_models(json.loads(r.read() or b"{}"))
        SERVED.update(state="up" if models else "none", models=models, checked=time.time())
        if models and models[0]["id"] != SERVED["last"]:
            print(f"proxy: upstream serves model {models[0]['id']!r} (use this id in client configs)", flush=True)
            SERVED["last"] = models[0]["id"]
    except Exception:
        SERVED.update(state="down", models=[], checked=time.time())


def real_model_id():
    """The id the upstream serves now (a loaded model first), looked up again when the last look is over 5 s old."""
    if SERVED["state"] != "up" or time.time() - SERVED["checked"] > 5:
        check_served()
    ms = SERVED["models"]
    pick = next((m for m in ms if m["status"] in (None, "loaded")), None) or (ms[0] if ms else None)
    return pick["id"] if pick else None


def rewrite_alias(body):
    """A request body whose "model" is the alias, with the id the upstream really serves; anything else untouched."""
    if not ALIAS or not body:
        return body
    try:
        j = json.loads(body)
    except ValueError:
        return body
    if not isinstance(j, dict) or j.get("model") != ALIAS:
        return body
    real = real_model_id()
    if not real or real == ALIAS:
        return body                       # nothing known to map to: let the upstream answer for itself
    j["model"] = real
    return json.dumps(j).encode()


def add_alias_model(data):
    """A /v1/models answer with the alias listed first, carrying the first model's other fields (context size ...)."""
    try:
        j = json.loads(data)
    except ValueError:
        return data
    items = j.get("data") if isinstance(j, dict) else None
    if not isinstance(items, list) or any(isinstance(m, dict) and m.get("id") == ALIAS for m in items):
        return data
    first = next((m for m in items if isinstance(m, dict)), {})
    j["data"] = [{**first, "id": ALIAS, "object": "model"}] + items
    return json.dumps(j).encode()


def watch_served():
    while True:
        check_served()
        time.sleep(SERVED_EVERY)


def selftest_wake():
    """Wake on demand: flags, the cached settings, health states, one shared attempt, the wake command, and the proxy end to end."""
    global CACHE, UPSTREAM, WAKER, LOGFILE
    import tempfile
    # flags: both spellings, a missing value is left alone, explicit flags win over the cached ones
    assert take_opt(["a", "--wake-host", "h", "b"], "--wake-host") == ("h", ["a", "b"])
    assert take_opt(["--wake-host=h", "b"], "--wake-host") == ("h", ["b"])
    assert take_opt(["a", "--wake-host"], "--wake-host") == (None, ["a", "--wake-host"])
    assert take_css(["--css", "x.css", "u"]) == ("x", ["u"]) and take_css(["u"]) == (None, ["u"])
    assert take_wake(["u", "--wake-host", "1.2.3.4", "--wake-cmd=wake-it", "--wake-timeout", "90", "8181"]) == (
        {"host": "1.2.3.4", "cmd": "wake-it", "timeout": "90"}, ["u", "8181"])
    both = {"host": "h", "cmd": "c"}
    assert wake_settings({}, {}) == {} and wake_settings(both, {}) == both and wake_settings({}, both) == both
    assert wake_settings({"timeout": "90"}, both) == both | {"timeout": "90"}
    assert wake_settings({"host": "h2"}, both) == {"host": "h2", "cmd": "c"}
    for bad in ({"host": "h"}, {"cmd": "c"}, {"timeout": "90"}, both | {"timeout": "soon"}, both | {"timeout": "0"}):
        try:
            wake_settings(bad, {})
        except SystemExit as e:
            assert "wake" in str(e), e
        else:
            raise AssertionError(f"accepted {bad}")

    saved = CACHE, UPSTREAM, WAKER, LOGFILE
    with tempfile.TemporaryDirectory() as tmp:
        CACHE = os.path.join(tmp, "c", "last.json")       # never touch the real cache or the real prompt log
        LOGFILE = os.path.join(tmp, "log.jsonl")
        save_cached("http://u:1", "8181", tmp, both | {"timeout": "90"})
        assert load_cached() == ["http://u:1", "8181", os.path.abspath(tmp)]
        assert load_cached_wake() == both | {"timeout": "90"}
        save_cached("http://u:1", "8181", tmp)
        assert load_cached_wake() == {}
        with open(CACHE, "w") as f:                          # a cache written before the wake flags existed
            json.dump({"upstream": "u", "port": 1, "logdir": "l"}, f)
        assert load_cached() == ["u", "1", "l"] and load_cached_wake() == {}

        class Fake:
            """A stand-in model server: /health answers with the status code in `health`, completions with a fixed reply."""
            def __init__(self, port=0, health=200):
                self.health, outer = health, self

                class Hd(BaseHTTPRequestHandler):
                    def log_message(self, *a):
                        pass

                    def reply(self, code, body):
                        self.send_response(code)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def do_GET(self):
                        self.reply(outer.health, b'{"status":"ok"}')

                    def do_POST(self):
                        self.rfile.read(int(self.headers.get("content-length") or 0))
                        self.reply(200, json.dumps({"choices": [{"message": {"content": "hello"}}],
                                                    "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode())
                self.srv = ThreadingHTTPServer(("127.0.0.1", port), Hd)
                self.port = self.srv.server_address[1]
                threading.Thread(target=self.srv.serve_forever, daemon=True).start()

            def stop(self):
                self.srv.shutdown()
                self.srv.server_close()

        servers = []

        def start(health=200):
            servers.append(Fake(PORT_, health))
            return servers[-1]

        def stop_all():
            while servers:
                servers.pop().stop()

        def later(delay, fn):
            t = threading.Timer(delay, fn)
            t.daemon = True
            t.start()

        probe = Fake()
        PORT_ = probe.port
        probe.stop()
        url = f"http://127.0.0.1:{PORT_}/health"

        class Test(Waker):
            """Counts wake commands instead of running one; on_wake plays the PC booting."""
            def __init__(self, *a, on_wake=None, **k):
                super().__init__(*a, **k)
                self.wakes, self.on_wake = 0, on_wake

            def send_wake(self, timeout):
                self.wakes += 1
                if self.on_wake:
                    self.on_wake()
                return 0

        # health states: an answer is "up" (404/401 = no health route or a locked one), 503 = loading, the rest or silence = down
        w = Waker("127.0.0.1", "true", 5, url)
        assert w.status() == "down"                          # nothing listens yet: connection refused
        s = start()
        for code, want in ((200, "up"), (404, "up"), (401, "up"), (503, "loading"), (500, "down"), (502, "down")):
            s.health = code
            assert w.status() == want, (code, w.status())
        s.health = 200
        w = Test("127.0.0.1", "unused", 5, url, poll=0.05)
        assert w.ensure() and w.wakes == 0                   # healthy: no wake, no waiting
        stop_all()
        assert w.health_url == url and Waker("h", "c", 5, None).health_url.endswith("/health")
        assert Waker("h", "c").timeout == 60.0 and DEFAULT_WAKE_TIMEOUT == 60.0         # one start attempt lasts 60 s unless told otherwise

        # the wake command: {host} is shell-quoted, the exit code is reported (not raised), a hung command is killed
        out = os.path.join(tmp, "woke.txt")
        w = Waker("my pc", f"echo {{host}} >> '{out}'; echo oops >&2; exit 7", 5, url)
        assert w.send_wake(10) == 7 and open(out).read() == "my pc\n"
        t0 = time.time()
        assert Waker("h", "sleep 30", 5, url).send_wake(0.3) is None and time.time() - t0 < 5

        def until(cond, secs=10):
            t_end = time.time() + secs
            while time.time() < t_end and not cond():
                time.sleep(0.02)
            return cond()

        # model down: ensure() answers False AT ONCE (the caller sends a 503), the wake command runs in the background
        # once, and a later request finds the server up
        w = Test("127.0.0.1", "unused", 10, url, poll=0.05, on_wake=lambda: later(0.3, start))
        t0 = time.time()
        assert w.ensure() is False and time.time() - t0 < 0.25, time.time() - t0     # never held while the model starts
        assert until(lambda: w.ensure()) and w.wakes == 1, w.wakes
        stop_all()
        # four requests at once all get False at once and share the one attempt
        w = Test("127.0.0.1", "unused", 10, url, poll=0.05, on_wake=lambda: later(0.5, start))
        results = []
        threads = [threading.Thread(target=lambda: results.append(w.ensure())) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        assert results == [False] * 4, results
        assert until(lambda: w.ensure()) and w.wakes == 1, w.wakes
        stop_all()
        # the model server is down and the PC may well be on (it is also a desktop): the command runs all the same,
        # it is what starts the model. It is run on every outage, not only when the PC is off
        w = Test("127.0.0.1", "unused", 10, url, poll=0.05, on_wake=lambda: later(0.2, start))
        assert not w.ensure() and until(lambda: w.ensure()) and w.wakes == 1
        stop_all()
        # 503 = the model is loading: nothing to start, ensure() says False until the server answers
        s = start(503)
        later(0.3, lambda: setattr(s, "health", 200))
        w = Test("127.0.0.1", "unused", 10, url, poll=0.05)
        assert w.ensure() is False and until(lambda: w.ensure()) and w.wakes == 0, w.wakes
        stop_all()
        # it comes up, is stopped later (unloaded, killed), and the next request starts it again: a new attempt, a new command
        w = Test("127.0.0.1", "unused", 10, url, poll=0.05, on_wake=lambda: later(0.2, start))
        assert not w.ensure() and until(lambda: w.ensure()) and w.wakes == 1
        assert until(lambda: w.attempt.done.is_set())
        stop_all()
        assert not w.ensure() and until(lambda: w.ensure()) and w.wakes == 2, w.wakes
        stop_all()
        # a slow poll must not leave a stale attempt behind: a request that finds the model up closes the attempt, so when
        # the model goes away again at once, the next request starts a new one (this was a flake before: attempt left open)
        w = Test("127.0.0.1", "unused", 60, url, poll=30, on_wake=lambda: later(0.2, start))
        assert not w.ensure() and until(lambda: w.ensure()) and w.wakes == 1
        assert w.attempt.done.is_set() and w.attempt.ok
        stop_all()
        assert not w.ensure() and until(lambda: w.wakes == 2), w.wakes
        assert until(lambda: w.ensure())
        stop_all()
        # a real command that keeps running (it waits for the model to load) must not delay noticing that /health answers
        w = Waker("127.0.0.1", "sleep 3", 10, url, poll=0.05)
        later(0.3, start)
        t0 = time.time()
        assert not w.ensure()
        assert until(lambda: w.attempt.done.is_set(), 2) and w.attempt.ok and time.time() - t0 < 2, time.time() - t0
        stop_all()
        # it never comes up: the attempt ends after the timeout, and only then may a later request start a new one
        w = Test("127.0.0.1", "unused", 0.5, url, poll=0.05)
        assert not w.ensure()
        assert not w.ensure() and not w.ensure()                                      # during the attempt: no second command
        assert until(lambda: w.attempt.done.is_set(), 5) and w.wakes == 1 and not w.attempt.ok, w.wakes
        assert not w.ensure() and until(lambda: w.wakes == 2, 5), w.wakes

        # end to end through the real handler
        class Q(H):
            def log_message(self, *a):
                pass
        UPSTREAM = f"http://127.0.0.1:{PORT_}"
        front = ThreadingHTTPServer(("127.0.0.1", 0), Q)
        threading.Thread(target=front.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{front.server_address[1]}"

        def call(method, path, body=None):
            req = urllib.request.Request(base + path, body, {"Content-Type": "application/json"}, method=method)
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    return r.status, r.read(), r.headers
            except urllib.error.HTTPError as e:
                return e.code, e.read(), e.headers
        chat = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}]}).encode()
        try:
            WAKER = Test("127.0.0.1", "unused", 10, url, poll=0.05, on_wake=lambda: later(0.6, start))
            n = TOTAL["requests"]
            t0 = time.time()
            code, data, hdr = call("POST", "/v1/chat/completions", chat)     # the model is down: a 503 at once, not a wait
            err = json.loads(data)["error"]
            assert code == 503 and hdr["Retry-After"] and err["type"] == "model_unavailable", (code, data)
            assert time.time() - t0 < 1.0 and TOTAL["requests"] == n, (time.time() - t0, TOTAL["requests"], n)
            code, data, _ = call("POST", "/v1/chat/completions", chat)       # still starting: 503 again, no second command
            assert code == 503 and WAKER.wakes <= 1
            assert until(lambda: call("POST", "/v1/chat/completions", chat)[0] == 200)   # the client's retry gets through
            assert WAKER.wakes == 1, WAKER.wakes
            assert list(LOG)[-1]["secs"] < 0.2, list(LOG)[-1]                 # the start is not decode time
            code, data, _ = call("POST", "/v1/chat/completions", chat)       # up: forwarded, no second command
            assert code == 200 and b"hello" in data and WAKER.wakes == 1
            stop_all()                                                       # the model goes away again: next request restarts it
            code, data, _ = call("POST", "/v1/chat/completions", chat)
            assert code == 503 and until(lambda: WAKER.wakes == 2), WAKER.wakes
            assert until(lambda: call("POST", "/v1/chat/completions", chat)[0] == 200)   # its delayed start has happened
            stop_all()
            WAKER = Test("127.0.0.1", "unused", 0.5, url, poll=0.05)
            code, data, hdr = call("POST", "/v1/chat/completions", chat)     # it never comes up: 503 each time
            assert code == 503 and until(lambda: WAKER.attempt.done.is_set(), 5)
            n_wakes = WAKER.wakes
            assert call("GET", "/health")[0] == 502                          # /health shows the truth, it never wakes
            assert call("OPTIONS", "/v1/chat/completions")[0] == 502         # nor does a preflight
            tps = json.dumps({"messages": [{"role": "user", "content": "/tps"}]}).encode()
            assert call("POST", "/v1/chat/completions", tps)[0] == 200       # answered here, never sent upstream
            time.sleep(0.4)                                                  # a wrongly started attempt runs in the background
            assert WAKER.wakes == n_wakes, (WAKER.wakes, n_wakes)
            WAKER = None                                                     # without the flags nothing changes
            assert call("POST", "/v1/chat/completions", chat)[0] == 502
        finally:
            front.shutdown()
            front.server_close()
            stop_all()
            CACHE, UPSTREAM, WAKER, LOGFILE = saved


def selftest_ensure():
    """--serve-default: the config file, the cached config path, and the model alias end to end through the handler."""
    global CACHE, UPSTREAM, WAKER, LOGFILE, ALIAS
    import tempfile
    assert take_flag(["a", "--serve-default", "b"], "--serve-default") == (True, ["a", "b"])
    assert take_flag(["a"], "--serve-default") == (False, ["a"])
    saved = CACHE, UPSTREAM, WAKER, LOGFILE, ALIAS, dict(SERVED)
    with tempfile.TemporaryDirectory() as tmp:
        CACHE, LOGFILE = os.path.join(tmp, "c", "last.json"), os.path.join(tmp, "log.jsonl")

        def conf(text):
            path = os.path.join(tmp, "llmproxy.conf")
            with open(path, "w") as f:
                f.write(text)
            return path

        # the config file: comments, quotes, defaults, and every mistake named
        ok = conf('# the PC\nWAKE_HOST = 10.0.0.2\nWAKE_CMD="bash wake.sh {host}"\nWAKE_TIMEOUT=90\n')
        assert ensure_settings(ok) == ({"host": "10.0.0.2", "cmd": "bash wake.sh {host}", "timeout": "90"}, "default")
        assert ensure_settings(conf("WAKE_HOST=h\nWAKE_CMD=c\nMODEL_ALIAS=main\n"))[1] == "main"
        assert ensure_settings(conf("WAKE_HOST=h\nWAKE_CMD=go {host} {idle_minutes}\n"))[0]["cmd"] == "go {host} 30"   # default 30
        assert ensure_settings(conf("WAKE_HOST=h\nWAKE_CMD=go {idle_minutes}\nIDLE_MINUTES=5\n"))[0]["cmd"] == "go 5"
        assert ensure_settings(conf("WAKE_HOST=h\nWAKE_CMD=go {idle_minutes}\nIDLE_MINUTES=0\n"))[0]["cmd"] == "go 0"
        assert ensure_settings(conf("WAKE_HOST=h\nWAKE_CMD=c\nMODEL_ALIAS=\n"))[1] is None     # empty: alias off
        for bad, word in (("WAKE_HOST=h\n", "WAKE_CMD"), ("WAKE_CMD=c\n", "WAKE_HOST"), ("WAKE_HOST=h\nWAKE_CMD=c\nFOO=1\n", "FOO"),
                          ("WAKE_HOST=h\nWAKE_CMD=c\nnonsense\n", "nonsense"), ("WAKE_HOST=h\nWAKE_CMD=c\nWAKE_TIMEOUT=0\n", "timeout"),
                          ("WAKE_HOST=h\nWAKE_CMD=c\nIDLE_MINUTES=soon\n", "IDLE_MINUTES")):
            try:
                ensure_settings(conf(bad))
            except SystemExit as e:
                assert word in str(e), (bad, e)
            else:
                raise AssertionError(f"accepted {bad!r}")
        try:
            ensure_settings(os.path.join(tmp, "missing.conf"))
        except SystemExit as e:
            assert "cannot read" in str(e), e
        else:
            raise AssertionError("accepted a missing config file")
        # the config path is remembered for a start without parameters; older caches have none
        save_cached("http://u:1", "8181", tmp, {"host": "h", "cmd": "c"}, "/x/llmproxy.conf")
        assert load_cached_ensure() == "/x/llmproxy.conf"
        save_cached("http://u:1", "8181", tmp)
        assert load_cached_ensure() == ""

        seen = []                                          # what the stand-in model server received

        class Hd(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, body):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.reply(json.dumps({"data": [{"id": "/models/q.gguf", "object": "model", "meta": {"n_ctx": 4096}}]}).encode()
                           if self.path == "/v1/models" else b'{"status":"ok"}')

            def do_POST(self):
                seen.append(self.rfile.read(int(self.headers.get("content-length") or 0)))
                self.reply(json.dumps({"choices": [{"message": {"content": "hello"}}],
                                       "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode())
        up = ThreadingHTTPServer(("127.0.0.1", 0), Hd)
        threading.Thread(target=up.serve_forever, daemon=True).start()

        class Q(H):
            def log_message(self, *a):
                pass
        front = ThreadingHTTPServer(("127.0.0.1", 0), Q)
        threading.Thread(target=front.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{front.server_address[1]}"
        UPSTREAM, WAKER = f"http://127.0.0.1:{up.server_address[1]}", None
        SERVED.update(state="unknown", models=[], checked=0.0, last=None)

        def call(method, path, body=None):
            req = urllib.request.Request(base + path, body, {"Content-Type": "application/json"}, method=method)
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()

        def chat(model, **extra):
            return json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}], **extra}).encode()
        try:
            ALIAS = None                                   # without --serve-default nothing is rewritten
            call("POST", "/v1/chat/completions", chat("default"))
            assert json.loads(seen[-1])["model"] == "default"
            assert [m["id"] for m in json.loads(call("GET", "/v1/models")[1])["data"]] == ["/models/q.gguf"]
            ALIAS = "default"
            call("POST", "/v1/chat/completions", chat("default", stream=False, temperature=0.2))
            sent = json.loads(seen[-1])
            assert sent["model"] == "/models/q.gguf" and sent["temperature"] == 0.2 and sent["messages"], sent
            call("POST", "/v1/chat/completions", chat("/models/q.gguf"))        # the real id and other names pass as they are
            assert json.loads(seen[-1])["model"] == "/models/q.gguf"
            call("POST", "/v1/chat/completions", chat("other"))
            assert json.loads(seen[-1])["model"] == "other"
            call("POST", "/v1/chat/completions", b"not json")
            assert seen[-1] == b"not json"
            call("POST", "/v1/chat/completions", json.dumps({"messages": []}).encode())   # no model field: left alone
            assert "model" not in json.loads(seen[-1])
            models = json.loads(call("GET", "/v1/models")[1])["data"]           # the alias first, with the model's own fields
            assert [m["id"] for m in models] == ["default", "/models/q.gguf"] and models[0]["meta"] == {"n_ctx": 4096}, models
            # a server that lists the alias itself is not listed twice; no known model: the request goes through unchanged
            assert add_alias_model(json.dumps({"data": [{"id": "default"}]}).encode()) == json.dumps({"data": [{"id": "default"}]}).encode()
            assert [m["id"] for m in json.loads(add_alias_model(b'{"data": []}'))["data"]] == ["default"]
            SERVED.update(state="down", models=[], checked=time.time())
            up.shutdown()
            up.server_close()
            assert rewrite_alias(chat("default")) == chat("default")
        finally:
            front.shutdown()
            front.server_close()
            CACHE, UPSTREAM, WAKER, LOGFILE, ALIAS, served = saved
            SERVED.clear()
            SERVED.update(served)


def selftest():
    sample = {"first": 100.0, "out": "Hello", "snippets": []}
    capture_snippet(sample, 100.0)
    sample["out"] += " there, this is a complete response."
    capture_snippet(sample, 102.0, final=True)
    assert sample["snippets"] == [(2.0, "Hello there, this is a complete response.")], sample["snippets"]
    assert prefill_stats(485, 484, 117) == (1, None, 4145), prefill_stats(485, 484, 117)      # cache hit: no prefill rate
    assert prefill_stats(16720, 4947, 18875) == (11773, 624, 886), prefill_stats(16720, 4947, 18875)
    assert prefill_stats(40, 0, 280) == (40, None, 143)                                         # tiny prompt: overhead only
    assert prefill_stats(None, None, 0) == (0, None, None)
    # non-streaming: decode speed from the server's timings, never tokens / whole request time
    assert split_timings({"timings": {"prompt_ms": 2000.4, "predicted_ms": 4000, "predicted_n": 200}}, 200) == (4.0, 50.0, 2000)
    assert split_timings({"choices": []}, 200) == (0.0, None, 0)
    assert split_timings(None, 0) == (0.0, None, 0)
    saved = dict(TOTAL)
    record({"path": "/completion", "model": "m", "tokens": 500, "secs": 0.0, "tok_s": None, "ttft_ms": 0})
    assert TOTAL["secs"] == saved["secs"] and TOTAL["dec_tokens"] == saved["dec_tokens"], TOTAL   # untimed: not in the average
    assert TOTAL["peak"] == saved["peak"]
    LOG.pop(); TOTAL.update(saved)
    ev = ch = us = 0
    for line in (b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n',
                 b'data: {"choices":[{"delta":{"reasoning_content":" think"}}]}\n',
                 b'data: [DONE]\n',
                 b'data: {"usage":{"completion_tokens":2}}\n',
                 b'data: {"usage":{"completion_tokens":1}}\n'):
        n, txt, u, _ = sse(line)
        ev, ch, us = ev + n, ch + len(txt), max(us, usage_numbers(u)[0])
    assert (ev, ch, us) == (2, 11, 2), (ev, ch, us)
    n, txt, u, _ = sse(b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n')
    assert (n, txt, u) == (1, "Hello", None)
    # usage on the final chunk, next to an empty delta (Strata, llama.cpp): prompt, completion and cached tokens
    n, txt, u, _ = sse(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":24,'
                    b'"completion_tokens":38,"prompt_tokens_details":{"cached_tokens":10}}}\n')
    assert (n, txt, usage_numbers(u)) == (0, "", (38, 24, 10)), (n, txt, u)
    assert usage_numbers(None) == (0, None, None)
    # prefill: only the tokens that were really read count, over the time to the first token
    assert prefill_stats(1000, 0, 500) == (1000, 2000, 2000)
    assert prefill_stats(1000, 900, 500) == (100, None, 2000)          # 100 new tokens: below MIN_PREFILL_NEW
    assert prefill_stats(50, 50, 500) == (0, None, 100) and prefill_stats(None, None, 500) == (0, None, None)
    assert prompt_estimate(json.dumps({"messages": [{"role": "user", "content": "x" * 400}]})) == 100
    assert prompt_estimate(b"not json") == 0
    # decode curve: 40 tokens at a steady 20 tok/s -> every point 20, windows of >= 10 tokens
    steady = [(i / 20, i) for i in range(41)]
    pts = curve(steady, 1.0, 10)
    assert pts and pts[0][0] == 10 and all(abs(v - 20) < 0.2 and abs(m - 20) < 0.2 for _, v, m, _t in pts), pts[:3]
    assert curve(steady[:9], 1.0, 10) == []                       # under 10 tokens: no point yet
    assert curve(steady, 1.0, 1)[0][0] == 10                      # the window never drops below 10
    burst = [(0.0, 0)] + [(0.5, k) for k in range(1, 7)] + [(1.0, k) for k in range(7, 13)]
    assert all(v >= 10 for _, v, _m, _t in curve(burst, 1.0, 10)), curve(burst, 1.0, 10)   # a burst spreads over its window
    assert len(curve([(i / 50, i) for i in range(2001)], 1.0, 10)) <= 201
    ramp = [(i * i / 200, i) for i in range(1, 80)]                 # a slowing request: the average lags above the raw rate
    rp = curve(ramp, 1.0, 10)
    assert len(rp) > MA_PERIOD and rp[-1][2] > rp[-1][1] and rp[0][2] == rp[0][1], rp[:2]
    one = [(i * 0.05, i) for i in range(30)] + [(1.5 + i * 0.5, 30 + i) for i in range(1, 30)]   # fast, then slow
    op = curve(one, 1.0, 10)
    assert abs(op[-1][2] - sum(p[1] for p in op[-MA_PERIOD:]) / MA_PERIOD) < 0.15, op[-1]   # mean of the last 20 samples
    assert curve(steady, 2.0, 10)[0][0] == 10 and abs(curve(steady, 2.0, 10)[0][1] - 40) < 0.5   # usage calibration
    LIVE[99] = {"id": 99, "path": "/v1/chat/completions", "model": "m", "tokens": 12, "t0": time.time() - 3,
                "start": time.time() - 3, "first": time.time() - 1, "last": time.time(), "out": "secret",
                "ev": [(i / 12, i) for i in range(13)], "prompt_guess": 5}
    PENDING[98] = {"id": 98, "path": "/v1/chat/completions", "model": "m", "t0": time.time() - 2,
                   "prompt_guess": 7, "first": None}
    snap = snapshot(25)
    assert snap["window"] == 25 and snapshot(3)["window"] == 10
    assert snap["pending"][0]["prompt_guess"] == 7 and snap["live"][0]["id"] == 99
    assert snap["decode"][-1]["text"] == "secret"
    assert "out" not in snap["live"][0] and "ev" not in snap["live"][0], snap["live"][0].keys()
    assert snap["decode"][-1]["live"] and snap["decode"][-1]["points"] == []      # 12 tokens: under a 25-token window
    json.dumps(snap)
    finished = {k: v for k, v in LIVE[99].items() if k not in ("t0", "out", "prompt_guess")} | {"text": LIVE[99]["out"][-120:]}
    finished.update(secs=1, tok_s=12)
    totals_before = TOTAL.copy()
    record(finished)
    LIVE.pop(99), PENDING.pop(98)
    assert snapshot()["decode"][-1]["text"] == "secret" and "text" not in snapshot()["last"][0]
    LOG.clear(); TOTAL.update(totals_before)
    saved_sib = globals().get("SIB_URL")
    globals()["SIB_URL"] = "http://127.0.0.1:9"
    SIB["stats"] = {"uptime_s": 5, "total_requests": 1, "total_tokens": 10, "avg_tok_s": 20.0,
                    "served": {"state": "up", "models": [{"id": "q"}]}}
    snap_sib = snapshot()
    assert snap_sib["sibling"]["url"] == "http://127.0.0.1:9" and snap_sib["sibling"]["uptime_s"] == 5
    globals()["SIB_URL"] = saved_sib
    assert "sibling" not in snapshot()
    assert "<canvas" in page() and "/stats?window=" in page()
    import re, shutil, subprocess, tempfile            # the dashboard script must parse and run (checked when node is installed)
    node = shutil.which("node")
    if node:
        harness = """\
globalThis.setTimeout=()=>{};globalThis.devicePixelRatio=1;globalThis.location={host:"x"};globalThis.setInterval=()=>{};
globalThis.localStorage={getItem:()=>null,setItem(){}};globalThis.sessionStorage={getItem:()=>null,setItem(){},removeItem(){}};globalThis.addEventListener=()=>{};
globalThis.fetch=()=>{const o={then:()=>o,catch:()=>o,finally:()=>o};return o};
globalThis.getComputedStyle=()=>({getPropertyValue:()=>"#fff"});
globalThis.calls=[];globalThis.texts=[];
const stubctx=()=>new Proxy({},{get:(t,k)=>(...a)=>{calls.push(k);if(k==="fillText")texts.push(a[0]);return 0},set:()=>true});
const stubel=()=>({style:{setProperty(k,v){this[k]=v}},setAttribute(k,v){this[k]=v},dataset:{},classList:{toggle(){},add(){}},textContent:"",innerHTML:"",
                   getContext:stubctx,getBoundingClientRect:()=>({left:0,width:420,height:230}),offsetWidth:100,offsetHeight:20,clientWidth:420,appendChild(){},animate:()=>({}),remove(){}});
const stubels={};globalThis.document={documentElement:{},getElementById:id=>stubels[id]||(stubels[id]=stubel()),
                querySelectorAll:()=>[],createElement:()=>stubel(),addEventListener(){}};
"""
        demo = {"requests": 2, "tokens": 300, "avg_tok_s": 30.0, "window": 10, "uptime_s": 100,
                "served": {"state": "up", "checked": 1700000000, "models": [{"id": "qwen-x", "status": "loaded"}]},
                "ensure": {"wake": True, "host": "1.2.3.4", "alias": "default"},
                "total_requests": 2, "total_tokens": 300, "peak_request_tok_s": 40.0, "peak_rolling_tok_s": 600.0,
                "pending": [], "live": [], "last": [],
                "decode": [{"id": 1, "live": False, "start": 1700000000, "model": "m", "tokens": 20,
                            "points": [[5, 600.0, 30.0], [10, 500.0, 32.0], [20, 400.0, 34.0]]},
                           {"id": 2, "live": True, "start": 1700000001, "model": "m", "tokens": 12,
                            "points": [[10, 200.0, 25.0]]}],
                "prefill": [{"id": 1, "start": 1700000000, "prompt_tokens": 9000, "cached": 0, "new_tokens": 9000,
                             "ttft_ms": 900, "prefill_tok_s": 10000, "prompt_est": False, "model": "m"}]}
        check = """\
setSplit(75);
if($("charts").style["--left"]!=="75fr"||$("charts").style["--right"]!=="25fr")throw new Error("split must resize both charts");
setSplit(100);if(split!==80)throw new Error("split must keep both charts visible");
$("splitter").onkeydown({key:"ArrowLeft",preventDefault(){}});if(split!==75)throw new Error("keyboard resize failed");
$("splitter").setPointerCapture=()=>{};$("splitter").hasPointerCapture=()=>true;
$("splitter").onpointerdown({pointerId:1,preventDefault(){}});
$("splitter").onpointermove({pointerId:1,clientX:252});
if(Math.abs(split-60)>0.01)throw new Error("drag resize failed");
const sample=DEMO;
render(sample);if($("mtext").textContent!=="serving qwen-x")throw new Error("served model chip: "+$("mtext").textContent);
if($("served").dataset.id!=="qwen-x")throw new Error("copy id");
render(DEMO);if($("alias").style.display==="none"||$("alias").textContent!=="wake default \u2192 qwen-x")throw new Error("alias chip: "+$("alias").textContent);
render({...DEMO,ensure:{wake:false,alias:null}});if($("alias").style.display!=="none")throw new Error("alias chip must hide without wake/alias");
render({...DEMO,sibling:{url:"https://x:8443",ok:true,uptime_s:50,total_requests:1,total_tokens:10,avg_tok_s:20,served:{state:"up",models:[{id:"q",status:"loaded"}]}}});
if(!/sibling instance/.test($("sibhead").textContent))throw new Error("sibling panel head");
render(DEMO);if($("sibsec").style.display!=="none")throw new Error("sibling panel must hide without a sibling");
render(DEMO);
render({...sample,served:{state:"down",models:[],checked:0,last:"qwen-x"}});if($("mtext").textContent!=="upstream down, last served qwen-x")throw new Error("down chip: "+$("mtext").textContent);
if($("served").dataset.id!=="qwen-x")throw new Error("copy id while down");
render(sample);$("clear").onclick();
let filtered=displayed(sample);
if(filtered.decode.length||filtered.prefill.length||filtered.last!==sample.last||filtered.live!==sample.live||filtered.total_requests!==sample.total_requests)throw new Error("clear must only hide graphs");
const newer={...sample,decode:[{id:3,points:[]}],prefill:[{id:3}]};
filtered=displayed(newer);
if(filtered.decode.length!==1||filtered.prefill.length!==1)throw new Error("new graph data must appear after clear");
displayed({...sample,started_at:123});
if(clearAt!==null)throw new Error("restart must reset clear cutoff");
const m=decodeModel(DEMO);
if(m.ymax!==34)throw new Error("left scale must follow the moving average, not the raw spikes: "+m.ymax);
if(m.ymax2!==10000)throw new Error("prefill must keep its own right scale: "+m.ymax2);
dchart.draw(m,null);
if(!calls.includes("fillRect"))throw new Error("no prefill bar drawn");
const noisy=JSON.parse(JSON.stringify(DEMO));
noisy.started_at=1;noisy.decode=[{id:5,first:1,snippets:[[0,"first"],[10,"second"]],points:[]}];
updateTicker(noisy);updateTicker(noisy);
if(tickerHistory.length!==2||tickerText!=="second")throw new Error("ticker must deduplicate and show newest first");
noisy.decode[0].snippets.push([20,"third"],[30,"fourth"]);updateTicker(noisy);
if(tickerHistory.length!==3||tickerNext!==2)throw new Error("ticker must keep three messages and show the newest next");
scrollTicker();if(tickerText!=="fourth"||tickerNext!==1)throw new Error("ticker must show newest, then rotate backwards");
scrollTicker();if(tickerText!=="third")throw new Error("ticker must rotate through its buffer");
if(!$("ticker").remove)throw new Error("the ticker swaps its whole text node, it must not animate letters");
const hm=decodeModel(DEMO);
let bar=null;for(let y=18;y<206;y+=2){const h=hm.hit(60,y,420,230);if(h&&/right scale/.test(h.html)){bar=h;break}}
const line=hm.hit(128,79,420,230);
if(!bar||!bar.html.includes("right scale"))throw new Error("prefill bar hover: "+JSON.stringify(bar));
if(!line||!line.html.includes("left scale"))throw new Error("decode line hover: "+JSON.stringify(line));
const lin=yscale(900,0,100,true),lg=yscale(5000,0,100,true);
if(lin.log||lg.log!==true)throw new Error("log scale only above "+LOG_ABOVE+" tok/s");
if(lg.ticks.join()!=="1,10,100,1000,10000"||lg.Y(1)!==100||lg.Y(10000)!==0||lg.Y(0)!==100||Math.abs(lg.Y(100)-50)>1e-9)
  throw new Error("log scale geometry: "+lg.ticks+" "+lg.Y(100));
if(yscale(5000,0,100,false).log)throw new Error("prefill chart stays linear");
if(yscale(34,0,100,false).ticks.join()!=="0,20,40,60")throw new Error("linear ticks must be round: "+yscale(34,0,100,false).ticks);
const xt=decodeModel(DEMO).xticks;
if(xt.length!==3||xt[0]!==0||xt[2]!==1)throw new Error("x labels must name real requests, not guesses: "+xt);
texts.length=0;dchart.draw(decodeModel(DEMO),null);
const avg=texts.filter(t=>/^avg (high|low) /.test(t));
if(avg.length!==2)throw new Error("exactly one high and one low for the moving average: "+avg);
const wide={...DEMO,live:[],pending:[],last:[{start:1700000000,path:"/v1/chat/completions",model:"m",
  prompt_tokens:1796,cached:0,prefill_tok_s:2694,ttft_ms:665,tokens:302,tok_s:10,effective_tok_s:1796}]};
render(wide);
const row=$("rows").innerHTML;
if(!/2,694<span class='sub2'[^>]*> . 1,796 eff\\./.test(row))throw new Error("effective rate must stay on one line: "+row);
if(/<br/.test(row))throw new Error("a request must be one row, not two: "+row);
"""
        with tempfile.NamedTemporaryFile("w", suffix=".js") as f:
            f.write(harness + re.search(r"<script>(.*)</script>", page(), re.S).group(1)
                    + check.replace("DEMO", json.dumps(demo)))
            f.flush()
            r = subprocess.run([node, f.name], capture_output=True, text=True)
            assert r.returncode == 0, (r.stdout + r.stderr)[:600]
    for content in ("/tps", "  %TPS\n", ";tps", "please ::tps now", [{"type": "text", "text": "/tokens"}]):
        body = json.dumps({"messages": [{"role": "user", "content": "hi"},
                                        {"role": "user", "content": content}]})
        assert command(body), content
    assert command(json.dumps({"messages": [{"role": "user", "content": "%tps_all"}]})) == "%tps_all"
    record({"path": "/v1/chat/completions", "model": "m", "tokens": 10, "secs": 2.0, "tok_s": 5.0, "ttft_ms": 1})
    assert "5.0 tok/s average" in report_all() and "%tps_all" in report()
    assert not command(json.dumps({"messages": [{"role": "user", "content": "what is tps?"}]}))
    assert not command(json.dumps({"messages": [{"role": "user", "content": "%tps"},
                                                {"role": "tool", "content": "x"}]}))
    assert not command(b"not json")
    assert json.loads(completion("x", "m", False))["choices"][0]["message"]["content"] == "x"
    assert completion("x", "m", True).endswith(b"data: [DONE]\n\n")
    assert load_cached is not None and DEFAULTS[1] == "8787"
    global UPSTREAM
    saved, UPSTREAM = UPSTREAM, "http://h:1/v1"
    assert upstream_url("/v1/chat/completions") == "http://h:1/v1/chat/completions"
    assert upstream_url("/chat/completions") == "http://h:1/v1/chat/completions"
    UPSTREAM = "http://h:1"
    assert upstream_url("/v1/models") == "http://h:1/v1/models"
    UPSTREAM = saved
    assert served_models({"data": [{"id": "q", "status": {"value": "loaded"}}, {"id": "r"}, {"x": 1}]}) == \
        [{"id": "q", "status": "loaded"}, {"id": "r", "status": None}]
    assert served_models(None) == [] and served_models({"data": None}) == []
    UPSTREAM = "http://127.0.0.1:9"                     # nothing listens on the discard port: down
    check_served(1.0)
    assert SERVED["state"] == "down" and SERVED["models"] == [] and snapshot()["served"]["state"] == "down"
    assert set(snapshot()["ensure"]) == {"wake", "host", "alias"}          # the dashboard reads wake/alias state from /stats
    assert SERVED["last"] is None                       # nothing seen yet; a later outage keeps the last id seen
    UPSTREAM = saved
    assert take_ssl(["u", "--ssl-cert=c.pem", "--ssl-key", "k.pem", "8181"]) == (
        {"cert": "c.pem", "key": "k.pem"}, ["u", "8181"])
    assert take_ssl(["u", "8181"]) == ({}, ["u", "8181"])
    selftest_wake()
    selftest_ensure()
    selftest_stats()
    print("selftest ok")


def selftest_stats():
    """Decode speed: tool-call deltas count as decode tokens, and the engine's timings win over the arrival span."""
    n, txt, u, tim = sse(b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"b","arguments":"hi"}}]}}]}')
    assert n == 1 and txt == "bhi" and u is None and tim is None        # tool deltas are decode tokens
    n, txt, u, tim = sse(b'data: {"usage":{"completion_tokens":5},"timings":{"predicted_n":5,"predicted_ms":40}}')
    assert u == {"completion_tokens": 5} and tim == {"predicted_n": 5, "predicted_ms": 40}
    e = {"tokens": 1855, "first": 1.0, "last": 1.0625}                 # text-only span, usage counted tool tokens
    assert decode_stats(e, None) == (0.0625, 29680.0)                   # the old bug: absurd rates from text-only spans
    assert decode_stats(e, {"predicted_n": 64, "predicted_ms": 500.0}) == (0.5, 128.0)   # ...fixed by timings


if __name__ == "__main__":
    if SELFTEST:
        raise SystemExit(selftest())
    save_cached(UPSTREAM, PORT, LOGDIR, WAKE, ENSURE_CONF)
    if FROM_CACHE:
        print(f"proxy: no parameters given, reusing the last ones from {CACHE}")
    if WAKE:
        WAKER = Waker(WAKE["host"], WAKE["cmd"], WAKE.get("timeout", DEFAULT_WAKE_TIMEOUT))
        print(f"proxy: wake on demand: when a request finds {WAKER.health_url} not answering, answer 503 and run "
              f"{WAKE['cmd']!r} for {WAKE['host']} in the background (an attempt lasts up to {WAKER.timeout:.0f} s)")
    else:
        print("proxy: wake on demand: off (needs --serve-default)")
    if ALIAS:
        print(f"proxy: model alias: requests for model {ALIAS!r} go to the id the upstream serves; "
              f"{ALIAS!r} is listed in /v1/models")
    print(f"proxy on :{PORT} -> {UPSTREAM}, dashboard {'https' if SSL_FLAGS else 'http'}://localhost:{PORT}/, "
          f"log {LOGFILE}")
    threading.Thread(target=watch_served, daemon=True).start()
    if SIB_URL:
        threading.Thread(target=sibling_poll, daemon=True).start()
        print(f"proxy: sibling {SIB_URL}: pulling its /stats every 5 s into this dashboard"
              + (" (unverified TLS; --sibling-ca FILE to verify)" if SIB_URL.startswith("https") and not SIB_CA else ""))
    try:
        srv = DualStackServer(("::", PORT), H)
    except OSError:                       # no IPv6 on this host: plain IPv4 on all interfaces
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    if SSL_FLAGS:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(SSL_FLAGS["cert"], SSL_FLAGS["key"])
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        print(f"proxy: HTTPS with {SSL_FLAGS['cert']} (clients need to trust it)")
    srv.serve_forever()
