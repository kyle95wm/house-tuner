"""The favourites editor's API: browse, add, add all, remove, reorder."""

from app.db import session_scope
from app.models import FavGroup, Source
from sqlalchemy import select

from .conftest import XTREAM_SOURCE, csrf_of
from .test_lineup import category, channel_id


def _setup(admin):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    with session_scope() as s:
        sid = s.scalar(select(Source.id))
    admin.post_form("/admin/favourites", {"name": "Evening", "source_id": str(sid)})
    with session_scope() as s:
        gid = s.scalar(select(FavGroup.id).where(FavGroup.name == "Evening"))
    return gid, sid, {"X-CSRF": csrf_of(admin, "/admin/settings")}


def test_browse_add_reorder_and_remove(admin, provider):
    gid, sid, h = _setup(admin)
    base = f"/admin/favourites/{gid}"

    cats = admin.get(f"{base}/categories?source_id={sid}").json()
    assert [(c["name"], c["count"]) for c in cats] == [("News", 2), ("Sports", 1)]

    news = admin.get(f"{base}/channels?source_id={sid}&category_id={category('News').id}").json()
    assert [c["name"] for c in news] == ["News One", "News Two"]
    assert news[0]["logo"] == "http://logos.test/n1.png" and not news[0]["in_group"]
    assert admin.get(f"{base}/channels?source_id={sid}").json() == []  # nothing picked yet
    assert [c["name"] for c in admin.get(f"{base}/channels?source_id={sid}&q=one").json()] == ["News One", "Sports One"]

    # "Add all" in News, then one more from a search.
    r = admin.post(f"{base}/members", json={"channel_ids": [c["id"] for c in news], "on": True}, headers=h)
    assert r.json()["changed"] == 2
    r = admin.post(f"{base}/members", json={"channel_ids": [channel_id("201")], "on": True}, headers=h)
    assert [m["name"] for m in r.json()["members"]] == ["News One", "News Two", "Sports One"]
    assert admin.get(f"{base}/channels?source_id={sid}&q=sports").json()[0]["in_group"]

    r = admin.post(f"{base}/members/{channel_id('201')}/move", json={"delta": -1}, headers=h)
    assert [m["name"] for m in r.json()["members"]] == ["News One", "Sports One", "News Two"]

    r = admin.post(f"{base}/members", json={"channel_ids": [channel_id("101")], "on": False}, headers=h)
    assert [m["name"] for m in r.json()["members"]] == ["Sports One", "News Two"]



def test_changes_need_the_csrf_token(admin, provider):
    gid, _, _ = _setup(admin)
    r = admin.post(f"/admin/favourites/{gid}/members", json={"channel_ids": [channel_id("101")], "on": True})
    assert r.status_code == 400
