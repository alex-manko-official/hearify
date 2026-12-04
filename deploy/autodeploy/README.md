# Auto-deploy on the Coolify box

Coolify cannot watch a repository by itself (no polling support in this build), and
the laptop has no public URL that GitHub could reach: it lives behind NAT, only on
LAN and Tailscale, with no Traefik route and no public DNS name. So a push needs
something *inside* the machine to notice it.

That something is a systemd timer running `poll.py` every minute.

```
git push main
      │
      ▼
git ls-remote  ──►  poll.py (systemd timer, 60 s)
      │                    │ compares main against /opt/hearify-autodeploy/state.json
      ▼                    ▼
                  Coolify API /api/v1/deploy
                           │
                           ▼
                  railpack build → new container
```

The commit is read with `git ls-remote`, not the REST API: at one call a minute the
anonymous GitHub API limit (60/hour) is hit exactly, and an earlier version went
silent for the rest of the hour with `403: rate limit exceeded`.

Typical latency is under a minute. This is a deliberate trade: no inbound port is
opened, and the Coolify panel stays unreachable from the internet.

## What is installed on the box

| Path | Purpose |
|---|---|
| `/opt/hearify-autodeploy/poll.py` | The watcher |
| `/opt/hearify-autodeploy/token` | Coolify API token, mode 600, never logged |
| `/opt/hearify-autodeploy/coolify-ip` | Container IP, since host port 8000 serves the bot's proxy |
| `/opt/hearify-autodeploy/state.json` | `{sha, attempts, status}` of the last deployed commit |
| `/etc/systemd/system/hearify-autodeploy.{service,timer}` | The schedule |

The box needs `python3` and `git` on `PATH`: the watcher shells out to
`git ls-remote`.

WSL keeps itself alive through the existing `PaasWslKeepalive` Windows task, and
`/etc/wsl.conf` sets `systemd=true`, so the timer survives reboots.

## Why the script looks the way it does

An earlier watcher updated its state only after a *successful* build. One commit
that could not compile was retried every minute for two hours, producing 20+ failed
deployments. Three properties prevent that class of bug, and each has been verified:

1. **The attempt is recorded before the build finishes.** A crash or a kill cannot
   cause a duplicate on the next tick.
2. **At most `MAX_ATTEMPTS` (3) tries per commit.** After that the watcher gives up
   and says so in the journal; a fix or a manual deploy is then required.
3. **A running deployment blocks new ones.** No queue pile-up.

`git ls-remote` gets its own budget: 45 s and one retry, both larger than the 20 s
the Coolify calls use. A hand-run `ls-remote` takes 0.5 s, but from the systemd unit
it timed out twice in one evening — a flaky TLS handshake to GitHub costs a whole
minute if the tick is thrown away.

The script also waits for the build result, so `journalctl` reports whether a push
actually shipped instead of only "queued".

## Operating it

```bash
systemctl status hearify-autodeploy.timer
systemctl list-timers hearify-autodeploy.timer
systemctl start hearify-autodeploy.service      # run once now
journalctl -u hearify-autodeploy.service -n 30 -o cat
```

To force a redeploy without a code change, either push an empty commit:

```bash
git commit --allow-empty -m "chore: redeploy"
git push
```

or delete `state.json` and run the service once.

To stop auto-deploy:

```bash
systemctl disable --now hearify-autodeploy.timer
```

## Recovery

If the Coolify container is recreated with a new IP, update `coolify-ip`:

```bash
docker inspect coolify --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' \
  > /opt/hearify-autodeploy/coolify-ip
```

If the API token is revoked, insert a new row into `personal_access_tokens`
(`tokenable_type = 'App\Models\User'`, `name = 'autodeploy-poller'`, `team_id = '0'`,
abilities `["*"]`) and write `<id>|<plaintext>` into the `token` file. The
`tokenable_type` matters: Coolify looks the token up through that relation, so a row
with a different type authenticates as nobody.

## Install from scratch

```bash
sudo install -d -m 755 /opt/hearify-autodeploy
sudo install -m 755 deploy/autodeploy/poll.py /opt/hearify-autodeploy/poll.py
sudo sh -c "echo '<id>|<token>' > /opt/hearify-autodeploy/token"
sudo chmod 600 /opt/hearify-autodeploy/token
sudo sh -c "docker inspect coolify --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' > /opt/hearify-autodeploy/coolify-ip"
sudo systemctl enable --now hearify-autodeploy.timer
```
