"""Plain-HTTP side door for installing the app on a new TV, and for setting up a browser.

    http://<server>:8788/install  ->  the latest House Tuner APK
    http://<server>:8788/watch    ->  how to trust this server's House Tuner Home certificate, then on to /watch
    http://<server>:8788/watch/housetuner-home.crt  ->  that certificate (public, no key)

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


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    host = html.escape(request.url.hostname or "this-server")
    found = latest_apk()
    version = found[1] if found else None
    return f"""<!doctype html><meta name="viewport" content="width=device-width">
<meta name="color-scheme" content="dark"><title>Install House Tuner</title>
<body style="background:#0e1320;color:#e6e9ef;font-family:system-ui;max-width:40em;margin:3em auto;padding:0 1em">
<h1 style="color:#fca311">Install House Tuner</h1>
{f'<p>Latest version: <b>{version}</b> &middot; <a style="color:#fca311" href="/install">download the APK</a></p>' if version else '<p>No app published yet.</p>'}
<p>On a TV, install the <i>Downloader</i> app, then enter this address:<br>
<code style="font-size:1.4em">http://&lt;this server&gt;:8788/install</code></p>
<p>Then open House Tuner and approve its pairing code in the admin page.</p>
<p><a style="color:#fca311" href="/watch">Watch on a phone or computer</a> &middot;
<a style="color:#fca311" href="https://{host}:8789/">How to use House Tuner</a></p></body>"""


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


@app.get("/watch/housetuner-home.crt")
def home_certificate():
    found = _ca()
    if found is None:
        raise HTTPException(404, "No certificate yet.")
    der, name = found
    return Response(der, media_type="application/x-x509-ca-cert",
                    headers={"Content-Disposition": f'attachment; filename="{name}.crt"'})


@app.get("/watch", response_class=HTMLResponse)
def watch_setup(request: Request):
    host = html.escape(request.url.hostname or "this-server")
    found = _ca()
    der, name = found if found else (b"", "House Tuner Home")
    fp = hashlib.sha256(der).hexdigest().upper() if der else ""
    fp = " ".join(fp[i:i + 4] for i in range(0, len(fp), 4))
    target = f"https://{host}:8789/watch"
    other = html.escape(_other_host())
    if other:
        standby = os.environ.get("ROLE") == "standby"
        other_name = home_ca_name("primary" if standby else "standby")
        page = (WATCH_SETUP.replace("{intro}", BOTH_INTRO).replace("{second}", BOTH_SECOND)
                .replace("{open_n}", "4").replace("{other_name}", html.escape(other_name))
                .replace("{other_host}", other).replace("{this_server}", "the backup server" if standby else "the main server")
                .replace("{other_server}", "the main server" if standby else "the backup server"))
    else:
        page = WATCH_SETUP.replace("{intro}", ONE_INTRO).replace("{second}", "").replace("{open_n}", "3").replace("{other_host}", "")
    page = page.replace("{target}", target).replace("{host}", host).replace("{fp}", fp).replace("{name}", html.escape(name))
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


ONE_INTRO = """<p>House Tuner works in your browser at home on the house Wi-Fi, and away from home with Tailscale. The first time, this device
needs to trust the house's own certificate, <b>{name}</b>, so the browser knows it's
really our server. You only do this once per phone or computer.</p>"""

BOTH_INTRO = """<p>House Tuner works in your browser at home on the house Wi-Fi, and away from home with Tailscale. The first time, this device
needs to trust the house's own certificates, so the browser knows it's really our server.
You only do this once per phone or computer.</p>
<div class="both"><b>Install both certificates.</b> There are two servers, the main one and a backup that
takes over when the main one is down, and each has its own certificate:
<ul><li><b>{name}</b>, for {this_server} (this page)</li>
<li><b>{other_name}</b>, for {other_server} (step 3)</li></ul>
With only one of them, the player stops with a warning whenever it moves to the other server.</div>"""

BOTH_SECOND = """<p>3. <b>Now the second certificate.</b> On this same device, open
<a class="btn" href="http://{other_host}:8788/watch">{other_host}:8788/watch</a> and do steps 1 and 2 again there for
<b>{other_name}</b>. Then come back to this page.</p>
<p class="muted">An older certificate called just “House Tuner Home” (without “main” or “backup”) can be removed once both are installed.</p>"""


WATCH_SETUP = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="dark">
<title>Watch House Tuner on this device</title>
<style>
body{background:#0e1320;color:#e6e9ef;font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;max-width:42em;margin:0 auto;padding:1.5em 1em 3em}
h1{color:#fca311;font-size:1.6em;margin:.2em 0 .4em}h2{font-size:1.15em;margin:1.6em 0 .4em}
a{color:#fca311}.btn{display:inline-block;background:#fca311;color:#10131c;font-weight:700;padding:.6em 1.1em;border-radius:8px;text-decoration:none;margin:.3em 0}
.card{background:#161d2e;border:1px solid #263049;border-radius:10px;padding:.4em 1.1em;margin:1em 0}
details summary{cursor:pointer;font-weight:600;padding:.5em 0}ol{padding-left:1.3em}li{margin:.25em 0}
code{font-size:.85em;color:#8b94a7;word-break:break-all}.muted{color:#8b94a7}#checking{color:#8b94a7}
.both{background:#2a2110;border:1px solid #fca311;border-radius:10px;padding:.7em 1.1em;margin:1em 0}.both ul{margin:.4em 0}
</style>
<h1>Watch TV on this phone or computer</h1>
<p id="checking">Checking whether this device is set up…</p>
{intro}
<p><a class="btn" href="/watch/housetuner-home.crt">1. Download {name}</a></p>
<p>2. Then follow the steps for your device:</p>
<div class="card">
<details><summary>iPhone or iPad</summary><ol>
<li>Tap the download button above in <b>Safari</b>, then <b>Allow</b>.</li>
<li>Open <b>Settings</b>: tap <b>Profile Downloaded</b> near the top (or General → VPN &amp; Device Management), then <b>Install</b> and enter your passcode.</li>
<li>Go to <b>Settings → General → About → Certificate Trust Settings</b> and turn on <b>{name}</b>.</li>
</ol></details>
<details><summary>Android phone or tablet</summary><ol>
<li>Tap the download button above.</li>
<li>Open <b>Settings</b> and search for <b>CA certificate</b> (usually Security → Encryption &amp; credentials → Install a certificate → CA certificate).</li>
<li>Tap <b>Install anyway</b>, then pick <b>{name}.crt</b> from Downloads.</li>
</ol></details>
<details><summary>Mac</summary><ol>
<li>Click the download button above, then open the downloaded file. Keychain Access adds it to the <b>login</b> keychain.</li>
<li>In Keychain Access, double-click <b>{name}</b>, open <b>Trust</b>, set <b>When using this certificate</b> to <b>Always Trust</b>, and close the window (it asks for your password).</li>
<li>Quit and reopen your browser. (Firefox: Settings → Privacy &amp; Security → Certificates → View Certificates → Authorities → Import.)</li>
</ol></details>
<details><summary>Windows PC</summary><ol>
<li>Click the download button above, then open the downloaded file and click <b>Install Certificate…</b></li>
<li>Choose <b>Current User</b>, then <b>Place all certificates in the following store</b> → <b>Browse</b> → <b>Trusted Root Certification Authorities</b>, and finish. Say <b>Yes</b> to the warning.</li>
<li>Quit and reopen your browser.</li>
</ol></details>
</div>
{second}
<p>{open_n}. <a class="btn" href="{target}">Open House Tuner</a> and sign in with your House Tuner username and password.</p>
<h2>Is this safe?</h2>
<p class="muted">The certificate can only vouch for this server's own address, so it can't be used to pretend to be any
other website. Its fingerprint (SHA-256) is <code>{fp}</code>.</p>
<p class="muted">Once set up, go straight to <a href="{target}">{target}</a>. Away from home, turn on Tailscale first (see <a href="https://{host}:8789/guides/watch">the guide</a>).</p>
<script>
// Already trusted? Then go straight to the player. With a backup server, only once both
// certificates are in: otherwise say which one is still missing.
const trusted = (h) => h ? fetch(`https://${h}:8789/healthz`, {mode: "no-cors", cache: "no-store"}).then(() => true, () => false) : Promise.resolve(true);
Promise.all([trusted("{host}"), trusted("{other_host}")]).then(([here, there]) => {
  const say = (t) => { document.getElementById("checking").innerHTML = t; };
  if (here && there) location.replace("{target}");
  else if (here) say("<b>This server's certificate is installed, but the other one isn't yet:</b> do step 3.");
  else if (there) say("<b>The other server's certificate is installed, but this one isn't yet:</b> do steps 1 and 2.");
  else say("This device isn't set up yet:");
});
</script>
</html>"""


@app.get("/{anything:path}")
def everything_else(anything: str):
    return RedirectResponse("/")
