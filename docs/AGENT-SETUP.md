# Helping someone set up House Tuner: a guide for AI agents

You're an AI agent (Claude Code, Codex, Cursor or similar) and the person you're working with
wants to run House Tuner at home. This file is how to help them get from a fresh checkout to TVs
watching. [SETUP.md](SETUP.md) is the full reference for people; this file is the order to do
things in, what to check, and where to stop and hand over.

Most people asking for this aren't engineers. Explain each step in a sentence before you do it,
keep it short, and say what they'll see.

## Ground rules

- **Secrets stay with the person.** Never ask them to paste a password, provider login or VPN
  key into the chat, and never print `.env` or `vpn.env`. They type secrets into those files, or
  into the admin page, themselves. If you write a generated password into `.env`, don't show it;
  tell them where to read it.
- **Never commit** `.env`, `vpn.env`, `vpn2.env` or `server/data/`.
- **Home network only.** Never suggest forwarding ports on the router or exposing the server to
  the internet. For watching away from home, point them at Tailscale or WireGuard
  ([SETUP.md → Away from home](SETUP.md#away-from-home)).
- **Ask before** changing anything outside this folder (installing Docker, firewall rules,
  router settings), and before deleting anything in `server/data/`.
- House Tuner is for live TV, the guide and catch-up from providers the person already pays for
  or that are free (Pluto TV, Plex). Don't help find providers or streams.

## Step 1: check the computer

The server must be an always-on computer on the same home network as the TVs, running Linux,
macOS, or Windows with WSL 2, with Docker and **Docker Compose 2.24 or later**.

```bash
docker --version && docker compose version
```

- No Docker: tell them, and point them at Docker's install page for their system (Docker Desktop
  on Mac and Windows, Docker Engine on Linux). Don't install it without asking.
- Compose older than 2.24: it must be updated first (the compose file uses `env_file` with
  `required: false`).
- Something already listening on 8787, 8788, 8789 or 8790? Check before starting:
  `lsof -nP -iTCP -sTCP:LISTEN | grep -E ':(878[789]|8790)'` (macOS/Linux).

**Find the server's address on the home network** (usually `192.168.x.x` or `10.x.x.x`):

| System | Command |
|---|---|
| macOS | `ipconfig getifaddr en0` (or `en1`) |
| Linux | `hostname -I` |
| Windows (WSL) | Ask them to run `ipconfig` in Windows and read the IPv4 address of their Wi-Fi or Ethernet adapter. WSL's own address is not the one TVs reach. |

Tell them to give this computer a **fixed address** (a DHCP reservation on their router). TVs
remember the server's address; if it changes, the TV app finds the server again on its own, but
browsers' certificates only cover the addresses in `TLS_IPS`. Explain this; the router change is
theirs to make.

## Step 2: settings (`server/.env`)

```bash
cd server && cp .env.example .env
```

Set these in `.env`:

| Setting | Value |
|---|---|
| `ADMIN_PASSWORD` | The first owner account's password (username `admin`). Ask them to type it into `.env` themselves, or generate one without showing it: `python3 -c "import secrets;print(secrets.token_urlsafe(16))"` written straight into the file. |
| `TLS_IPS` | Uncomment it: the server's address from step 1, then `127.0.0.1`, e.g. `TLS_IPS=192.168.1.20,127.0.0.1`. |
| `TLS_NAMES` | Optional: names the server is reached by, e.g. `tuner.home.arpa,localhost`. |

**`TLS_IPS` must be right before the first start.** The browser certificate is made once, for
those addresses only. Fixing it later means deleting `data/tls/web*` and having every phone and
computer install the certificate again.

Leave the VPN settings alone unless they ask (step 6).

## Step 3: start the server

```bash
docker compose up -d --build
```

The first build takes a few minutes. Then check it:

```bash
docker compose ps
```

```bash
curl -sk https://127.0.0.1:8787/api/v1/hello
```

`{"service":"housetuner",…}` means it's running. If not, read the log:
`docker compose logs --tail 100 housetuner`.

A minute after starting, the server downloads the newest TV app from this repository's GitHub
releases. Check with `curl -s http://127.0.0.1:8788/install -o /dev/null -w '%{http_code}\n'`
(200 once the app is there) or look for `github` in the log.

## Step 4: the admin page (the person does this)

Hand over here. Tell them:

1. Open `https://<server address>:8787/admin` in a browser on the home network. The browser warns
   about the certificate because the server made it itself: continue anyway.
2. Sign in as **admin** with the `ADMIN_PASSWORD` from `.env`, then change the password (their
   name in the menu, top right).
3. **Sources → Add source**: pick the type (Xtream Codes, M3U playlist, or Pluto TV or Plex for free
   channels), and type the provider's address and login. Set **Streams** to the number of
   connections their plan allows.
4. Pick **Direct** or **Proxy** streaming. Help them choose with the
   [README's comparison](../README.md#%EF%B8%8F-direct-or-proxy): proxy on a wired, reasonably
   modern server; direct on a Raspberry Pi, a NAS, or a server on Wi-Fi.
5. Open the source's **Categories** and tick the ones they want on the TVs.

You can't see the admin page from the terminal, and shouldn't sign in for them. Ask what they
see if something looks wrong.

## Step 5: TVs and phones (the person does this)

Walk them through [SETUP.md → TVs](SETUP.md#5-tvs):

1. On the TV (Android TV or Google TV, Android 7.0+): install **Downloader** from the Play
   Store, open `http://<server address>:8788/install`, install House Tuner.
2. Open House Tuner: it finds the server and shows a pairing code and a check code.
3. Admin page → **Devices → Waiting for approval**: check the check codes match, name the TV,
   **Approve**.

Phones and computers: open `http://<server address>:8788/watch` once to install the
certificate, then watch at `https://<server address>:8789/watch`.

## Step 6: optional extras

Only if they ask:

- **VPN for chosen sources:** [SETUP.md → VPN](SETUP.md#7-vpn-optional). Copy
  `vpn.env.example` to `vpn.env`; they fill in their VPN provider's settings themselves. Then
  uncomment `COMPOSE_PROFILES=vpn` and `VPN_PROXY=http://gluetun:8888` in `.env` and run
  `docker compose up -d`. Check with `docker compose logs --tail 50 gluetun`. The source must use
  proxy streaming, with **Route through VPN** ticked.
- **More accounts** for the household: Accounts → Add someone, on the admin page.
- **Away from home:** Tailscale with a subnet router, or WireGuard on the router. Never port
  forwarding.
- **Recordings:** [SETUP.md → Recordings](SETUP.md#11-recordings-optional). Ask which folder has
  room, set `RECORDINGS_PATH` and `TZ` in `.env`, and run `docker compose up -d`. To move them to
  a NAS, they type its login into `.env` themselves.
- **Backups:** `server/data/`, `server/.env` and `server/vpn*.env` are everything
  ([SETUP.md → Backing up](SETUP.md#backing-up)). Suggest they set one up.

## When something's wrong

Start with the log: `docker compose logs --tail 200 housetuner`. Then:

| Problem | Check |
|---|---|
| The TV can't find the server | Same network? Same first three numbers in both addresses? `curl -sk https://<address>:8787/api/v1/hello` from another computer on the network. A firewall on the server (`ufw`, Windows Defender) may block 8787–8789: ask before changing it. They can also type the address on the TV. |
| Browser certificate errors on 8789 | Is the address they use in `TLS_IPS`? If not: fix `TLS_IPS`, stop the server, delete `data/tls/web*` (ask first), start it, and reinstall the certificate from `:8788/watch` on each device. Never delete the rest of `data/tls`: TVs trust that certificate. |
| The install page has no app | Can the server reach github.com? `docker compose logs housetuner \| grep -i github`. |
| Nobody can sign in | `docker exec -it housetuner python -m app.users_cli set-password admin` (the person types the new password). |
| "All streams in use" | Every connection the provider allows is in use: check **Now playing**, and that the source's *Streams* matches their plan. |
| A channel won't play | Try proxy mode or another user agent preset on that source; the log has the provider's answer. |

**Updating later:** the admin page's Overview says when a newer server is out (owners only).
Then `git pull`, and `cd server && docker compose up -d --build`. It stops
anything playing for a few seconds, so suggest a quiet moment. Their `data/` and `.env` are
never touched by an update.
