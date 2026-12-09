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

To start the model's PC on demand (here: the proxy on the MiniPC, the model on Nobara), add the wake flags and
point the upstream at that PC. Use absolute paths; the command is run by a shell:

```bash
systemd-run --user --unit=llmproxy-relaunch \
  --working-directory="$HOME/projects/LLMproxy" \
  --property="StandardOutput=append:$HOME/projects/LLMproxy/llmproxy.out" \
  --property="StandardError=append:$HOME/projects/LLMproxy/llmproxy.out" \
  /usr/bin/python3 -u llmproxy.py http://192.168.0.175:8080 8181 \
  --wake-host 192.168.0.175 --wake-cmd "bash $HOME/wake-nobara-and-serve.sh {host}"
```

`~/wake-nobara-and-serve.sh` (MiniPC, not in this repo) sends the magic packet, waits for ssh, then runs
`strata-launch run-default --port 8080 --host 0.0.0.0 --no-ask` on Nobara, which starts the default model unless it is
already running. A plain `bash $HOME/wake-nobara.sh` only wakes the PC: Nobara does not start a model by itself.
`llmproxy.out` shows each attempt (`proxy: wake: ...`). Not started on any host yet.

Stop it with:

```bash
~/projects/LLMproxy/stop-proxy.sh
```

This is a transient service: it survives SSH logout but does not automatically start after a reboot. Run the start command again after a reboot. The model server must separately be running on port 8080.
