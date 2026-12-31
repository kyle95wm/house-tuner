# House Tuner: setup and everyday running

1. [The server](#1-the-server)
2. [Signing in and accounts](#2-signing-in-and-accounts)
3. [Providers (sources)](#3-providers-sources)
4. [The programme guide](#4-the-programme-guide)
5. [TVs](#5-tvs)
6. [Phones and computers](#6-phones-and-computers)
7. [VPN (optional)](#7-vpn-optional)
8. [Updating, backing up and moving the server](#8-updating-backing-up-and-moving-the-server)
9. [Building your own app](#building-your-own-app)
10. [Troubleshooting](#10-troubleshooting)
11. [Recordings (optional)](#11-recordings-optional)

## 1. The server

**What it needs:** an always-on computer on your home network (a mini PC, a NAS that runs
Docker, a Raspberry Pi 4 or 5, an old Mac), with Docker and Docker Compose 2.24 or later. Give it
a fixed address on your network, with a DHCP reservation on your router, so the TVs and your
bookmarks keep working.

The TVs find the server by looking at every address that starts with the same three numbers as
their own (for example `192.168.1.x`), so put the server on the same network as the TVs. If it
isn't, you can type its address on the TV instead.

**Install:**

```bash
git clone https://github.com/kyle95wm/house-tuner.git
```

```bash
cd house-tuner/server && cp .env.example .env
```

Edit `.env`:

| Setting | What |
|---|---|
| `ADMIN_PASSWORD` | The first owner account's password (username **admin**). Change it on the admin page after signing in. |
| `TLS_IPS` | The server's address on your network, then `127.0.0.1`, comma-separated: `TLS_IPS=192.168.1.20,127.0.0.1`. |
| `TLS_NAMES` | Optional: names the server is reached by, like `tuner.home.arpa,localhost`. |

> [!IMPORTANT]
> Set `TLS_IPS` (and `TLS_NAMES`) **before the first start**. The certificate phones and
> computers install is only good for those addresses. To change them later, see
> [Moving the server](#moving-the-server).

Start it:

```bash
docker compose up -d --build
```

Its data (the database, the guide, certificates, downloaded app versions) is in `server/data/`.

| Port | What |
|---|---|
| `8787` | API for the TVs, and the admin page (HTTPS, the server's own certificate) |
| `8788` | Plain HTTP: the app download and the browser certificate only |
| `8789` | The web player and the admin page for browsers (HTTPS, signed by *House Tuner Home*) |
| `8790` | Other apps, like TiviMate: plain HTTP, each with its own login |

House Tuner is for your home network only. Don't forward these ports on your router. For
watching away from home, see [Away from home](#away-from-home).

## 2. Signing in and accounts

Open `https://<server address>:8787/admin`. The browser warns about the certificate (the server
made it itself); continue, or use port `8789` after installing the certificate
([section 6](#6-phones-and-computers)).

- **First sign-in:** username **admin**, with the `ADMIN_PASSWORD` from `.env`. Then open your
  name in the menu (top right, or ☰ on a phone) to change the password.
- **Adding someone:** Accounts → *Add someone*. Pick a starting point, then fine-tune their
  permissions on their page:

| Starting point | Can |
|---|---|
| **Family** | Favourites, Now playing, stop streams, VPN location and reconnect |
| **Viewer** | Now playing only |
| **Owner** | Everything, including accounts, settings and the providers' logins |

The permissions are:

| Permission | Covers |
|---|---|
| Favourites | Create, rename, reorder and delete favourite groups and their channels |
| Now playing | See what each TV is watching |
| Stop streams | Stop a TV's stream, with a message for the TV |
| VPN | Change the VPN's country and city, and reconnect it |
| Lineup | Show or hide categories and channels, pick channels' guides, and set Night Mode |
| TVs | Approve pairing codes, rename TVs, set priority and updates, revoke |
| Recordings | Delete recordings, and stop other people's ([section 11](#11-recordings-optional)) |
| Sources | Add, edit, refresh and delete sources. The providers' addresses and logins stay hidden from everyone but owners |

Each permission is checked by the server on every page and form, not just hidden from the menu.

- **Owners' Overview** ends with **Recent changes**: who changed what, and when.
- **Setting a new password for someone** signs them out everywhere. So does unticking *Can sign in*.
- **Five wrong passwords** for a username lock it for 10 minutes from that device.
- There must always be at least one active owner.

### If nobody can sign in

From the `server` folder:

```bash
docker exec -it housetuner python -m app.users_cli list
```

```bash
docker exec -it housetuner python -m app.users_cli set-password admin
```

```bash
docker exec -it housetuner python -m app.users_cli make-owner admin
```

`set-password` asks for the new password twice, turns the account back on and signs it out
everywhere. If every owner account is gone, restarting the server makes **admin** an owner again
with the `ADMIN_PASSWORD` from `.env`.

## 3. Providers (sources)

**Sources → Add source.** For each provider:

- **Type:**
  - *Xtream Codes:* server address, username and password.
  - *M3U playlist:* one address, with the login in it if the provider needs one.
  - *Pluto TV:* free, no account. The channels depend on the country the server appears to be
    in (a VPN can change that).
  - *Plex:* Plex's free live channels, no account. Like Pluto TV, the channels depend on the
    country the server appears to be in. Plex has no channel numbers, so they're numbered in
    the order they come.
- **Streaming:**
  - *Direct:* each TV connects to the provider itself. Fastest zapping.
  - *Proxy:* streams go through the server, so the TVs never see the provider's address or
    login. Pausing live TV works on every channel, and the VPN carries the streams too. Every
    stream passes through the server, so it needs the network capacity for them.

  The README's [Direct or proxy?](../README.md#%EF%B8%8F-direct-or-proxy) compares them in
  full.
- **Streams:** how many connections the account allows (often 1 or 2). Every TV and browser
  watching uses one. When they're all in use, a TV asks before taking one over; higher-priority
  TVs win (see [TVs](#5-tvs)). If another provider has the same channel and a free stream, the
  TV uses that instead. It does the same when a channel isn't working on this provider.
- **Route through VPN:** sends everything for that source through the server's VPN
  ([section 7](#7-vpn-optional)). Proxy mode only.
- **Who gets it** (owners only): everyone in the house, or only the accounts you tick. A source
  for some accounts shows on the TVs set to them (**Devices → Whose**) and in their browsers,
  along with the household's sources. It's left out of everyone else's channels, search, guide
  and Sports, and their TVs never fall back to it. Setting a TV to someone also makes it show
  their own favourites (a copy of the household's to start with). People with the Sources,
  Lineup or Now playing permission still see the source and what's playing on it on the admin
  page.
- **User agent:** VLC by default. If a provider misbehaves, try another preset first.

Then open the source's **Categories**:

- Ticked categories appear on the TVs, in the provider's order. Open one to hide single
  channels inside it.
- *New categories from the provider* decides whether ones the provider adds later start shown
  or hidden.

Channels refresh on their own (every 24 hours by default) and on demand with **Refresh**.

## 4. The programme guide

Each source's guide (XMLTV) is fetched every 12 hours and on demand (**Refresh guide**). Xtream
sources use the provider's own guide unless an EPG address is set; M3U playlists use the guide
named in the playlist (`url-tvg`) or the one you set. The guide keeps the last 3 days (for
catch-up) and the next 8.

Channels are matched to the guide by the provider's guide id, then by name. To see what's
missing, open a source's channels and tick **Only shown channels with no guide**.

**Fixing a channel's guide by hand:** in the channel list, the *Guide* column has **Change** next
to each channel. The page searches every source's guide, so a channel can borrow another
provider's guide. Pick **Use this**; **Go back to automatic** undoes it.

Catch-up uses the channel's own provider's archive, whichever guide supplies the titles.

## 5. TVs

House Tuner runs on Android TV and Google TV, Android 7.0 or later.

### First install

1. Install **Downloader** (by AFTVnews) from the Play Store, and allow it to install apps when
   asked.
2. In Downloader, open `http://<server address>:8788/install`. It downloads and installs House
   Tuner. (A new server downloads the newest app from this repository's releases a minute after
   it starts.)
3. Open House Tuner. It looks for the server on your network, then shows a **pairing code**
   (like `K7Q-2M4`) and a **check code**. If it finds more than one server, or none, choose or
   type the address.
4. On the admin page, **Devices → Waiting for approval**: check the check code is the same as on
   the TV, type a name (*Living Room*), set a priority, **Approve**. The TV carries on by itself
   within a few seconds.

The TV trusts the certificate of the server it paired with, and nothing else. If the server's
certificate changes (a new `data/` folder, for example), the TV stops using it, says why, and
shows the server list again so you can choose it and pair again.

If the server moves to another address, the TV finds it again by itself (see
[Moving the server](#moving-the-server)). To switch a TV to a **different** server, press
**Right** on the *Can't reach the server* message and pick it; the TV then needs approving on
that server.

**Priority (0–100)** decides takeovers when every provider stream is in use: a TV can take a
stream from a TV with the same or lower priority, never a higher one.

**Revoke** stops a TV at its next request. **Remove** forgets it; if it opens the app again it
gets a new pairing code.

### Updates

The server checks this repository's releases every 6 hours and downloads new versions. TVs check
the server every 6 hours, and when the app comes to the front.

- **Auto-update off (default):** the TV shows an update prompt; someone presses Install.
  **Offer update** on the Devices page makes a TV show it within a minute.
- **Auto-update on** (tick it per TV): the TV installs by itself when nothing is playing.
  - **Android 12 and later:** silent, once the app has installed one update itself.
  - **Older TVs:** silent if [Shizuku](https://shizuku.rikka.app/) is running and has granted
    House Tuner permission; otherwise the TV shows the prompt.

After an update installed from the app, the TV waits for **OK** before it plays anything.

### Using the remote

| Key | Does |
|---|---|
| OK | The menu: channel, what's on, and buttons (Guide, Search, Sports, Captions, Audio, Favourite, Previous channel, Info), named when focused |
| Up in the menu | Playback controls: pause, rewind, fast forward, back to live. On the bar, Left and Right skip 10 s back and 30 s ahead |
| Down in the menu | Channels watched recently on this TV |
| Up / Down (nothing open) | Next / previous channel |
| Right | Info: the programme's description and what's on next |
| Left | The channel list, then the groups (favourites, then each provider's categories) |
| OK, then the ☆ star | Adds the channel to Favourites, or takes it out. Holding OK on it opens the favourite groups |
| OK, then the ball | Sports: games on now and in the next two days. OK watches a game (trying the next channel if one doesn't start) or sets a reminder; holding OK shows every channel with it and follows a team. The admin page's Settings can hide leagues nobody watches |
| Back | Closes what's open; in catch-up, back to live; otherwise opens the guide |

In the guide, past programmes on catch-up channels (⟲) play from the start, and OK on a future
one sets a reminder. Pausing works on every channel of a proxy-mode source, and on channels
with the provider's catch-up in direct mode; rewinding further back than the pause needs the
provider's catch-up.

The same help, with pictures, is at `/guides` on the server.

### Sports: badges and live scores (optional)

Sports works from the TV guide alone. With a key from [TheSportsDB](https://www.thesportsdb.com),
games it recognises also show the teams' badges and full names, on the TVs (app 0.9.44 on) and in
the web player.

1. Get a paid key (the free one gives 3 games a day, too few to be useful).
2. Put it on the `SPORTSDB_KEY=` line of `.env` and run `docker compose up -d`.

Live scores are off until turned on for each TV or browser, with **Scores: off**: next to the
search box in a browser, or at the end of the league buttons on a TV (◀ from **All**). They run
a minute or two behind, and only show on games being played now. To check that games are being
recognised, run `docker compose exec housetuner python -m app.fixtures_cli`.

Only the server contacts TheSportsDB, never the TVs or browsers. Without a key it isn't
contacted at all.

## 6. Phones and computers

Open `http://<server address>:8788/watch` once on each phone or computer. It downloads the
*House Tuner Home* certificate and shows how to install it on that device, then sends you to the
player at `https://<server address>:8789/watch`.

A phone or computer counts like a TV: it uses one of the provider's streams, and appears on the
Devices page under Browsers, where an owner can change its priority or remove it.

### Other apps (TiviMate, UHF...)

TiviMate, UHF and other apps that take an **Xtream Codes** account can use House Tuner too:

1. On the admin page, **Devices → Other apps**: type a name (*TiviMate in the den*) and **Make a login**.
2. In the app, add an Xtream Codes account with the server address (`http://<server address>:8790`), username and password it shows. The password is shown for 10 minutes; **New password** makes another.

- They get the same channels as the TVs, with favourites first, plus the guide and catch-up. There are no films or series.
- **One login plays one stream at a time**, so make one for each TV or phone. In the table you can give a login to someone, so it shows their favourites, and set its priority.
- These apps can't ask to take over a stream. When every stream is in use (and no other provider has the channel), it doesn't play. A TV can take over an app's stream, by priority.
- When something can't play, the app shows a short silent video that says why: every stream is in use, someone else took the stream, it was stopped from the admin page, the channel isn't working, or this is the backup server. It isn't a stream, so it doesn't count as one. When a stream is cut off partway, the video only shows if the app reconnects.
- **Stop stream** on the admin page also keeps that login from playing anything for a minute, because many of these apps reconnect by themselves. One that keeps retrying the same channel stays off until it stops trying, or someone picks another channel. You can't add a message of your own. To keep one out for good, **Revoke** its login.
- Everything goes through the server, even for sources in direct mode, so the app never sees a provider's login.
- An app that only takes a playlist can use the M3U and guide addresses shown under the login.
- This port isn't encrypted, because many of these apps refuse a home-made certificate. It's for the home network (or a VPN into it) only, and serves nothing but this. A login here can't open the admin page.

### Away from home

Use a VPN into your home network, such as [Tailscale](https://tailscale.com/) with a subnet
router on the server (or any device at home), or WireGuard on your router. Then the same
addresses work away from home. Don't forward House Tuner's ports on your router.

## 7. VPN (optional)

House Tuner can send chosen sources through a VPN, with any provider
[gluetun](https://github.com/qdm12/gluetun/wiki) supports (WireGuard or OpenVPN). Only those
sources go through it; everything else, and the TVs, don't.

1. Copy `vpn.env.example` to `vpn.env` and fill in your VPN provider's settings. The file has
   examples for several providers; gluetun's wiki has the rest.
2. In `.env`, uncomment `COMPOSE_PROFILES=vpn` and `VPN_PROXY=http://gluetun:8888`.
3. `docker compose up -d`.
4. On the admin page, edit a source: **Proxy** streaming, and tick **Route through VPN**.

The Overview shows whether the VPN is connected and, for providers that list their servers by
country, a country and city picker.

A **second VPN** (for a source that needs another country at the same time) uses `vpn2.env` and
`COMPOSE_PROFILES=vpn,vpn2`; see `.env.example`.

## 8. Updating, backing up and moving the server

### Updating

The server checks this repository every 6 hours. When a newer server is out, owners see
**A newer server is available** on the admin page's Overview, with a link to what's changed.
The server's version is at the bottom of every admin page. To update, from the `house-tuner`
folder:

```bash
git pull
```

```bash
cd server && docker compose up -d --build
```

Restarting stops anything playing for a few seconds; do it when nobody's watching. Your
`data/`, `.env` and `vpn.env` are never touched by an update.

### Backing up

Everything is in three places: `server/data/`, `server/.env` and (if you use a VPN)
`server/vpn.env`. Stop the server, copy them somewhere safe, and start it again:

```bash
docker compose stop && tar czf ~/house-tuner-backup.tgz data .env $(ls vpn*.env 2>/dev/null) && docker compose start
```

### Moving the server

To move to another computer, install House Tuner there, put your backup's `data/`, `.env` and
`vpn.env` in its `server` folder, and start it. If the new computer has a different address:

- Change `TLS_IPS` in `.env`.
- Delete `data/tls/web*` (the browser certificate) so the server makes a new one for the new
  address, then start the server. Phones and computers install the new certificate from
  `http://<new address>:8788/watch`.
- TVs keep trusting the server (its own certificate in `data/tls` stays), so they don't need
  approving again. When the server stops answering at its old address, a TV looks for it on the
  network by itself after a minute, and carries on at the new address. If it doesn't find it
  (another port, or a different network), press **Right** on the TV's *Can't reach the server*
  message: it shows the server list, where you can pick the server or type its new address.

### Uninstalling

On the server, in the `server` folder: back up first if you might come back (see above), then
`COMPOSE_PROFILES=vpn,vpn2,nas docker compose down --volumes`, `docker image rm housetuner-server:latest`,
and delete the `house-tuner` folder. On each TV, uninstall the House Tuner app (Settings → Apps).
On each phone and computer, remove the *House Tuner Home* certificate. An AI agent can walk you
through all of it: [AGENT-UNINSTALL.md](AGENT-UNINSTALL.md).

## Building your own app

The released app is signed with the project's key. Android only installs an update over an app
signed with the same key, so if you build your own:

1. Make a signing key and a `keystore.properties` next to it, with `storeFile`, `storePassword`,
   `keyAlias` and `keyPassword`, in a folder outside the repository. Point `HOUSETUNER_SECRETS` at
   that folder (it defaults to `~/HouseTuner-secrets`). Back the folder up: without it, your TVs
   can't install your next update.
2. `build/build-apk.sh` builds `dist/HouseTuner-<version>-<code>.apk` in Docker; no Android SDK
   needed.
3. Set `APP_RELEASES_REPO=` (empty) in `.env`, and copy your APKs into `server/data/releases`.
   The install page and the TVs' updater use the newest one there.

TVs that have the released app need it uninstalled before they can install yours.

## 10. Troubleshooting

| Problem | Try |
|---|---|
| The TV can't find the server | Is the server on the same network as the TV (same first three numbers in the address)? Is port 8787 reachable? Type the address on the TV instead. |
| The TV says it can't reach the server | Is the server on? If its address changed, the TV looks for it by itself after a minute; or press **Right** on the message and pick it or type its new address. |
| The browser says the certificate isn't valid on port 8789 | Install the certificate from `http://<server address>:8788/watch`. If the server's address changed, see [Moving the server](#moving-the-server). |
| "All streams in use" | Every stream the provider allows is in use. Check **Now playing** on the admin page, and that *Streams* on the source matches your plan. |
| A channel won't play | Try proxy mode for that source, or another user agent preset. The server log has the details: `docker compose logs -f housetuner`. |
| No guide for some channels | Open the source's channels and tick *Only shown channels with no guide*, then fix them by hand ([section 4](#4-the-programme-guide)). |
| The install page has no app | The server downloads it from GitHub a minute after it starts. Check that it can reach github.com, and look in the log: `docker compose logs housetuner \| grep -i github`. |

## 11. Recordings (optional)

The server can record programmes, so the TVs can be off. If a channel drops out, the recording
picks it up again and carries on. It's off until you give it a folder.

1. In `server/.env`, set `RECORDINGS_PATH` to a folder with plenty of room: an hour takes 1 to
   3.5 GB. Keep it outside the `house-tuner` folder. Set `TZ` to your time zone too, for the
   files' names.
2. Run `docker compose up -d` in the `server` folder.

**Record** then appears in the guide and while you watch, on TVs (app 0.9.45 or newer) and in
the browser, with a **Recordings** screen on each. The guides at `/guides` show how to use it.
The admin page's **Recordings** page lists everything, with what each one missed.

- A recording uses one of the provider's streams, like a TV. It never takes one from a TV.
- It starts on time and ends 2 minutes late, unless you choose otherwise when you book it or later:
  up to an hour early and 4 hours late.
- It ends rather than leave less than 20 GB free on the disk (`RECORDINGS_KEEP_FREE_GB`).
- Once one ends, the server looks for anything it missed in the provider's catch-up.
- A programme that has already started can be recorded from its start on channels with catch-up:
  the server adds the part you missed once the recording ends.
- Channels that are encrypted, or send their sound separately from the picture, can't be recorded.
- Leave the `.index` file next to each recording alone: it's needed to play it.
- Recordings aren't part of the server's backup.

### Moving them to a NAS

Finished recordings can move to a network share (SMB, which nearly every NAS has), and play from
there just the same. Make a folder on the share, then in `server/.env`:

```
COMPOSE_PROFILES=nas
NAS_HOST=192.168.1.50
NAS_USER=recordings
NAS_PASSWORD='the password'
NAS_SHARE=Media
NAS_FOLDER=Recordings
```

The NAS user needs to be able to write to the folder. Keep the single quotes round the password.
If you also use the VPN, list both: `COMPOSE_PROFILES=vpn,nas`. Then run `docker compose up -d`.

- The server's copy is deleted only once all of it is on the NAS.
- If the NAS is off or full, recordings wait on the server, and the admin's Recordings page says
  why. Ones already moved can't be played until it's back.
- Don't rename or move the files on the NAS: House Tuner finds them by name.
- If nothing moves, look in the log: `docker compose logs nas`.
