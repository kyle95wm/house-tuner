# Helping someone uninstall House Tuner: a guide for AI agents

You're an AI agent (Claude Code, Codex, Cursor or similar) and the person you're working with
wants to remove House Tuner. This file is the order to do it in, what to check, and where the
person takes over. The server part happens in the terminal; TVs, phones and computers are the
person's to do, with your help.

Most people asking for this aren't engineers. Explain each step in a sentence before you do it,
keep it short, and say what they'll see.

## Ground rules

- **Ask before deleting anything.** Deleting the server's data can't be undone: say what will
  go, and wait for a clear yes. Offer a backup first (step 2).
- **Secrets stay with the person.** Never print `.env`, `vpn.env` or `vpn2.env`, and never copy
  them anywhere but the backup the person agreed to.
- **Only remove House Tuner.** Docker, Downloader, Tailscale or WireGuard, and the gluetun
  image may be used by other things. Never remove them; list them at the end (step 6) for the
  person to decide.
- **Ask before** using `sudo`, adb, or anything outside the House Tuner folder.
- Removing the server stops anything playing on every TV and browser. Suggest a quiet moment.

## Step 1: find what's there

Work from the `server` folder of the House Tuner checkout (the folder with
`docker-compose.yml`). If you're not sure where it is, find the running container's folder:

```bash
docker inspect housetuner --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}'
```

Then, in that folder:

```bash
docker compose ps -a
```

```bash
ls -la data .env vpn.env vpn2.env 2>/dev/null
```

```bash
git -C .. status --short
```

Tell the person what you found: the server (`housetuner`), the VPN containers if they're in use
(`housetuner-vpn`, `housetuner-vpn2`), the data folder, and any changes they made to the
checkout themselves (`git status` lists them; step 4 deletes them with the folder).

If they built their own app, their signing key is in a folder outside the checkout
(`~/HouseTuner-secrets` unless `HOUSETUNER_SECRETS` says otherwise). Leave it alone unless they ask:
without it they can never update TVs that have their app.

## Step 2: offer a backup

Ask whether they want a copy of their settings first. `data/` holds the accounts, TVs, sources,
the guide and the certificates; `.env` and `vpn*.env` hold the passwords and VPN keys. With
these, setting House Tuner up again later picks up where they left off.

If yes, stop the server first so the database is copied whole, then make one archive next to
the checkout:

```bash
docker compose stop
```

```bash
tar czf ../../house-tuner-backup-$(date +%F).tgz $(ls -d data .env vpn.env vpn2.env 2>/dev/null)
```

On Linux, `data/` may belong to root (Docker made it): if `tar` says permission denied, ask
before running it again with `sudo`. Check the archive opens before you go on:

```bash
tar tzf ../../house-tuner-backup-$(date +%F).tgz | head
```

Tell them where it is, and that it holds their passwords: keep it somewhere private.

## Step 3: remove the server

Take the containers down, VPN ones included, with their volumes (the VPN's server list):

```bash
COMPOSE_PROFILES=vpn,vpn2,nas docker compose down --volumes --remove-orphans
```

Remove House Tuner's own image:

```bash
docker image rm housetuner-server:latest
```

The VPN image (`qmcgaw/gluetun`) may be used by something else. Only remove it if nothing else
uses it and the person agrees:

```bash
docker ps -a --filter ancestor=qmcgaw/gluetun:v3 --format '{{.Names}}'
```

Empty output means nothing else uses it: `docker image rm qmcgaw/gluetun:v3`.

Check that nothing's left listening on House Tuner's ports:

```bash
docker ps -a --filter name=housetuner --format '{{.Names}}'
```

```bash
lsof -nP -iTCP -sTCP:LISTEN | grep -E ':878[789]'
```

Both should print nothing (on Linux, `ss -ltn | grep -E ':878[789]'` if there's no `lsof`).

## Step 4: delete the checkout

This deletes the server's data with it. Say so, and that it can't be undone (unless they made
a backup at step 2), then ask. From the folder that contains `house-tuner`:

```bash
rm -rf house-tuner
```

On Linux, if some files in `data/` belong to root, `rm` reports permission denied: ask before
running it with `sudo`. If the backup archive is inside the checkout, move it out first.

## Step 5: TVs, phones and computers (the person does this)

Walk them through each kind of device. None of this can be done from the server.

**TVs (Android TV and Google TV):** Settings → Apps → House Tuner → **Uninstall**. On some TVs
it's under Settings → Apps → See all apps. If the person asks you to, and the TV has network
debugging turned on, you can do it with adb instead: ask first, then
`adb connect <tv address>` and `adb uninstall io.github.kyle95wm.housetuner`. If they gave
Shizuku permission to House Tuner, it goes with the app.

**The *House Tuner Home* certificate,** on each phone and computer that opened
`http://<server address>:8788/watch`. Removing it means the browser no longer trusts anything
signed by that server.

| Device | Where |
|---|---|
| iPhone and iPad | Settings → General → VPN & Device Management → the **House Tuner Home** profile (or *House Tuner Home certificates*) → Remove Profile |
| Android | Settings → Security (or Security & privacy) → More security settings → Encryption & credentials → User credentials → **House Tuner Home** → Remove. The names differ a little between phone makers; searching Settings for "credentials" finds it |
| Mac | Keychain Access → login (and System) keychain → Certificates → **House Tuner Home** → Delete. Ask before doing it from the terminal for them: `security delete-certificate -c "House Tuner Home"` |
| Windows | Start → type `certmgr.msc` → Trusted Root Certification Authorities → Certificates → **House Tuner Home** → Delete |
| Firefox (any system) | Settings → Privacy & Security → Certificates → View Certificates → Authorities → **House Tuner Home** → Delete or Distrust |
| Linux | Remove the file they added under `/usr/local/share/ca-certificates/` (or their distribution's equivalent) and run `sudo update-ca-certificates` |

There may be more than one certificate starting with *House Tuner*: remove each one.

**Bookmarks and home-screen icons** for the web player (`:8789/watch`) and the admin page
(`:8787/admin`): they can delete these whenever they like; they just stop working.

## Step 6: things House Tuner didn't install

Setup may have added these, but House Tuner doesn't own them and other things may rely on them.
Mention them; don't remove them:

- **Docker** on the server computer.
- **Downloader** (and Shizuku, if they used it) on the TVs.
- **Tailscale or WireGuard**, if they set one up for watching away from home, and a subnet route
  for the server's address in Tailscale's admin console.
- **The server's fixed address** (a DHCP reservation on the router), if nothing else needs it.
- **The signing key folder** from step 1, if they built their own app and are sure they won't
  again.

Finish with a short summary: what was removed, where the backup is (if any), and which of the
step 6 items they may want to look at.
