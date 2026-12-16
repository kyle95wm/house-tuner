# The House Tuner demo

House Tuner running with made-up channels, people and TVs, so you can try it without a
TV provider or a TV.

- **Twelve channels** from a pretend provider: news, sports, films, kids, documentaries and
  lifestyle, with a programme guide and a few days of catch-up. The video is a slow coloured
  pattern with the channel's name, and the sound is silent (English and French tracks).
- **Three TVs in the house** (Living Room, Bedroom, Kids' Room) that watch them on their
  own, changing channel and switching off now and then. A fourth is **waiting with a
  pairing code**: approve it on the Devices page and it starts watching too.
- **Three people**: `admin` (owner), `sam` (family) and `alex` (viewer). The password is
  `demo` for all of them.
- **A week of viewing** on the Viewing page, and some favourites.

## Using it

In GitHub Codespaces it opens in a new browser tab by itself once it's ready (the first time
takes a few minutes). If it doesn't, open the **Ports** tab and click the globe next to
port 8789.

- **Watch** in the browser: the channels, the guide, catch-up, and Send to TV (to one of the
  pretend TVs).
- **The admin page**: what each TV is watching (stop one, with a message), approve the new
  TV, hide categories and channels, favourites, Night Mode, accounts, viewing history.

Only you can see your codespace, so change anything you like.

The TV app itself isn't part of the demo: it needs an Android TV on the same network as a
real server. [docs/SETUP.md](../../docs/SETUP.md) explains how to set one up at home.

## Starting, stopping, starting again

```bash
server/demo/start.sh          # start it (it starts by itself with the codespace)
server/demo/start.sh stop     # stop it
server/demo/start.sh reset    # forget every change and start again
```

It also runs on a Linux or Mac computer with Python 3.12 and ffmpeg: install the server's
requirements (`pip install -r server/requirements.txt`), then run `server/demo/start.sh`
and open http://localhost:8789. Its logs are in `server/demo/data/logs`.
