"""Run the server: the TVs' port (8787, the pinned certificate) and the browsers' port
(8789, the certificate signed by House Tuner Home) and the other apps' port (8790,
plain HTTP; see other_apps.py) in one process: the stream slots and proxy live in memory,
and all three use them."""

from __future__ import annotations

import asyncio
import os
import threading

import uvicorn

from . import app_logins, clips, other_apps, restart
from .main import app


async def main() -> None:
    tls = os.path.join(os.environ.get("DATA_DIR", "/data"), "tls")
    tvs = uvicorn.Server(uvicorn.Config(
        app, host=os.environ.get("TV_HOST", "0.0.0.0"), port=int(os.environ.get("TV_PORT", "8787")),
        ssl_keyfile=f"{tls}/server.key", ssl_certfile=f"{tls}/server.crt",
        timeout_graceful_shutdown=5,  # streams don't end by themselves
    ))
    # BROWSER_HTTP=1 serves browsers without TLS: only for trying it out on this computer.
    plain = os.environ.get("BROWSER_HTTP") == "1"
    browsers = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1" if plain else "0.0.0.0", port=int(os.environ.get("BROWSER_PORT", "8789")),
        lifespan="off", access_log=False, timeout_graceful_shutdown=5,
        **({} if plain else {"ssl_keyfile": f"{tls}/web.key", "ssl_certfile": f"{tls}/web.crt"}),
    ))
    apps = uvicorn.Server(uvicorn.Config(
        other_apps.app, host=os.environ.get("TV_HOST", "0.0.0.0"), port=app_logins.PORT, lifespan="off",
        access_log=False,  # these addresses have the login in them
        timeout_graceful_shutdown=5,
    ))
    everyone = (tvs, browsers, apps)

    def stop() -> None:
        for server in everyone:
            server.should_exit = True
        # Streams never end on their own: uvicorn cuts them after timeout_graceful_shutdown.
        # If shutting down sticks anyway, leave regardless so Docker can start it again.
        backstop = threading.Timer(30, os._exit, (restart.EXIT_CODE,))
        backstop.daemon = True  # doesn't hold up a normal exit
        backstop.start()

    restart.stopper = stop  # the admin page's Restart button (restart.py)
    # The TVs' server owns startup and shutdown (lifespan); the others start once it's up.
    first = asyncio.create_task(tvs.serve())
    while not tvs.started and not first.done():
        await asyncio.sleep(0.05)
    others = [asyncio.create_task(x.serve()) for x in (browsers, apps)]
    preparing = asyncio.create_task(asyncio.to_thread(clips.prepare))  # noqa: F841 (kept, or it may be dropped)
    done, _ = await asyncio.wait({first, *others}, return_when=asyncio.FIRST_COMPLETED)
    for server in everyone:
        server.should_exit = True
    await asyncio.gather(first, *others, return_exceptions=True)
    for t in done:
        t.result()


if __name__ == "__main__":
    asyncio.run(main())
    if restart.requested:
        raise SystemExit(restart.EXIT_CODE)  # Docker starts it again
