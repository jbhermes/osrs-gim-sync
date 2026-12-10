# GIM Sync server (self-hosted)

A single-file Python receiver that collects your group's RuneLite uploads and
serves a dashboard. No database, no build step, stdlib only — the container is
`python:3.12-alpine` plus `app.py`.

## Run it with Docker

```sh
cp .env.example .env          # then edit GIM_API_KEY
docker compose up -d
```

Open `http://<host>:8090/` — the browser will ask for a username and password.
Any username works; the password is your `GIM_API_KEY`.

Point the plugin at it: **API URL** `http://<host>:8090`, and in **Password** your own
member password from `/join`. Don't put `GIM_API_KEY` in the plugin: it is the admin key,
and anyone holding it is an admin who can upload as any player.

Data lives in the `gim-data` volume (`state.json` + `history.jsonl`). To keep the
JSON on the host instead, replace the volume line with a bind mount:

```yaml
    volumes:
      - ./data:/data
```

### Without compose

```sh
docker build -t gim-sync .
docker run -d --name gim-sync -p 8090:8080 \
  -e GIM_API_KEY="$(openssl rand -hex 24)" \
  -v gim-data:/data --restart unless-stopped gim-sync
```

### Without Docker at all

```sh
GIM_API_KEY="$(openssl rand -hex 24)" GIM_PORT=8090 GIM_DATA_DIR=./data python3 app.py
```

The container always listens on 8080 internally; only the published host port
changes (`GIM_HOST_PORT`).

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `GIM_API_KEY` | *(empty)* | Shared secret. Required in every request, either as the `X-Api-Key` header (plugin) or as the HTTP Basic password (browser). |
| `GIM_PORT` | `8080` | Listen port. |
| `GIM_DATA_DIR` | `./data` | Where `state.json` and `history.jsonl` live. |
| `GIM_ALLOW_NO_KEY` | off | Explicitly accept requests with no key. Trusted LAN only. |
| `GIM_PUBLIC_DASHBOARD` | off | Serve the dashboard and `/api/*` to anyone who can reach the port, key or not. |
| `GIM_ENROLL` | `1` | Member self sign-up (at `/join`, or by a plugin upload carrying `X-Enroll-Code`). `0` turns it off; only the admin can add members then. |
| `GIM_GROUP_NAME` | *(admin sets it)* | The group's name, shown centred over the dashboard's overview. If unset, the admin sets it on `/users` (kept in `users.json`); with neither, the overview says "Group". |
| `GIM_TRUST_PROXY` | off | Set `1` behind a reverse proxy: the client's address is then the last `X-Forwarded-For` entry, which the sign-in limits need. Without it every request looks like the proxy, so one attacker locks everyone out. Never set it when the port is reachable directly (the header can be forged). |
| `GIM_SECURE_COOKIE` | `auto` | Mark the sign-in cookie `Secure`. `auto`: when the proxy reports HTTPS (`X-Forwarded-Proto: https`); `1`: always; `0`: never. |
| `GIM_FAIL_LIMIT_IP` | `20` | Failed sign-ins (dashboard, API, uploads, wrong join keys) one client address may make in 15 minutes before it is refused outright, right passwords included, until the window passes. |
| `GIM_FAIL_LIMIT_NAME` | `50` | The same, per account name, from any address: slows a guessing attack spread over many addresses. It also means a stranger can lock a member out for 15 minutes. |
| `GIM_ENROLL_CODE` | *(admin makes one)* | The group join key a new member must enter at `/join`. If unset, the admin creates one with the button on `/users` (kept in `users.json`, replaceable there); until then nobody can sign up. |

### Auth behaviour

- **`GIM_API_KEY` set** — writes need a matching key; the dashboard and
  `/api/*` accept the key as the Basic-auth password (any username) so the
  browser prompts once. `/healthz` stays open for health checks.
- **No `GIM_API_KEY`** — the server refuses reads *and* writes with `401` and
  says so in the log. It will not quietly accept anyone's uploads.
- **`GIM_ALLOW_NO_KEY=1`** — re-opens it for a trusted network. Add
  `GIM_PUBLIC_DASHBOARD=1` as well if you also want the dashboard open.

### On the open internet

Put a reverse proxy that terminates TLS in front (Caddy is the least work: it fetches
the certificate itself), keep port 8090 off the internet, and set `GIM_TRUST_PROXY=1`.
The server then:

- limits failed sign-ins per client address and per account name (above), answering
  `429` with `Retry-After` once over;
- marks the sign-in cookie `Secure` for HTTPS requests;
- sends `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and
  `Referrer-Policy: same-origin` with every response;
- compares keys in constant time, and keeps exception details out of error responses.

A member whose plugin has the wrong password fails every few seconds, so their own
address gets refused for a while too; fixing the password and waiting 15 minutes clears it.
Only the admin key can `DELETE /api/state`.

Because an exposed dashboard shows your whole group's bank, prefer the key and
put the server behind a reverse proxy with TLS if it is reachable from the
internet.

## Endpoints

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `GET` | `/` | read | Dashboard. |
| `GET` | `/api/state` | read | Current snapshot per player. |
| `GET` | `/api/history` | read | Append-only event log. |
| `GET` | `/healthz` | none | `{"status":"ok"}`. |
| `POST` | `/sync/<source>` | write | Upload. Sources: `bank`, `slayer`, `timers`, `kingdom`, `events`. |

## Publishing the image (optional)

```sh
docker build -t <your-dockerhub-user>/gim-sync:1.0.0 .
docker push <your-dockerhub-user>/gim-sync:1.0.0
```

Then in `docker-compose.yml` drop `build: .` and set
`image: <your-dockerhub-user>/gim-sync:1.0.0`.
