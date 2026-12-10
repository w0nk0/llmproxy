# Run llmproxy as a user service

Run these commands on the machine hosting llmproxy. The proxy listens on port 8181 and forwards to the model server on port 8080.

Enable lingering once so the user service can keep running after you disconnect from SSH:

```bash
loginctl enable-linger "$(id -un)"
```

Start the proxy:

```bash
systemd-run --user --unit=llmproxy-relaunch \
  --working-directory="$HOME/projects/LLMproxy" \
  --property="StandardOutput=append:$HOME/projects/LLMproxy/llmproxy.out" \
  --property="StandardError=append:$HOME/projects/LLMproxy/llmproxy.out" \
  /usr/bin/python3 -u llmproxy.py http://127.0.0.1:8080 8181
```

The command fails if the service is already running. Check it with:

```bash
systemctl --user status llmproxy-relaunch
curl -fsS http://127.0.0.1:8181/v1/models
```

To start the model's PC on demand and always have a model served (here: the proxy on the MiniPC, the model on
Nobara), use `--serve-default` with a config file (copy `llmproxy.conf.example` to `~/.config/llmproxy/llmproxy.conf`).
Point the upstream at the model's PC. This is the command the MiniPC runs:

```bash
systemd-run --user --unit=llmproxy-relaunch \
  --working-directory="$HOME/projects/LLMproxy" \
  --property="StandardOutput=append:$HOME/projects/LLMproxy/llmproxy.out" \
  --property="StandardError=append:$HOME/projects/LLMproxy/llmproxy.out" \
  /usr/bin/python3 -u llmproxy.py http://192.168.0.175:8080 8181 \
  --serve-default --config "$HOME/.config/llmproxy/llmproxy.conf"
```

`WAKE_CMD` in that file runs `wake-and-serve.sh`, which reads everything about the PC from its own config file
(`~/.config/llmproxy/nobara.conf`, format in `wake.conf.example`): which PC (`HOST`), its MAC for the magic packet,
the ssh user, and what to run there (`SERVE_CMD`, `SERVE_ARGS`, e.g. `strata-launch run-default` and
`--port 8080 --host 0.0.0.0 --no-ask --idle-minutes {idle_minutes}`). Keep both files outside the repo: they hold
your addresses. The proxy's upstream URL must match the port and bind address in `SERVE_ARGS`.
`bash wake-and-serve.sh --dry-run CONF` shows what it would do. `llmproxy.out` shows each attempt (`proxy: wake: ...`).
Clients use model `default`; the proxy rewrites it to the id the upstream serves.

Stop it with:

```bash
~/projects/LLMproxy/stop-proxy.sh
```

This is a transient service: it survives SSH logout but does not automatically start after a reboot. Run the start command again after a reboot. The model server must separately be running on port 8080.
