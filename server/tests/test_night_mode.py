"""Night Mode: set per category and per channel on the admin page, sent to the TVs in the
lineup for the TVs to apply."""

import pytest

from app import nightmode

from .conftest import XTREAM_SOURCE
from .test_devices import paired_headers
from .test_lineup import category, channel_id, lineup, source


def night_of(data) -> dict[str, bool]:
    return {c["name"]: c.get("night_mode", False) for c in data["channels"]}


def test_off_everywhere_by_default_with_silora_values(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    data = lineup(admin, paired_headers(admin))
    assert not any("night_mode" in c for c in data["channels"])  # only sent where it's on
    assert data["night_mode"] == {
        "compressor_threshold_db": -34, "compressor_ratio": 4, "compressor_knee_db": 6,
        "compressor_attack_ms": 30, "compressor_release_ms": 300, "compressor_makeup_gain_db": 15,
        "limiter_threshold_db": -3, "limiter_ratio": 10, "limiter_attack_ms": 1, "limiter_release_ms": 60,
    }


def test_a_category_turns_it_on_and_a_channel_can_differ(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    src, news, sports = source("Main"), category("News"), category("Sports")
    v1 = lineup(admin, headers)["version"]

    admin.post_form(f"/admin/sources/{src.id}/categories",
                    {"action": "save", "included": [str(news.id), str(sports.id)], f"night_{news.id}": "on"})
    data = lineup(admin, headers)
    assert data["version"] > v1
    assert night_of(data) == {"News One": True, "News Two": True, "Sports One": False}

    # News Two off on its own, Sports One on on its own; News One left as its category.
    one, two, sport = channel_id("101"), channel_id("102"), channel_id("201")
    admin.post_form(f"/admin/sources/{src.id}/channels", {
        "shown": [str(one), str(two), str(sport)], "included": [str(one), str(two), str(sport)],
        f"night_{one}": "", f"night_{two}": "off", f"night_{sport}": "on",
    })
    assert night_of(lineup(admin, headers)) == {"News One": True, "News Two": False, "Sports One": True}

    # The category back to "as source" (off): News One follows it, the channels set on their own don't.
    admin.post_form(f"/admin/sources/{src.id}/categories",
                    {"action": "save", "included": [str(news.id), str(sports.id)], f"night_{news.id}": ""})
    assert night_of(lineup(admin, headers)) == {"News One": False, "News Two": False, "Sports One": True}

    page = admin.get("/admin/night-mode").text.split("Channels set on their own")[1]
    assert "News Two" in page and "Sports One" in page and "News One" not in page

    # Showing or hiding all keeps the Night Mode choices.
    admin.post_form(f"/admin/sources/{src.id}/categories",
                    {"action": "save", "included": [str(news.id), str(sports.id)], f"night_{news.id}": "on"})
    admin.post_form(f"/admin/sources/{src.id}/categories", {"action": "include_all"})
    assert night_of(lineup(admin, headers))["News One"] is True


def test_a_whole_source_and_what_overrides_it(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    src, news, sports = source("Main"), category("News"), category("Sports")
    both = [str(news.id), str(sports.id)]
    assert source("Main").night_mode is False and news.night_mode is None  # new: off, follows source

    admin.post_form(f"/admin/sources/{src.id}/categories", {"action": "save", "included": both, "source_night": "on"})
    assert set(night_of(lineup(admin, headers)).values()) == {True}
    assert "Night Mode" in admin.get("/admin/sources").text

    # Sports off within the source; News One off on its own; News Two follows.
    admin.post_form(f"/admin/sources/{src.id}/categories",
                    {"action": "save", "included": both, "source_night": "on", f"night_{sports.id}": "off"})
    one = channel_id("101")
    admin.post_form(f"/admin/sources/{src.id}/channels", {"shown": [str(one)], "included": [str(one)], f"night_{one}": "off"})
    assert night_of(lineup(admin, headers)) == {"News One": False, "News Two": True, "Sports One": False}
    page = admin.get(f"/admin/sources/{src.id}/channels").text
    assert "As category (on)" in page and "As category (off)" in page
    assert "As source (on)" in admin.get(f"/admin/sources/{src.id}/categories").text
    nm = admin.get("/admin/night-mode").text
    assert "Sources with Night Mode" in nm and "source on" in nm

    # Show all / hide all leave Night Mode alone; unticking the source turns it off.
    admin.post_form(f"/admin/sources/{src.id}/categories", {"action": "include_all"})
    assert night_of(lineup(admin, headers))["News Two"] is True
    admin.post_form(f"/admin/sources/{src.id}/categories", {"action": "save", "included": both})
    assert night_of(lineup(admin, headers)) == {"News One": False, "News Two": False, "Sports One": False}


def test_values_are_tuned_on_the_night_mode_page(admin, provider):
    admin.post_form("/admin/sources/new", XTREAM_SOURCE)
    headers = paired_headers(admin)
    v1 = lineup(admin, headers)["version"]
    form = {c.key: str(c.default) for c in nightmode.CONTROLS}
    # Snapped to the nearest step offered.
    r = admin.post_form("/admin/night-mode", {**form, "compressor_threshold_db": "-41", "limiter_ratio": "13"})
    assert r.status_code == 303
    data = lineup(admin, headers)
    assert data["version"] > v1
    assert data["night_mode"]["compressor_threshold_db"] in (-40, -42)
    assert data["night_mode"]["limiter_ratio"] == 15
    assert data["night_mode"]["compressor_ratio"] == 4

    page = admin.get("/admin/night-mode")
    assert page.status_code == 200 and "Compressor and limiter" in page.text

    admin.post_form("/admin/night-mode", {"action": "reset"})
    assert lineup(admin, headers)["night_mode"] == nightmode.DEFAULTS


def test_unreadable_stored_values_fall_back_to_the_defaults(admin):
    from app.db import session_scope, set_setting

    with session_scope() as s:
        set_setting(s, nightmode.SETTING, "not json")
    with session_scope() as s:
        assert nightmode.params(s) == nightmode.DEFAULTS
    with session_scope() as s:
        set_setting(s, nightmode.SETTING, '{"compressor_ratio": 7, "nonsense": 1}')
    with session_scope() as s:
        assert nightmode.params(s) == {**nightmode.DEFAULTS, "compressor_ratio": 6}



@pytest.mark.parametrize("not_null", [True, False])
def test_upgrading_from_v15(tmp_path, not_null):
    """v15 had categories on or off; now off means "as its source". Databases made new at
    v15 have the column NOT NULL; ones upgraded to it don't."""
    import sqlite3

    from app.db import SCHEMA_VERSION, init_db

    path = tmp_path / "v15.db"
    db = sqlite3.connect(path)
    db.executescript(f"""
        CREATE TABLE sources (id INTEGER PRIMARY KEY, name VARCHAR(100), type VARCHAR(10), url TEXT);
        CREATE TABLE source_categories (id INTEGER PRIMARY KEY, source_id INTEGER, external_id VARCHAR(300),
            name VARCHAR(300), sort INTEGER, excluded BOOLEAN, present BOOLEAN,
            night_mode BOOLEAN {"NOT NULL" if not_null else "DEFAULT 0"});
        INSERT INTO sources VALUES (1, 'Main', 'm3u', 'http://x');
        INSERT INTO source_categories VALUES (1, 1, 'a', 'On', 0, 0, 1, 1), (2, 1, 'b', 'Off', 1, 0, 1, 0);
        PRAGMA user_version = 15;
    """)
    db.close()
    init_db(f"sqlite:///{path}")
    db = sqlite3.connect(path)
    assert db.execute("SELECT id, night_mode FROM source_categories ORDER BY id").fetchall() == [(1, 1), (2, None)]
    assert db.execute("SELECT night_mode FROM sources").fetchall() == [(0,)]
    assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
