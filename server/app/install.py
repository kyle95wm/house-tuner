"""Plain-HTTP side door for installing the app on a new TV, and for setting up a browser.

    http://<server>:8788/install  ->  the latest House Tuner APK
    http://<server>:8788/watch    ->  how to trust this server's House Tuner Home certificate, then on to /watch
    http://<server>:8788/watch/housetuner-home.crt  ->  that certificate (public, no key)
    http://<server>:8788/watch/other-home.crt  ->  the other server's (main <-> backup), fetched from it
    http://<server>:8788/watch/home.mobileconfig  ->  both, as one profile for iPhone and iPad

Apps like Downloader reject the main server's self-signed certificate, so this port
serves only the APK, over HTTP, and nothing else: no API, no admin, no logins. The APK
holds no secrets (just the server address and its public certificate), and a newly
installed TV still has to be approved with its pairing code.

APKs are published to DATA_DIR/releases by `build/build-apk.sh --publish`.
"""

from __future__ import annotations

import hashlib
import html
import os
import plistlib
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from . import releases
from .tls import home_ca_name, web_paths

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def latest_apk():
    r = releases.latest()
    return (r.path, r.version_name) if r else None


@app.get("/install")
def install():
    found = latest_apk()
    if found is None:
        raise HTTPException(404, "No app has been published yet.")
    path, version = found
    return FileResponse(
        path,
        media_type="application/vnd.android.package-archive",
        filename=f"HouseTuner-{version}.apk",
    )


# These pages' colours: the same as style.css and watch.css.
COLOURS = (":root{--bg:#0e1320;--text:#e6e9ef;--muted:#8b94a7;--card:#161d2e;--line:#263049;"
           "--accent:#fca311;--on-accent:#10131c;--attn:#fca311}")


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    host = html.escape(request.url.hostname or "this-server")
    found = latest_apk()
    version = found[1] if found else None
    return f"""<!doctype html><meta name="viewport" content="width=device-width">
<meta name="color-scheme" content="dark"><title>Install House Tuner</title><style>{COLOURS}</style>
<body style="background:var(--bg);color:var(--text);font-family:system-ui;max-width:40em;margin:3em auto;padding:0 1em">
<h1 style="color:var(--accent)">Install House Tuner</h1>
{f'<p>Latest version: <b>{version}</b> &middot; <a style="color:var(--accent)" href="/install">download the APK</a></p>' if version else '<p>No app published yet.</p>'}
<p>On a TV, install the <i>Downloader</i> app, then enter this address:<br>
<code style="font-size:1.4em">http://&lt;this server&gt;:8788/install</code></p>
<p>Then open House Tuner and approve its pairing code in the admin page.</p>
<p><a style="color:var(--accent)" href="/watch">Watch on a phone or computer</a> &middot;
<a style="color:var(--accent)" href="https://{host}:8789/">How to use House Tuner</a></p></body>"""


def _ca() -> tuple[bytes, str] | None:
    """The home certificate (DER) and its name, e.g. "House Tuner Home (main server)"."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import NameOID

    path = web_paths(Path(os.environ.get("DATA_DIR", "/data")))["ca_crt"]
    if not path.exists():
        return None
    cert = x509.load_pem_x509_certificate(path.read_bytes())
    cns = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    return cert.public_bytes(serialization.Encoding.DER), str(cns[0].value) if cns else "House Tuner Home"


def _other_host() -> str:
    """The other server's address (main <-> backup), or "" if there isn't one."""
    from urllib.parse import urlparse

    standby = os.environ.get("ROLE") == "standby"
    return urlparse(os.environ.get("PRIMARY_URL" if standby else "STANDBY_URL", "")).hostname or ""


def _fetch_other_ca(host: str) -> bytes | None:
    """The other server's home certificate (DER), from its own setup port."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{host}:8788/watch/housetuner-home.crt", timeout=1.5) as r:
            return r.read(16384)
    except Exception:  # noqa: BLE001 - down or unreachable: the page says so
        return None


_other_cache: dict = {"host": "", "at": 0.0, "der": None}


def _other_ca() -> tuple[bytes, str] | None:
    """The other server's home certificate and name, so one page can offer both. Checked
    against the name it must have; kept for 10 minutes (a minute when it didn't answer,
    still offering the last good one)."""
    from cryptography import x509

    host = _other_host()
    if not host:
        return None
    standby = os.environ.get("ROLE") == "standby"
    name = home_ca_name("primary" if standby else "standby")
    c = _other_cache
    if c["host"] != host:
        c.update(host=host, at=0.0, der=None)
    if time.monotonic() - c["at"] > (600 if c["der"] else 60):
        c["at"] = time.monotonic()
        der = _fetch_other_ca(host)
        try:
            cert = x509.load_der_x509_certificate(der) if der else None
            ok = cert is not None and cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            ok = ok and [a.value for a in cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)] == [name]
        except (ValueError, x509.ExtensionNotFound):
            ok = False
        if ok:
            c["der"] = der
    return (c["der"], name) if c["der"] else None


def _cert_response(found: tuple[bytes, str] | None) -> Response:
    if found is None:
        raise HTTPException(404, "No certificate yet.")
    der, name = found
    return Response(der, media_type="application/x-x509-ca-cert",
                    headers={"Content-Disposition": f'attachment; filename="{name}.crt"'})


@app.get("/watch/housetuner-home.crt")
def home_certificate():
    return _cert_response(_ca())


@app.get("/watch/other-home.crt")
def other_home_certificate():
    """The other server's certificate, so both downloads are on one page."""
    return _cert_response(_other_ca())


PROFILE_ID = "home-tv.certificates"


@app.get("/watch/home.mobileconfig")
def home_profile():
    """For iPhone and iPad: one profile with both servers' certificates, so it's one
    download and one install (then a switch for each in Certificate Trust Settings)."""
    certs = [c for c in (_ca(), _other_ca()) if c]
    if not certs:
        raise HTTPException(404, "No certificate yet.")
    payloads = []
    for der, name in certs:
        fp = hashlib.sha256(der).hexdigest()
        payloads.append({
            "PayloadType": "com.apple.security.root",
            "PayloadVersion": 1,
            "PayloadIdentifier": f"{PROFILE_ID}.{fp[:16]}",
            "PayloadUUID": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{PROFILE_ID}/{fp}")).upper(),
            "PayloadDisplayName": name,
            "PayloadCertificateFileName": f"{name}.cer",
            "PayloadContent": der,
        })
    title = "House Tuner Home certificates" if len(certs) > 1 else certs[0][1]
    profile = {
        "PayloadType": "Configuration",
        "PayloadVersion": 1,
        "PayloadIdentifier": PROFILE_ID,
        "PayloadUUID": str(uuid.uuid5(uuid.NAMESPACE_URL, PROFILE_ID)).upper(),
        "PayloadDisplayName": title,
        "PayloadDescription": "Lets this device's browser know the house's TV server really is ours.",
        "PayloadOrganization": "House Tuner",
        "PayloadRemovalDisallowed": False,
        "PayloadContent": payloads,
    }
    return Response(plistlib.dumps(profile), media_type="application/x-apple-aspen-config",
                    headers={"Content-Disposition": f'attachment; filename="{title}.mobileconfig"'})


@app.get("/watch", response_class=HTMLResponse)
def watch_setup(request: Request):
    host = html.escape(request.url.hostname or "this-server")
    found = _ca()
    der, name = found if found else (b"", "House Tuner Home")
    fp = hashlib.sha256(der).hexdigest().upper() if der else ""
    fp = " ".join(fp[i:i + 4] for i in range(0, len(fp), 4))
    target = f"https://{host}:8789/watch"
    other = html.escape(_other_host())
    standby = os.environ.get("ROLE") == "standby"
    other_name = html.escape(home_ca_name("primary" if standby else "standby"))
    have_other = bool(other) and _other_ca() is not None
    sub = {
        "{target}": target, "{host}": host, "{fp}": fp, "{name}": html.escape(name),
        "{other_host}": other, "{other_name}": other_name,
        "{this_server}": "the backup server" if standby else "the main server",
        "{other_server}": "the main server" if standby else "the backup server",
        "{old}": OLD if other else "",
    }
    if not other:
        parts = {"{intro}": ONE_INTRO, "{ios_turn_on}": "<b>{name}</b>", "{downloads}": ONE_DOWNLOAD,
                 "{each}": "", "{later}": "", "{ios_btn}": "Download the certificate"}
    elif have_other:
        parts = {"{intro}": BOTH_INTRO, "{ios_turn_on}": "both <b>{name}</b> and <b>{other_name}</b>",
                 "{downloads}": BOTH_DOWNLOADS, "{each}": EACH, "{later}": "", "{ios_btn}": "Download both certificates"}
    else:  # the other server isn't answering: this one now, that one from its own page later
        parts = {"{intro}": BOTH_INTRO, "{ios_turn_on}": "<b>{name}</b>", "{downloads}": ONE_DOWNLOAD,
                 "{each}": "", "{later}": LATER, "{ios_btn}": "Download the certificate"}
    page = WATCH_SETUP
    for k, v in parts.items():
        page = page.replace(k, v)
    for k, v in sub.items():
        page = page.replace(k, v)
    page = page.replace("{colours}", COLOURS)
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


ONE_INTRO = """<p>House Tuner works in your browser at home on the house Wi-Fi, and away from home with Tailscale. The first time, this device
needs to trust the house's own certificate, <b>{name}</b>, so the browser knows it's
really our server. You only do this once per phone or computer.</p>"""

BOTH_INTRO = """<p>House Tuner works in your browser at home on the house Wi-Fi, and away from home with Tailscale. The first time, this device
needs to trust the house's two certificates, so the browser knows it's really our server.
There's a main server and a backup that takes over when the main one is down, and each has its own:
<b>{name}</b> for {this_server} (this page) and <b>{other_name}</b> for {other_server}.
You only do this once per phone or computer.</p>"""

ONE_DOWNLOAD = """<a class="btn" href="/watch/housetuner-home.crt">Download {name}</a>"""

BOTH_DOWNLOADS = """<a class="btn" href="/watch/housetuner-home.crt">Download {name}</a>
<a class="btn" href="/watch/other-home.crt">Download {other_name}</a>"""

EACH = " Do this for both files."

OLD = """
An older certificate called just “House Tuner Home” (without “main” or “backup”) can be removed."""

LATER = """<div class="both"><b>{other_server} isn't answering right now</b>, so only this server's certificate
is here. Set this one up now, then later open <a href="http://{other_host}:8788/watch">{other_host}:8788/watch</a>
on this device for <b>{other_name}</b>. Until then, the player stops with a warning if it moves to {other_server}.</div>"""


WATCH_SETUP = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="dark">
<title>Watch House Tuner on this device</title>
<style>
{colours}
body{background:var(--bg);color:var(--text);font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;max-width:42em;margin:0 auto;padding:1.5em 1em 3em}
h1{color:var(--accent);font-size:1.6em;margin:.2em 0 .4em}h2{font-size:1.15em;margin:1.6em 0 .4em}h3{margin:.6em 0 .2em;font-size:1.05em}
a{color:var(--accent)}.btn{display:inline-block;background:var(--accent);color:var(--on-accent);font-weight:700;padding:.6em 1.1em;border-radius:8px;text-decoration:none;margin:.3em .3em .3em 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:.4em 1.1em;margin:1em 0}
details summary{cursor:pointer;font-weight:600;padding:.5em 0}ol{padding-left:1.3em}li{margin:.5em 0}
code{font-size:.85em;color:var(--muted);word-break:break-all}.muted{color:var(--muted)}#checking{color:var(--muted)}
.both{background:#2a2110;border:1px solid var(--attn);border-radius:10px;padding:.7em 1.1em;margin:1em 0}
</style>
<h1>Watch TV on this phone or computer</h1>
<p id="checking">Checking whether this device is set up…</p>
{intro}
{later}
<div id="devices">
<div class="card" data-device="ios"><h3>iPhone or iPad</h3><ol>
<li>In <b>Safari</b>, tap <a class="btn" href="/watch/home.mobileconfig">{ios_btn}</a> then <b>Allow</b>, then <b>Close</b>.</li>
<li>Open <b>Settings</b> and tap <b>Profile Downloaded</b> near the top (or General → VPN &amp; Device Management).
Tap <b>Install</b>, enter your passcode, then <b>Install</b> again and <b>Done</b>.</li>
<li>Still in Settings, go to <b>General → About → Certificate Trust Settings</b> (at the very bottom) and turn on {ios_turn_on}.</li>
<li>Come back to this page and tap <b>Open House Tuner</b> below.</li>
</ol></div>
<div class="card" data-device="android"><h3>Android phone or tablet</h3><ol>
<li>Tap {downloads}</li>
<li>Open <b>Settings</b> and search for <b>CA certificate</b> (usually Security → Encryption &amp; credentials → Install a certificate → CA certificate).
Tap <b>Install anyway</b>, then pick the file from Downloads.{each}</li>
<li>Come back to this page and tap <b>Open House Tuner</b> below.</li>
</ol></div>
<div class="card" data-device="mac"><h3>Mac</h3><ol>
<li>Click {downloads}</li>
<li>Open the downloaded file: Keychain Access adds it to the <b>login</b> keychain. Double-click it there, open <b>Trust</b>, set
<b>When using this certificate</b> to <b>Always Trust</b>, and close the window (it asks for your password).{each}
(Firefox: Settings → Privacy &amp; Security → Certificates → View Certificates → Authorities → Import.)</li>
<li>Quit and reopen your browser, come back to this page and click <b>Open House Tuner</b> below.</li>
</ol></div>
<div class="card" data-device="windows"><h3>Windows PC</h3><ol>
<li>Click {downloads}</li>
<li>Open the downloaded file and click <b>Install Certificate…</b> Choose <b>Current User</b>, then <b>Place all certificates in the following store</b>
→ <b>Browse</b> → <b>Trusted Root Certification Authorities</b>, and finish. Say <b>Yes</b> to the warning.{each}</li>
<li>Quit and reopen your browser, come back to this page and click <b>Open House Tuner</b> below.</li>
</ol></div>
</div>
<p><a class="btn" href="{target}">Open House Tuner</a> and sign in with your House Tuner username and password.</p>
<h2>Is this safe?</h2>
<p class="muted">The certificate can only vouch for the server's own address, so it can't be used to pretend to be any
other website. This server's fingerprint (SHA-256) is <code>{fp}</code>.</p>
<p class="muted">Once set up, go straight to <a href="{target}">{target}</a>. Away from home, turn on Tailscale first (see <a href="https://{host}:8789/guides/watch">the guide</a>).{old}</p>
<script>
// Only this device's steps; the others fold away under "Another device?".
const ua = navigator.userAgent;
const device = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1) ? "ios"
  : /Android/.test(ua) ? "android" : /Macintosh/.test(ua) ? "mac" : /Windows/.test(ua) ? "windows" : "";
const devices = document.getElementById("devices");
if (device) {
  const more = document.createElement("details");
  more.innerHTML = "<summary>Another device?</summary>";
  for (const card of [...devices.children]) if (card.dataset.device !== device) more.append(card);
  devices.append(more);
}
// Already trusted? Then go straight to the player. With a backup server, only once both
// certificates are in: otherwise say which one is still missing.
const trusted = (h) => h ? fetch(`https://${h}:8789/healthz`, {mode: "no-cors", cache: "no-store"}).then(() => true, () => false) : Promise.resolve(true);
Promise.all([trusted("{host}"), trusted("{other_host}")]).then(([here, there]) => {
  const say = (t) => { document.getElementById("checking").innerHTML = t; };
  if (here && there) location.replace("{target}");
  else if (here) say("<b>This server's certificate is installed, but {other_name} isn't yet.</b>");
  else if (there) say("<b>{other_name} is installed, but this server's certificate isn't yet.</b>");
  else say("This device isn't set up yet:");
});
</script>
</html>"""


@app.get("/{anything:path}")
def everything_else(anything: str):
    return RedirectResponse("/")
