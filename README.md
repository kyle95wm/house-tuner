<p align="center">
  <img src="design/banner.svg" alt="House Tuner: live TV, a guide and catch-up on every TV in the house" width="100%">
</p>

<p align="center">
  <a href="https://github.com/kyle95wm/house-tuner/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/kyle95wm/house-tuner?style=flat-square&color=FCA311"></a>
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-FCA311?style=flat-square"></a>
  <img alt="Python 3.12 + FastAPI" src="https://img.shields.io/badge/Python_3.12-FastAPI-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="Kotlin + Compose for TV" src="https://img.shields.io/badge/Kotlin-Compose_for_TV-7F52FF?style=flat-square&logo=kotlin&logoColor=white">
  <img alt="Docker" src="https://img.shields.io/badge/runs_in-Docker-2496ED?style=flat-square&logo=docker&logoColor=white">
  <img alt="Android TV 7.0+" src="https://img.shields.io/badge/Android_TV-7.0%2B-34A853?style=flat-square&logo=androidtv&logoColor=white">
</p>

<p align="center">
  <a href="#-what-it-does">What it does</a> ·
  <a href="#-screenshots">Screenshots</a> ·
  <a href="#-how-it-fits-together">How it fits together</a> ·
  <a href="#%EF%B8%8F-direct-or-proxy">Direct or proxy?</a> ·
  <a href="#-getting-started">Getting started</a> ·
  <a href="#-building-it-yourself">Building</a> ·
  <a href="#-documentation">Docs</a>
</p>

---

**House Tuner** brings your IPTV subscriptions to every TV in the house. A small server on your
home network holds the providers, the programme guide, the TVs and everyone's accounts. Each
Android TV runs the House Tuner app and sees the same channels, favourites and guide, and phones
and computers can watch in the browser.

It's built for self-hosters: one `docker compose up`, no cloud account, nothing exposed to the
internet. Provider logins stay on the server, and the server keeps track of how many streams
each provider allows, so a TV asks before taking a stream from another one.

> [!NOTE]
> House Tuner doesn't come with any channels. Bring your own Xtream Codes or M3U subscription,
> or add Pluto TV or Plex, which are free.

### 🎮 Try the demo

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/kyle95wm/house-tuner?quickstart=1)

Try the server, the admin page and the web player in your browser, with made-up channels and a
few pretend TVs that watch them: approve a new TV, stop a stream, browse the guide, watch
catch-up. It runs in a codespace of your own on GitHub (free hours on a personal account; only
you can see it) and opens by itself in a few minutes. Sign in as `admin`, password `demo`.
[What's in it](server/demo/README.md).

## ✨ What it does

<table>
<tr>
<td width="50%" valign="top">

### 📺 On the TV
- **Live TV with fast zapping.** Up/Down through any list, and back to the last channel.
- **A proper guide.** A full grid three days back and three ahead, with the playing channel
  in the corner and the channel groups a Back press away.
- **Pause live TV** and carry on from where you paused, up to a few hours behind live
  (every channel in proxy mode; see [Direct or proxy?](#%EF%B8%8F-direct-or-proxy)).
- **Record programmes**, from the guide or while you watch. The server records, so the TV can be
  off, and a channel that drops out doesn't end the recording. Keep them on your NAS if you like
  ([how to turn it on](docs/SETUP.md#11-recordings-optional)).
- **Catch-up and rewind** on channels whose provider keeps an archive (marked ⟲).
- **Reminders** for future programmes: the TV counts down and switches when they start.
- **Search** programmes and channels by typing or by voice.
- **Sports**: the games on now and coming up across every channel, by league, with the teams you follow first.
- **Two channels at once**, side by side or large and small, with the sound on the one you
  pick. The second picture uses a free stream and never takes one from another TV.
- **Captions and every audio track**, including Dolby passthrough to a receiver.
- **Night Mode** on chosen channels: a compressor and limiter even out the sound, so speech
  is clear and loud scenes don't jump out.
- **Household favourites**, in folders, the same on every TV and editable from any of them,
  and optionally each person's own, on their own TVs.

</td>
<td width="50%" valign="top">

### 🖥️ On the server
- **Providers:** Xtream Codes accounts, M3U playlists, and free Pluto TV and Plex, with logins that never
  leave the server, for the whole household or only for the accounts you choose.
- **Direct or proxy, per provider.** In proxy mode, streams go through the server, so the TVs
  never see the provider's address or login. HLS-only channels are relayed too.
- **Stream limits done right:** each provider's stream count, heartbeats, takeovers by
  priority, checks against the provider's own connection count, and **fallback to the same
  channel on another provider** when one is full or a channel isn't working.
- **Optional VPN** for chosen providers, with any provider [gluetun](https://github.com/qdm12/gluetun)
  supports, and a country and city picker.
- **App updates** from this repository's releases: the server downloads them and the TVs
  offer them, or install them on their own.

</td>
</tr>
<tr>
<td width="50%" valign="top">

### 📱 The admin page
- Approve a new TV from your phone with its pairing code and check code.
- **Now playing:** who's watching what, with the programme, time left and what's next, on which provider, and a Stop button with a message.
- **Viewing stats:** hours watched, top channels and each TV, over a day to a year.
- Lineup control: hide categories or single channels, borrow another provider's guide.
- **Night Mode** per category or channel, with its compressor and limiter tunable.
- **Accounts with permissions** (Owner, Family, Viewer presets), sign-in throttling and an audit log.
- Built for phones: no sideways scrolling, big tap targets.

</td>
<td width="50%" valign="top">

### 🌐 The web player
- **`/watch`** plays live TV on phones and computers, in Safari, Chrome, Edge or Firefox.
- A browser counts like a TV: same stream limits, takeovers and priorities.
- **Catch-up**: past programmes play from the start, from the guide.
- **Two channels side by side**, with the sound on the one you pick.
- **Send to TV** hands what you're watching over to a TV.
- The ☆ star adds the channel you're watching to your favourites; hold OK on it to pick a group.
- Dolby sound is converted for browsers that can't play it.
- Illustrated **guides** at `/guides` for everyone in the house.

</td>
</tr>
</table>

## 📸 Screenshots

All channels and programmes here are made up.

<p align="center">
  <img src="docs/screenshots/tv-grid.webp" alt="The guide grid, with the playing channel in the corner" width="80%">
  <br><sub><b>The guide grid</b>, with the playing channel in the corner</sub>
</p>

<table>
<tr>
<td width="50%"><img src="docs/screenshots/tv-groups.webp" alt="Channel groups: favourites, then each provider's categories"><br><sub><b>Channel groups</b>: Left on the remote</sub></td>
<td width="50%"><img src="docs/screenshots/tv-info.webp" alt="Programme info over live TV"><br><sub><b>Programme info</b>: Right on the remote</sub></td>
</tr>
<tr>
<td width="50%"><img src="docs/screenshots/tv-pause-rewind.webp" alt="Playback controls a little behind live"><br><sub><b>Pause</b> live TV and carry on</sub></td>
<td width="50%"><img src="docs/screenshots/tv-search.webp" alt="Search results for programmes"><br><sub><b>Search</b> programmes and channels, by voice too</sub></td>
</tr>
</table>

<p align="center">
  <img src="docs/screenshots/phone-player.webp" alt="The web player on a phone" width="23%">
  &nbsp;
  <img src="docs/screenshots/phone-devices.webp" alt="The admin page's Devices page on a phone" width="23%">
  &nbsp;
  <img src="docs/screenshots/phone-night-mode.webp" alt="Night Mode settings on a phone" width="23%">
  &nbsp;
  <img src="docs/screenshots/phone-viewing.webp" alt="Viewing statistics on a phone" width="23%">
  <br><sub>On a phone: the <b>web player</b>, then the admin page's <b>Devices</b>, <b>Night Mode</b> and <b>Viewing</b> pages</sub>
</p>

## 🧭 How it fits together

```mermaid
flowchart LR
    subgraph Providers["☁️ TV providers"]
        X["Xtream Codes"]
        M["M3U / HLS"]
        P["Pluto TV · Plex"]
    end

    subgraph Server["🖥️ Your server · Docker"]
        direction TB
        API["FastAPI server<br/>lineup · guide · streams · admin"]
        PX["Proxy<br/>HLS relay · pause buffer"]
        FF["ffmpeg<br/>Dolby → AAC for browsers"]
        DB[("SQLite<br/>data/")]
        VPN["gluetun (optional)<br/>your VPN provider"]
        API --- DB
        API --- PX
        PX --- FF
    end

    TVs["📺 Android TVs<br/>House Tuner app"]
    WEB["📱 Phones & computers<br/>/watch in a browser"]
    ADMIN["🔐 Admin page<br/>phone or computer"]

    TVs -- "HTTPS :8787<br/>trusted at pairing" --> API
    WEB -- "HTTPS :8789" --> API
    ADMIN -- "HTTPS :8787 /admin" --> API
    PX -- "proxy mode" --> VPN --> Providers
    PX -- "proxy mode" --> Providers
    TVs -- "direct mode" --> Providers
```

**A channel change:**

1. The TV asks the server to `tune` a channel. The server checks the provider's free streams,
   frees the TV's previous stream first, and grants a **lease** (or offers a takeover, or falls
   back to the same channel on another provider).
2. In direct mode the TV opens the provider's stream itself; in proxy mode the server opens it
   and passes it on.
3. While it plays, the TV sends a heartbeat every 15 s. That's how it hears it was taken over or
   stopped from the admin page, and how the server frees streams from TVs that went away.

| Port | What | Who |
|---|---|---|
| `8787` | API and admin page, HTTPS with the server's own certificate | TVs, the admin page |
| `8788` | Plain HTTP: the app download and the browser certificate, nothing else | New TVs, first-time browsers |
| `8789` | The web player and the admin page, HTTPS signed by *House Tuner Home* | Phones and computers |
| `8790` | Plain HTTP: other apps like TiviMate, each with its own login, and nothing else | [Other apps](docs/SETUP.md#other-apps-tivimate-uhf) |

> [!IMPORTANT]
> House Tuner is for your home network. Don't forward any of these ports on your router. To
> watch away from home, use a VPN into your network, such as Tailscale or WireGuard.

## ⚖️ Direct or proxy?

Each provider (source) is set to **direct** or **proxy** on the admin page. You can mix them,
and change a source's mode at any time.

| | Direct | Proxy |
|---|---|---|
| **Where the stream goes** | Straight from the provider to the TV | Provider → your server → the TV |
| **The provider's address and login** | Sent to each TV, as part of the stream address | Stay on the server; TVs only see the server |
| **Channel start** | Fastest | A little slower: the server opens the stream first |
| **Pause live TV** | Only on channels with the provider's catch-up | On every channel (the server records from the pause) |
| **VPN** | Only the channel list and account checks go through it; the TVs connect from your own connection | The streams go through it too |
| **HLS-only channels** (like Pluto TV and Plex) | The TV plays them itself | Relayed by the server |
| **Load on your server** | Almost none | Every stream passes through it: one in from the provider and one out to the TV |
| **Stream limits, takeovers, fallback** | Yes | Yes |
| **Web player** (`/watch`) | Through the server either way: browsers can't play most providers' streams as they come | |

**Which to pick:** start with **proxy** if your server is a reasonably modern computer on a
wired connection: it keeps logins off the TVs, lets everyone pause, and is the only way to send
streams through a VPN. Choose **direct** for a source when the server is low-powered (a
Raspberry Pi, a small NAS) or on Wi-Fi, or when channels start too slowly through the proxy.
A typical HD channel is 3–8 Mbit/s, so in proxy mode three TVs watching need roughly 10–25
Mbit/s in and the same out on the server's network connection.

## 🚀 Getting started

The full walk-through is in **[docs/SETUP.md](docs/SETUP.md)**. In short:

<details>
<summary><b>1. Start the server</b></summary>

On an always-on computer with Docker (Docker Compose 2.24 or later), on the same network as
your TVs:

```bash
git clone https://github.com/kyle95wm/house-tuner.git
```

```bash
cd house-tuner/server && cp .env.example .env
```

In `.env`, set `ADMIN_PASSWORD`, and `TLS_IPS` to the server's address on your network (for
example `TLS_IPS=192.168.1.20,127.0.0.1`). Set `TLS_IPS` before the first start: the browser
certificate is made for those addresses. Then:

```bash
docker compose up -d --build
```

Open `https://<server address>:8787/admin` and sign in as **admin**. Your browser warns about the
certificate the first time: that's expected, the server made it itself.

</details>

<details>
<summary><b>2. Add providers</b></summary>

Admin page → **Sources → Add source**: Xtream Codes, M3U, Pluto TV or Plex, direct or proxy, and how
many streams the account allows. Then tick the categories the TVs should show.

</details>

<details>
<summary><b>3. Set up a TV</b></summary>

1. Install **Downloader** on the TV and open `http://<server address>:8788/install`.
2. Open House Tuner: it finds the server on your network and shows a pairing code and a
   check code.
3. Approve it on the admin page's **Devices** page, after checking the check code matches.

</details>

<details>
<summary><b>4. Watch in a browser</b></summary>

Open `http://<server address>:8788/watch` once on each phone or computer. It installs the
*House Tuner Home* certificate, then sends you to the player.

</details>

## 🛠️ Building it yourself

| Task | Command |
|---|---|
| Run the server tests | `cd server && python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest -q` |
| Build the TV app (in Docker, no Android SDK needed) | `build/build-apk.sh` |

The server's tests run against a fake provider that enforces real connection limits, so stream
limits, takeovers, the proxy and the web player are tested without a real provider.

The released app is signed with the project's key, and TVs only install updates signed with the
key they were installed with. If you build and sign your own app, set `APP_RELEASES_REPO=` (empty)
in `.env` and publish your own APKs into `data/releases`; see
[docs/SETUP.md](docs/SETUP.md#building-your-own-app).

## 🗂️ Repository layout

```
house-tuner/
├── server/                    The server: Python 3.12, FastAPI, SQLite, Jinja2 (no JS build step)
│   ├── app/
│   │   ├── api/               /api/v1: what the TV app talks to (lineup, guide, streams, updates)
│   │   ├── admin/             The admin page: routes, templates, static files
│   │   ├── epg/               XMLTV guide ingest and queries
│   │   ├── sources/           Xtream, M3U, Pluto TV and Plex ingest, scheduled refresh
│   │   ├── streams/           Stream limits, the proxy, HLS relay, catch-up, web player
│   │   └── web/               /watch (the web player), /guides and the landing page
│   ├── tests/                 pytest, with a fake provider
│   ├── demo/                  The demo: a made-up provider, pretend TVs (Codespaces runs it)
│   ├── Dockerfile
│   └── docker-compose.yml     The server, plus the optional gluetun VPN
├── android/                   The TV app: Kotlin, Compose for TV, Media3 ExoPlayer
│   └── app/src/main/java/io/github/kyle95wm/housetuner/
│       ├── data/              API client, finding the server, caches, preferences, reminders
│       ├── player/            Playback (Media3 ExoPlayer)
│       ├── ui/                Player HUD, guide, drawer, search, pairing, overlays
│       └── update/            The in-app updater
├── build/                     Builds the APK in Docker
├── .devcontainer/             The demo in GitHub Codespaces
├── design/                    Logo and banner
└── docs/                      Setup guide and screenshots
```

## 📚 Documentation

| Document | What's in it |
|---|---|
| [docs/SETUP.md](docs/SETUP.md) | Setting up and running everything: server, accounts, providers, guide, TVs, updates, VPN, moving the server, troubleshooting |
| [docs/AGENT-SETUP.md](docs/AGENT-SETUP.md) | For AI coding agents (Claude Code, Codex and others) helping you set up a server: open one in this folder and ask it to help |
| [docs/AGENT-UNINSTALL.md](docs/AGENT-UNINSTALL.md) | The same, for removing House Tuner: the server, the TV app and the certificates on phones and computers |
| [Guides](server/app/web/guides/) | The illustrated how-to pages served at `/guides`, for everyone in the house |

## 🔒 Security notes

- Provider logins stay on the server. In proxy mode, TVs never see the provider's address.
- A TV trusts only the certificate of the server it was paired with; the pairing screen and
  the admin page show the same check code so you can confirm it's yours.
- Every TV is approved by hand, and every person has their own account with only the
  permissions they need.
- Secrets (`.env`, `vpn.env`, the server's `data/`) are never committed.

## 🤝 Contributing

Bug reports, ideas and pull requests are welcome: open an issue or a pull request here.

House Tuner is published from another repository, so pull requests aren't merged on
GitHub. A change that's accepted is applied by hand, tested, and goes out in a later commit
that credits you and links your pull request, which is then closed. Bug fixes and docs
changes are usually taken as they are. For a new feature, it's worth opening an issue first
to check it fits: House Tuner is live TV, the guide and catch-up, on your home network only.

## 📄 Licence

[MIT](LICENSE). House Tuner is not affiliated with any TV provider; use it with services you're
allowed to use.
