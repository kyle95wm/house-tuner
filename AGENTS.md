# AGENTS.md

Guidance for AI coding agents working in this repository. For what House Tuner is and how it
fits together, read [README.md](README.md) first; [docs/SETUP.md](docs/SETUP.md) covers running it.

**Helping someone set up their own server?** Follow [docs/AGENT-SETUP.md](docs/AGENT-SETUP.md):
the steps in order, the checks to run, and where the person takes over.

**Helping someone remove it?** Follow [docs/AGENT-UNINSTALL.md](docs/AGENT-UNINSTALL.md): the
server, then the TVs, phones and computers, with a backup offered first.

## What's here

| Path | What | Stack |
|---|---|---|
| `server/` | The server: lineup, guide, devices, stream limits, proxy, admin page, web player | Python 3.12, FastAPI, SQLite, Jinja2 + HTMX (no JS build step) |
| `android/` | The Android TV app (`io.github.kyle95wm.housetuner`) | Kotlin, Compose for TV, Media3 ExoPlayer, minSdk 24 |
| `build/` | Builds the signed APK inside Docker (no Android SDK needed) | Docker, Gradle |
| `server/app/web/guides/` | Illustrated how-to pages served at `/guides`, for people in the house | Jinja2 |
| `server/demo/`, `.devcontainer/` | The demo: a made-up provider, pretend TVs and starting data; Codespaces runs it | Python, bash |
| `docs/` | The setup guide and README screenshots | |

## Commands

| Task | Command |
|---|---|
| Server tests | `cd server && .venv/bin/python -m pytest -q` (make the venv with `python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt`) |
| Run the server | `cd server && docker compose up -d --build` |
| Server logs | `cd server && docker compose logs -f housetuner` |
| Build the APK | `build/build-apk.sh` (needs a signing key; see docs/SETUP.md) |
| Run the demo | `server/demo/start.sh` (`stop`, `reset`), then http://localhost:8789 |

- The server tests use a fake provider (`server/tests/fake_provider.py`) that enforces real
  connection limits. Add or update tests with every server change, and run the whole suite.
- There are no Android unit tests. Check app changes by building the APK.
- The demo (`server/demo/`, opened from the README's Codespaces button) runs the real server
  with a made-up provider and pretend TVs that use the TV app's API. `tests/test_demo.py` keeps
  it working. A new feature only shows in the demo if it has something to show: when it needs
  a new kind of data, add some to `demo/seed.py` or `demo/provider.py`.

## How it works, briefly

- The server runs as **one process on purpose**: stream leases and the proxy live in memory
  (`server/app/serve.py`, `server/app/streams/`). Don't add workers.
- Every TV and browser that's watching holds a **lease** on one of a provider's streams
  (`streams/slots.py`). A provider's *Streams* setting is how many leases it can have at once;
  when they're all taken, a TV can take over a lower- or equal-priority lease, or the server
  falls back to the same channel on another provider.
- In proxy mode the server opens the provider stream for the lease and passes it on
  (`streams/proxy.py`, `streams/hls_relay.py`); each lease has its own upstream connection.
- The TV app finds the server on its network and trusts the certificate it was shown at pairing
  (`android/.../data/Servers.kt`). The admin page and the TV show the same check code.
- App updates come from this repository's GitHub releases (`server/app/github_releases.py`).
  The same check reads the server version on main, and tells owners on the Overview when a
  newer server is out. The server never updates itself. `__version__` in
  `server/app/__init__.py` is set by the release process (the date and time of the release);
  don't change it by hand.

## Rules

- Never commit `.env`, `vpn.env`, `vpn2.env`, `server/data/`, keystores or `keystore.properties`.
- Home network only: never suggest forwarding ports on the router. Away from home goes through
  a VPN into the home network (Tailscale, WireGuard).
- Live TV, guide and catch-up only. No VOD or series.
- The lineup comes from the providers. The admin page only *excludes* categories and channels;
  duplicate channels across providers are not merged.
- The TV app shows no channel numbers (the admin page does).
- R8 stays on for release builds.
- Browser tests make no sound: mute every media element (and again after each load), and make
  test streams with silent audio (`anullsrc`, not `sine`).

## Writing style

User-facing text (admin page, TV app, guides, docs) is plain and short, written for people in
the house, not engineers. Spelling is British: "favourites", "programme", "colour". Keep the
guides and `docs/SETUP.md` up to date when behaviour they describe changes.
