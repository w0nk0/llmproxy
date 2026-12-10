# Wake chain: MiniPC llmproxy -> Nobara LLM
<!-- setup | use: how a request to the MiniPC proxy wakes Nobara and starts the LLM (ISTA, images, 164000 ctx) | path: Nobara ~/Strata/launch/bin/llmproxy-serve.sh, MiniPC ~/.config/llmproxy/ | updated: 2026-12-10 -->

Send requests to `http://minipc.local:8181/v1` with model `default`. If no model is being served, the proxy answers
503 and starts one; retry until it succeeds (16 s in the test with Nobara already on).

## The chain

| # | Where | File | Does |
|---|-------|------|------|
| 1 | MiniPC | `~/projects/LLMproxy/llmproxy.py --serve-default` (:8181) | sees no model on `192.168.0.175:8080` |
| 2 | MiniPC | `~/.config/llmproxy/llmproxy.conf` (`WAKE_CMD`) | runs `wake-and-serve.sh` |
| 3 | MiniPC | `~/projects/LLMproxy/wake-and-serve.sh` + `~/.config/llmproxy/nobara.conf` | Wake-on-LAN, ssh to Nobara, runs `SERVE_CMD` |
| 4 | Nobara | **`/home/nico/Strata/launch/bin/llmproxy-serve.sh`** | `strata-launch run-default` with the settings below |

## What gets served

Qwen4-35B ISTA, images on, 164000 context, `0.0.0.0:8080`, unloads from the GPU after 30 idle minutes.

**Change the settings in `llmproxy-serve.sh`** (step 4). The idle minutes come from `IDLE_MINUTES` in `llmproxy.conf`.

- A server that is already running is left alone, whatever its settings. To apply new ones:
  `strata-launch stop 8080`, then send a request.
- Which model: the one whose saved profile has model id `default` (currently `qwen4-ista-iq3-xxs`).
- Images need the Qwen4 mmproj (width 2048). The Qwen3.8 one fails with "bad embeddings file".

## Check it

```sh
# MiniPC: show what would run
bash ~/projects/LLMproxy/wake-and-serve.sh --dry-run ~/.config/llmproxy/nobara.conf
# MiniPC: run it (does nothing if the model is already up)
bash ~/projects/LLMproxy/wake-and-serve.sh ~/.config/llmproxy/nobara.conf 192.168.0.175 30
# anywhere: what is served
curl http://192.168.0.175:8080/health      # model, max_context 164000, images true
curl http://minipc.local:8181/v1/models    # lists "default"
```

Logs: MiniPC proxy output (`llmproxy.out` or `nohup.out` in `~/projects/LLMproxy`, depending on how it was started); Nobara `~/Strata/launch/logs/qwen4-ista-iq3-xxs-8080.log`.

## Status (2026-12-10)

- Tested: model stopped, image request to the proxy, model started, correct answer.
- Not tested: waking Nobara from powered off or suspend; unload and reload after 30 idle minutes.
- The proxy does not start by itself: it was running as a hand-started process (`~/projects/LLMproxy/llm-serve-default.sh`)
  and the `llmproxy-relaunch` unit had been killed.

Rollback: restore `~/.config/llmproxy/nobara.conf.bak-20261210` on the MiniPC.
Reinstall: the script is in the `~/Strata/launch` repo (`~/SETUP/reinstall/strata-launch.sh`); the MiniPC config copies
are in `~/SETUP/llmproxy-wake/` there.
