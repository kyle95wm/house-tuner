"""Each account's own favourites: shown only on the TVs assigned to it (and its browsers),
while every other TV keeps the household's. Owners manage everyone's in the admin UI."""
from sqlalchemy import select

from app.db import session_scope
from app.models import Device, FavGroup, User

from .conftest import XTREAM_SOURCE, csrf_of
from .test_accounts import add_user, login, post
from .test_devices import TV, paired_headers
from .test_lineup import channel_id, lineup, source

KITCHEN = {"device_id": "4f1c2b9e-0000-4000-8000-000000000002", "claim_secret": "claim-secret-kitchen-tv01"}


def household_with_lists(admin):
    """A source, a household Sports group with one channel, and News One in Favourites."""
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    with session_scope() as s:
        main = s.scalar(select(FavGroup).where(FavGroup.builtin == "favourites")).id
    admin.post_form(f"/admin/favourites/{main}", {"action": "add", "channel_id": channel_id("101")})
    r = admin.post_form("/admin/favourites", {"name": "Sports", "source_id": source("Main").id, "kind": "group"})
    sports = int(r.headers["location"].rsplit("/", 1)[1])
    admin.post_form(f"/admin/favourites/{sports}", {"action": "add", "channel_id": channel_id("201")})


def fav_names(data) -> list[tuple[str, list[int]]]:
    return [(f["label"], f["channel_ids"]) for f in data["favourites"]]


def assign(admin, device_id: str, user_id: int | None, name="TV"):
    r = admin.post_form(f"/admin/devices/{device_id}",
                        {"action": "save", "name": name, "priority": "50", "user_id": str(user_id or "")})
    assert r.status_code == 303


def give_lists(admin, uid: int, start="copy"):
    r = admin.post_form("/admin/favourites/accounts", {"action": "add", "user_id": str(uid), "start": start})
    assert r.status_code == 303


def test_an_assigned_tv_shows_only_its_persons_lists(admin, provider):
    household_with_lists(admin)
    dad = add_user(admin, "dad", "family")
    living = paired_headers(admin)
    kitchen = paired_headers(admin, **KITCHEN)
    before = fav_names(lineup(admin, living))

    assign(admin, KITCHEN["device_id"], dad, "Kitchen")  # no lists yet: starts as a copy
    assert fav_names(lineup(admin, kitchen)) == before
    assert fav_names(lineup(admin, living)) == before
    dads = {f["label"]: f["id"] for f in lineup(admin, kitchen)["favourites"]}
    household = {f["label"]: f["id"] for f in lineup(admin, living)["favourites"]}
    assert set(dads.values()).isdisjoint(household.values())  # copies, not the same lists
    assert lineup(admin, kitchen)["favourites"][0]["builtin"] == "favourites"  # what the app expects

    # Changes on Dad's TV stay on Dad's lists.
    r = admin.post("/api/v1/favourites", json={"name": "Golf", "source_id": source("Main").id}, headers=kitchen)
    golf = r.json()["id"]
    admin.delete(f"/api/v1/favourites/{dads['Favourites']}/channels/{channel_id('101')}", headers=kitchen)
    assert "Main · Golf" in [f["label"] for f in lineup(admin, kitchen)["favourites"]]
    assert fav_names(lineup(admin, living)) == before
    with session_scope() as s:
        assert s.get(FavGroup, golf).user_id == dad

    # Neither TV can reach the other's lists, even by id.
    for tv, gid in ((living, dads["Main · Sports"]), (kitchen, household["Main · Sports"])):
        assert admin.put(f"/api/v1/favourites/{gid}/channels/{channel_id('102')}", headers=tv).status_code == 404
        assert admin.delete(f"/api/v1/favourites/{gid}", headers=tv).status_code == 404

    # Back to the household: Dad keeps his lists for later.
    assign(admin, KITCHEN["device_id"], None, "Kitchen")
    assert fav_names(lineup(admin, kitchen)) == before
    with session_scope() as s:
        assert s.scalars(select(FavGroup).where(FavGroup.user_id == dad)).all()


def test_moving_the_household_lists_to_someone(admin, provider):
    household_with_lists(admin)
    dad = add_user(admin, "dad", "family")
    living = paired_headers(admin)
    before = fav_names(lineup(admin, living))
    give_lists(admin, dad, "move")

    assert fav_names(lineup(admin, living)) == [("Favourites", [])]  # the main list always stays
    page = admin.get(f"/admin/favourites?account={dad}").text
    assert "Sports" in page and "Remove Dad's own lists" in page
    assign(admin, TV["device_id"], dad, "Living Room")
    assert fav_names(lineup(admin, living)) == before


def test_starting_empty_and_removing(admin, provider):
    household_with_lists(admin)
    dad = add_user(admin, "dad", "family")
    give_lists(admin, dad, "empty")
    living = paired_headers(admin)
    assign(admin, TV["device_id"], dad, "Living Room")
    assert fav_names(lineup(admin, living)) == [("Favourites", [])]

    r = admin.post_form("/admin/favourites/accounts", {"action": "remove", "user_id": str(dad)})
    assert r.headers["location"] == "/admin/favourites"
    assert ("Main · Sports", [channel_id("201")]) in fav_names(lineup(admin, living))
    with session_scope() as s:
        assert s.get(Device, TV["device_id"]).user_id is None
        assert not s.scalars(select(FavGroup).where(FavGroup.user_id == dad)).all()


def test_who_can_manage_which_lists(admin, provider):
    household_with_lists(admin)
    dad = add_user(admin, "dad", "family")
    mum = add_user(admin, "mum", "family")
    give_lists(admin, dad)
    give_lists(admin, mum)
    with session_scope() as s:
        mums_main = s.scalar(select(FavGroup).where(FavGroup.builtin == f"favourites:{mum}")).id
        dads_main = s.scalar(select(FavGroup).where(FavGroup.builtin == f"favourites:{dad}")).id

    d = login(admin.app, "dad", "family-pass-1")
    assert d.get("/admin/favourites").status_code == 200  # the household's
    own = d.get(f"/admin/favourites?account={dad}")
    assert own.status_code == 200 and "Your own lists. Your TVs and browsers" in own.text  # their own, as "your"
    assert d.get(f"/admin/favourites?account={mum}").status_code == 403
    assert d.get(f"/admin/favourites/{mums_main}").status_code == 403
    assert d.get(f"/admin/favourites/{mums_main}/data").status_code == 403
    assert d.get(f"/admin/favourites/{dads_main}/data").status_code == 200
    r = d.post(f"/admin/favourites/{mums_main}/members", json={"channel_ids": [channel_id("102")], "on": True},
               headers={"X-CSRF": csrf_of(d, "/admin/account")})
    assert r.status_code == 403
    assert post(d, "/admin/favourites/accounts", {"action": "remove", "user_id": str(mum)}).status_code == 403
    tabs = d.get("/admin/favourites").text
    assert f"?account={dad}" in tabs and f"?account={mum}" not in tabs

    # The owner sees and manages everyone's.
    theirs = admin.get(f"/admin/favourites?account={mum}")
    assert theirs.status_code == 200 and "Your own lists" not in theirs.text
    assert admin.get(f"/admin/favourites/{mums_main}").status_code == 200


def test_browsers_follow_their_signed_in_account(admin, provider):
    household_with_lists(admin)
    dad = add_user(admin, "dad", "family")
    d = login(admin.app, "dad", "family-pass-1")
    household = [f["label"] for f in d.get("/watch/api/lists").json()["favourites"]]
    assert household == ["Favourites", "Main · Sports"]

    give_lists(admin, dad, "empty")
    r = admin.post_form("/admin/favourites", {"name": "Dad's news", "source_id": source("Main").id,
                                              "kind": "group", "account": str(dad)})
    gid = int(r.headers["location"].rsplit("/", 1)[1])
    admin.post_form(f"/admin/favourites/{gid}", {"action": "add", "channel_id": channel_id("102")})

    assert [f["label"] for f in d.get("/watch/api/lists").json()["favourites"]] == ["Main · Dad's news"]
    assert [f["label"] for f in admin.get("/watch/api/lists").json()["favourites"]] == household  # the owner's own browser
    with session_scope() as s:
        household_sports = s.scalar(select(FavGroup).where(FavGroup.name == "Sports", FavGroup.user_id.is_(None))).id
    assert d.get(f"/watch/api/channels?favourites={household_sports}").status_code == 404
    assert d.get(f"/watch/api/channels?favourites={gid}").status_code == 200


def test_deleting_an_account_deletes_its_lists(admin, provider):
    household_with_lists(admin)
    dad = add_user(admin, "dad", "family")
    living = paired_headers(admin)
    assign(admin, TV["device_id"], dad, "Living Room")
    admin.post_form(f"/admin/users/{dad}", {"action": "delete"})
    with session_scope() as s:
        assert s.get(User, dad) is None
        assert not s.scalars(select(FavGroup).where(FavGroup.user_id == dad)).all()
        assert s.get(Device, TV["device_id"]).user_id is None
    assert ("Main · Sports", [channel_id("201")]) in fav_names(lineup(admin, living))


def test_devices_page_shows_and_saves_the_assignment(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    dad = add_user(admin, "dad", "family")
    paired_headers(admin)
    page = admin.get("/admin/devices").text
    assert "Dad — no lists yet; they start empty" in page  # nothing in the household's lists to copy
    with session_scope() as s:
        main = s.scalar(select(FavGroup).where(FavGroup.builtin == "favourites")).id
    admin.post_form(f"/admin/favourites/{main}", {"action": "add", "channel_id": channel_id("101")})
    assert "Dad — no lists yet; they start as a copy of Household" in admin.get("/admin/devices").text
    assign(admin, TV["device_id"], dad, "Living Room")
    page = admin.get("/admin/devices").text
    assert f'<option value="{dad}" selected>Dad</option>' in page



def drop_favourites_permission(admin, uid: int):
    r = admin.post_form(f"/admin/users/{uid}", {"action": "save", "name": "Dad", "active": "1",
                                                **{f"perm_{p}": "on" for p in ("watch", "now_playing", "stop_streams", "vpn")}})
    assert r.status_code == 303
    with session_scope() as s:
        assert "favourites" not in s.get(User, uid).permissions


def test_own_lists_need_no_permission_but_the_households_do(admin, provider):
    household_with_lists(admin)
    dad = add_user(admin, "dad", "family")
    drop_favourites_permission(admin, dad)
    d = login(admin.app, "dad", "family-pass-1")

    # No lists of his own yet: no Favourites at all.
    assert 'href="/admin/favourites"' not in d.get("/admin").text
    assert d.get("/admin/favourites").status_code == 403

    give_lists(admin, dad)
    assert 'href="/admin/favourites"' in d.get("/admin").text
    r = d.get("/admin/favourites")
    assert r.status_code == 303 and r.headers["location"] == f"/admin/favourites?account={dad}"
    page = d.get(f"/admin/favourites?account={dad}").text
    assert "Sports" in page and ">Household</a>" not in page

    # His own: create, fill, edit.
    r = post(d, "/admin/favourites", {"name": "Golf", "source_id": source("Main").id, "kind": "group", "account": str(dad)})
    golf = int(r.headers["location"].rsplit("/", 1)[1])
    assert d.get(f"/admin/favourites/{golf}").status_code == 200
    r = d.post(f"/admin/favourites/{golf}/members", json={"channel_ids": [channel_id("101")], "on": True},
               headers={"X-CSRF": csrf_of(d, "/admin/account")})
    assert r.status_code == 200 and r.json()["changed"] == 1

    # The household's: no.
    with session_scope() as s:
        sports = s.scalar(select(FavGroup).where(FavGroup.name == "Sports", FavGroup.user_id.is_(None))).id
    assert d.get(f"/admin/favourites/{sports}").status_code == 403
    assert d.get(f"/admin/favourites/{sports}/data").status_code == 403
    assert post(d, f"/admin/favourites/{sports}", {"action": "delete"}).status_code == 403
    assert post(d, "/admin/favourites", {"name": "X", "source_id": source("Main").id, "kind": "group"}).status_code == 403
    with session_scope() as s:
        assert s.get(FavGroup, sports) is not None
        assert s.scalar(select(FavGroup).where(FavGroup.name == "X")) is None


def test_your_own_lists_are_described_as_yours(admin, provider):
    household_with_lists(admin)
    with session_scope() as s:
        me = s.scalar(select(User).where(User.owner.is_(True))).id
    give_lists(admin, me)
    page = admin.get(f"/admin/favourites?account={me}").text
    assert "You now have your own lists, copied from the household&#39;s" in page
    assert "Your own lists." in page and "New favourite group for" not in page
    admin.post_form("/admin/favourites/accounts", {"user_id": str(me), "action": "remove"})
    page = admin.get("/admin/favourites").text
    assert "Deleted your own lists" in page and "Your TVs and browsers show the household&#39;s again" in page


def test_the_web_player_says_which_provider_a_favourite_is_from(admin, provider):
    household_with_lists(admin)
    with session_scope() as s:
        main = s.scalar(select(FavGroup).where(FavGroup.builtin == "favourites")).id
        sports = s.scalar(select(FavGroup).where(FavGroup.name == "Sports")).id
    # Favourites can hold any provider's channels, so each one says whose it is...
    chans = admin.get(f"/watch/api/channels?favourites={main}").json()["channels"]
    assert [(c["name"], c["provider"]) for c in chans] == [("News One", "Main")]
    # ...but a list of one provider's channels already says so in its name.
    chans = admin.get(f"/watch/api/channels?favourites={sports}").json()["channels"]
    assert chans and all("provider" not in c for c in chans)
