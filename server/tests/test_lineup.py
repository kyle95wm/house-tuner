from sqlalchemy import select

from app.db import session_scope
from app.models import Source, SourceCategory, SourceChannel

from .conftest import XTREAM_SOURCE
from .test_devices import TV, paired_headers

M3U_SOURCE = {**XTREAM_SOURCE, "name": "Second", "type": "m3u",
              "url": "http://provider.test/playlist.m3u", "username": "", "password": ""}


def ids(s, model, **where):
    stmt = select(model)
    for k, v in where.items():
        stmt = stmt.where(getattr(model, k) == v)
    return s.scalars(stmt).all()


def channel_id(external_id: str) -> int:
    with session_scope() as s:
        return s.scalar(select(SourceChannel.id).where(SourceChannel.external_id == external_id))


def category(name: str) -> SourceCategory:
    with session_scope() as s:
        return s.scalar(select(SourceCategory).where(SourceCategory.name == name))


def source(name: str) -> Source:
    with session_scope() as s:
        return s.scalar(select(Source).where(Source.name == name))


def lineup(admin, headers):
    r = admin.get("/api/v1/lineup", headers=headers)
    assert r.status_code == 200
    return r.json()


def test_provider_channels_appear_automatically(admin, provider):
    provider.streams[0]["num"] = 10  # provider numbering is used when present
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    data = lineup(admin, headers)

    (prov,) = data["providers"]
    assert prov["name"] == "Main"
    assert [c["name"] for c in prov["categories"]] == ["News", "Sports"]
    by_id = {c["id"]: c for c in data["channels"]}
    news = prov["categories"][0]["channel_ids"]
    assert [by_id[i]["name"] for i in news] == ["News One", "News Two"]
    assert by_id[news[0]]["number"] == 10      # start 1 + provider num 10 - 1
    assert by_id[news[1]]["number"] == 2       # start 1 + position 1
    assert by_id[news[0]]["catchup_days"] == 7
    assert by_id[news[0]]["epg_id"] == ""  # no guide fetched yet

    # Only the global Favourites exists, empty, at the top.
    assert [(f["label"], f["builtin"]) for f in data["favourites"]] == [("Favourites", "favourites")]


def test_second_source_gets_its_own_number_block(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    admin.post_form("/admin/sources/new", M3U_SOURCE)
    assert source("Main").number_start == 1
    assert source("Second").number_start == 1001
    data = lineup(admin, paired_headers(admin))
    assert [p["name"] for p in data["providers"]] == ["Main", "Second"]
    numbers = sorted(c["number"] for c in data["channels"] if c["source_id"] == source("Second").id)
    assert numbers == [1001, 1002, 1003]


def test_excluding_categories_and_channels(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    src = source("Main")
    v1 = admin.get("/api/v1/lineup/version", headers=headers).json()["version"]

    # Untick Sports: only News stays included.
    admin.post_form(f"/admin/sources/{src.id}/categories",
                    {"action": "save", "included": [str(category("News").id)]})
    data = lineup(admin, headers)
    assert data["version"] > v1
    assert [c["name"] for c in data["providers"][0]["categories"]] == ["News"]
    assert {c["name"] for c in data["channels"]} == {"News One", "News Two"}

    # Hide one channel inside News.
    one, two = channel_id("101"), channel_id("102")
    admin.post_form(f"/admin/sources/{src.id}/channels",
                    {"shown": [str(one), str(two)], "included": [str(one)]})
    assert {c["name"] for c in lineup(admin, headers)["channels"]} == {"News One"}

    # Exclusions survive a refresh.
    admin.post_form(f"/admin/sources/{src.id}/refresh")
    assert {c["name"] for c in lineup(admin, headers)["channels"]} == {"News One"}

    admin.post_form(f"/admin/sources/{src.id}/categories", {"action": "include_all"})
    assert {c["name"] for c in lineup(admin, headers)["channels"]} == {"News One", "Sports One"}


def test_new_categories_follow_the_source_setting(admin, provider):
    admin.post_form("/admin/sources/new", {**XTREAM_SOURCE, "new_categories": "exclude"})
    headers = paired_headers(admin)
    # Everything is included on the first refresh even with "exclude".
    assert len(lineup(admin, headers)["channels"]) == 3

    provider.categories.append({"category_id": "3", "category_name": "Adult"})
    provider.streams.append({"stream_id": 301, "name": "Late Night", "category_id": "3"})
    admin.post_form(f"/admin/sources/{source('Main').id}/refresh")
    assert category("Adult").excluded is True
    assert "Late Night" not in {c["name"] for c in lineup(admin, headers)["channels"]}


def test_favourite_groups_from_a_tv(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    admin.post_form("/admin/sources/new", M3U_SOURCE)
    headers = paired_headers(admin)
    main, second = source("Main"), source("Second")

    r = admin.post("/api/v1/favourites", json={"name": "Sports", "source_id": main.id}, headers=headers)
    assert r.status_code == 200
    sports = r.json()["id"]
    sports_one = channel_id("201")
    assert admin.put(f"/api/v1/favourites/{sports}/channels/{sports_one}", headers=headers).status_code == 200

    # A provider group only takes its own provider's channels.
    with session_scope() as s:
        kids = s.scalar(select(SourceChannel.id).where(SourceChannel.name == "Kids One"))
    r = admin.put(f"/api/v1/favourites/{sports}/channels/{kids}", headers=headers)
    assert r.status_code == 400

    # The global Favourites takes any provider's channels.
    fav = lineup(admin, headers)["favourites"][0]
    assert fav["builtin"] == "favourites"
    for cid in (kids, sports_one):
        assert admin.put(f"/api/v1/favourites/{fav['id']}/channels/{cid}", headers=headers).status_code == 200

    admin.post("/api/v1/favourites", json={"name": "Kids", "source_id": second.id}, headers=headers)
    data = lineup(admin, headers)
    assert [(f["label"], f["channel_ids"]) for f in data["favourites"]] == [
        ("Favourites", [kids, sports_one]),
        ("Main · Sports", [sports_one]),
        ("Second · Kids", []),
    ]

    # Hidden channels drop out of favourites on the TVs, and come back when included.
    admin.post_form(f"/admin/sources/{main.id}/categories",
                    {"action": "save", "included": [str(category("News").id)]})
    assert lineup(admin, headers)["favourites"][1]["channel_ids"] == []

    # The global list can't be deleted; custom groups can.
    assert admin.delete(f"/api/v1/favourites/{fav['id']}", headers=headers).status_code == 403
    assert admin.delete(f"/api/v1/favourites/{sports}", headers=headers).status_code == 200
    assert len(lineup(admin, headers)["favourites"]) == 2


def test_managing_favourite_groups_from_a_tv(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    main = source("Main").id
    a = admin.post("/api/v1/favourites", json={"name": "A", "source_id": main}, headers=headers).json()["id"]
    b = admin.post("/api/v1/favourites", json={"name": "B", "source_id": main}, headers=headers).json()["id"]

    def labels():
        return [f["label"] for f in lineup(admin, headers)["favourites"]]

    # Groups move within their provider; moving past either end does nothing.
    assert admin.post(f"/api/v1/favourites/{b}/move", json={"delta": -1}, headers=headers).status_code == 200
    assert labels() == ["Favourites", "Main · B", "Main · A"]
    admin.post(f"/api/v1/favourites/{b}/move", json={"delta": -1}, headers=headers)
    assert labels() == ["Favourites", "Main · B", "Main · A"]
    assert admin.post(f"/api/v1/favourites/{b}/move", json={"delta": 5}, headers=headers).status_code == 422

    # Rename; the built-in list keeps its name.
    assert admin.patch(f"/api/v1/favourites/{a}", json={"name": "News"}, headers=headers).status_code == 200
    assert "Main · News" in labels()
    fav = lineup(admin, headers)["favourites"][0]["id"]
    assert admin.patch(f"/api/v1/favourites/{fav}", json={"name": "Mine"}, headers=headers).status_code == 403

    # Channels move within a group.
    one, two = channel_id("101"), channel_id("102")
    for cid in (one, two):
        admin.put(f"/api/v1/favourites/{a}/channels/{cid}", headers=headers)
    admin.post(f"/api/v1/favourites/{a}/channels/{two}/move", json={"delta": -1}, headers=headers)
    group = next(f for f in lineup(admin, headers)["favourites"] if f["id"] == a)
    assert group["channel_ids"] == [two, one]


def test_deleting_a_source_removes_its_favourite_groups(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    main = source("Main")
    admin.post("/api/v1/favourites", json={"name": "Sports", "source_id": main.id}, headers=headers)
    admin.post_form(f"/admin/sources/{main.id}/delete", {"confirm": "on"})
    data = lineup(admin, headers)
    assert data["providers"] == [] and data["channels"] == []
    assert [f["label"] for f in data["favourites"]] == ["Favourites"]


def test_admin_pages_render(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    paired_headers(admin)
    src = source("Main")
    admin.post_form("/admin/favourites", {"name": "Sports", "source_id": str(src.id)})
    with session_scope() as s:
        from app.models import FavGroup
        gid = s.scalar(select(FavGroup.id).where(FavGroup.name == "Sports"))
    admin.post_form(f"/admin/favourites/{gid}", {"action": "add", "channel_id": str(channel_id("201"))})
    for path in [
        "/admin",
        "/admin/sources",
        "/admin/sources/new",
        f"/admin/sources/{src.id}/edit",
        f"/admin/sources/{src.id}/categories",
        f"/admin/sources/{src.id}/channels",
        f"/admin/sources/{src.id}/channels?category={category('News').id}&q=one",
        "/admin/favourites",
        f"/admin/favourites/{gid}",
        f"/admin/favourites/{gid}?q=news",
        "/admin/devices",
        "/admin/settings",
    ]:
        r = admin.get(path)
        assert r.status_code == 200, path
    assert 'id="fav-editor"' in admin.get(f"/admin/favourites/{gid}").text
    assert "Sports One" in [m["name"] for m in admin.get(f"/admin/favourites/{gid}/data").json()["members"]]
    assert TV["model"] in admin.get("/admin/devices").text


def test_admin_requires_login_and_csrf(client):
    r = client.get("/admin/sources")
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    r = client.post("/admin/login", data={"password": "test-admin-pw"})
    assert r.status_code == 400  # no CSRF token


def test_number_blocks_follow_the_channels_in_use(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    admin.post_form("/admin/sources/new", M3U_SOURCE)
    main, second = source("Main"), source("Second")
    assert (main.number_start, second.number_start) == (1, 1001)
    page = admin.get("/admin/sources").text
    assert "Clashes" not in page

    # Moving the second source onto the first one's numbers is flagged on the Sources page.
    form = {**M3U_SOURCE, "number_start": "2"}
    admin.post_form(f"/admin/sources/{second.id}/edit", form)
    assert "Clashes with Main" in admin.get("/admin/sources").text


def test_lineup_is_compressed(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = {**paired_headers(admin), "Accept-Encoding": "gzip"}
    r = admin.get("/api/v1/lineup", headers=headers)
    assert r.status_code == 200
    assert r.json()["channels"]


def test_folders_hold_a_providers_groups(admin, provider):
    from app.models import FavGroup
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    admin.post_form("/admin/sources/new", M3U_SOURCE)
    headers = paired_headers(admin)
    main, second = source("Main"), source("Second")
    admin.post_form("/admin/favourites", {"name": "News", "source_id": str(main.id), "kind": "group"})
    admin.post_form("/admin/favourites", {"name": "Sports", "source_id": str(main.id), "kind": "folder"})
    with session_scope() as s:
        folder = s.scalar(select(FavGroup).where(FavGroup.folder.is_(True))).id
    r = admin.post_form("/admin/favourites", {"name": "Teams", "source_id": str(main.id), "kind": "group", "parent_id": str(folder)})
    teams = int(r.headers["location"].rsplit("/", 1)[1])
    admin.post_form("/admin/favourites", {"name": "SN+", "source_id": str(main.id), "kind": "group", "parent_id": str(folder)})
    for cid in ("201", "101"):
        assert admin.put(f"/api/v1/favourites/{teams}/channels/{channel_id(cid)}", headers=headers).status_code == 200
    favs = lineup(admin, headers)["favourites"]
    # Each folder is followed by its groups; older apps see the folder as one list of them all.
    assert [(f["label"], f["folder"], f["parent_id"]) for f in favs] == [
        ("Favourites", False, None), ("Main · News", False, None), ("Main · Sports", True, None),
        ("Main · Teams", False, folder), ("Main · SN+", False, folder),
    ]
    assert favs[2]["channel_ids"] == [channel_id("201"), channel_id("101")]
    # A folder holds groups, not channels; and only its own provider's groups.
    r = admin.put(f"/api/v1/favourites/{folder}/channels/{channel_id('101')}", headers=headers)
    assert r.status_code == 400
    r = admin.post_form("/admin/favourites", {"name": "Kids", "source_id": str(second.id), "kind": "group", "parent_id": str(folder)})
    assert "own provider" in admin.get(r.headers["location"]).text
    # The admin pages show it.
    page = admin.get("/admin/favourites").text
    assert "folder" in page and "2 groups" in page
    assert "In this folder" in admin.get(f"/admin/favourites/{folder}").text
    # Moving within the folder; deleting the folder keeps its groups, at the top.
    sn = favs[4]["id"]
    admin.post(f"/api/v1/favourites/{sn}/move", json={"delta": -1}, headers=headers)
    assert [f["name"] for f in lineup(admin, headers)["favourites"]][3:] == ["SN+", "Teams"]
    assert admin.delete(f"/api/v1/favourites/{folder}", headers=headers).status_code == 200
    favs = lineup(admin, headers)["favourites"]
    assert {f["id"]: f["parent_id"] for f in favs}[sn] is None and len(favs) == 4
