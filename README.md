# GIM Sync

A RuneLite plugin for **Group Ironman** that uploads your group's shared state to
**your own server** — a small Docker container that stores the latest snapshot of
each source and serves a dashboard. No third-party service, no account, no
subscription: the data lands on hardware you control.

This is a fork of the [Mystix plugin](https://github.com/Dmurph24/mystix-plugin)
(BSD-2-Clause) with the hosted backend replaced by a self-hosted receiver. See
[LICENSE](LICENSE).

## What it syncs

Four toggles, one per source, all on by default:

- **Bank & storages** — your bank, inventory and gear, seed vault, group storage
  (cargo holds), potion storage, rune pouch and plank sack.
- **Farming timers** — active farming patch and bird house timers, so your group
  can see what is ready to harvest.
- **Slayer** — your current task, points, and task transition events.
- **Kingdom (Miscellania)** — approval, coffer balance and worker allocations.

There is also a master **Enable syncing** switch: turn it off to leave the plugin
loaded but stop all uploads.

Each source is POSTed as JSON to `<your server>/sync/<source>` with your password
in the `X-Api-Key` header. The server keeps only the most recent snapshot per
(source, player), and appends every accepted upload to a history log.

## Setup

### 1. Run the server

The receiver lives in [`server/`](../server), alongside this plugin. On any
machine with Docker:

```sh
cd server
cp .env.example .env      # then set GIM_API_KEY to a long random string
docker compose up -d
```

It publishes port **8090** by default (8080 is commonly already taken). Confirm
it is up:

```sh
curl -s http://localhost:8090/healthz
```

See [`server/README.md`](../server/README.md) for running it without Docker,
configuration, and the dashboard.

### 2. Configure the plugin

In RuneLite, open the **GIM Sync** settings:

- **API URL** — base URL of your server, e.g. `http://localhost:8090` or
  `https://gim.example.com`. Do not include `/sync`.
- **Password** — your own password: the one you chose when you made your account at
  `<your server>/join` (it asks for the join key your group's admin gives out). Not the
  server's `GIM_API_KEY`: that is the admin key, and whoever holds it is an admin who can
  upload as anyone.

Both sit under the **Self-hosted server** section; the password field is masked.

### 3. Check it worked

Open your server in a browser, sign in with your OSRS name and that password, and your
player should be listed with the time of the last upload.

## How syncs happen

Uploads are event-driven, not polled: opening your bank, changing a farming
patch, finishing a Slayer task or updating Miscellania each queue a sync. A guard
suppresses duplicate sends, so idling in one interface does not spam the server.
If the server is unreachable, the upload is retried on the next trigger rather
than being dropped silently.

## Privacy

Everything the plugin sends goes to the URL you configure. The server keeps the
snapshot, a rolling history, and nothing else — no analytics, no external calls.
If you expose it beyond your LAN, put it behind a reverse proxy with TLS.

## Building

Requires JDK 17:

```sh
./gradlew build
```

The plugin jar lands in `build/libs/`; the test suite runs as part of `build`.

## Attribution

Forked from the [Mystix plugin](https://github.com/Dmurph24/mystix-plugin),
Copyright (c) 2026 Mystix, BSD-2-Clause. The original copyright notice is
retained in [LICENSE](LICENSE) as that licence requires; GIM Sync's modifications
are copyright (c) 2026 justin bustle.
