"""In-app updates for paired TVs (the plain-HTTP install page is only for first installs).

    GET /api/v1/app/latest          -> {version_code, version_name, size, sha256, url} or 204
    GET /api/v1/app/apk/{code}      -> the APK (the app checks size and sha256, then
                                       Android checks it's signed with the same key)
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.responses import FileResponse

from .. import releases
from ..auth import current_device
from ..models import Device

router = APIRouter(prefix="/api/v1/app", tags=["app"], dependencies=[Depends(current_device)])

# The app this server publishes. Another app (which sends its own name in X-App-Package) can't
# install these APKs, so it isn't offered them. Older apps send no name: they're this one.
PACKAGE = "io.github.kyle95wm.housetuner"


@router.get("/latest")
def latest(device: Device = Depends(current_device), x_app_package: str = Header(default="")):
    if x_app_package and x_app_package != PACKAGE:
        return Response(status_code=204)
    r = releases.latest()
    if r is None:
        return Response(status_code=204)
    return {
        "version_code": r.version_code,
        "version_name": r.version_name,
        "size": r.size,
        "sha256": r.sha256,
        "url": f"/api/v1/app/apk/{r.version_code}",
        "auto_install": bool(device.auto_update),
    }


@router.get("/apk/{code}")
def apk(code: int):
    r = releases.by_code(code)  # the same file /latest described, if two share a code
    if r is None:
        raise HTTPException(404, {"reason": "no_such_version"})
    return FileResponse(r.path, media_type="application/vnd.android.package-archive")
