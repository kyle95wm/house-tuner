"""Run the server: the TVs' port (8787, the pinned certificate) and the browsers' port
(8789, the certificate signed by House Tuner Home) in one process, so both share the
stream slots and proxy, which live in memory."""

from __future__ import annotations

import asyncio
import os
import threading

import uvicorn

from . import restart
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
    def stop() -> None:
        tvs.should_exit = browsers.should_exit = True
        # Streams never end on their own: uvicorn cuts them after timeout_graceful_shutdown.
        # If shutting down sticks anyway, leave regardless so Docker can start it again.
        backstop = threading.Timer(30, os._exit, (restart.EXIT_CODE,))
        backstop.daemon = True  # doesn't hold up a normal exit
        backstop.start()

    restart.stopper = stop  # the admin page's Restart button (restart.py)
    # The TVs' server owns startup and shutdown (lifespan); the browsers' starts once it's up.
    first = asyncio.create_task(tvs.serve())
    while not tvs.started and not first.done():
        await asyncio.sleep(0.05)
    second = asyncio.create_task(browsers.serve())
    done, _ = await asyncio.wait({first, second}, return_when=asyncio.FIRST_COMPLETED)
    tvs.should_exit = browsers.should_exit = True
    await asyncio.gather(first, second, return_exceptions=True)
    for t in done:
        t.result()


if __name__ == "__main__":
    asyncio.run(main())
    if restart.requested:
        raise SystemExit(restart.EXIT_CODE)  # Docker starts it again
