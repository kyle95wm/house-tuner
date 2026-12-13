from app.sources.m3u import parse_m3u
from app.sources.xtream import normalise_base_url

from .fake_provider import M3U_TEXT


def test_parse_playlist():
    pl = parse_m3u(M3U_TEXT)
    assert pl.epg_url == "http://epg.test/guide.xml.gz"
    assert [e.name for e in pl.entries] == ["Kids One", "Movies One", "No Group Channel"]

    kids, movies, misc = pl.entries
    # A comma inside a quoted attribute must not end the attributes.
    assert kids.group == "Kids, Family"
    assert kids.tvg_id == "kids1.test"
    assert kids.logo == "http://logos.test/k1.png"
    assert kids.url == "http://streams.test/kids1.m3u8"
    # Header catch-up settings apply unless the entry has its own.
    assert (kids.catchup_type, kids.catchup_days) == ("shift", 3)
    assert movies.catchup_type == "append"
    assert movies.catchup_source == "?utc={utc}"
    # #EXTGRP is used when there is no group-title.
    assert misc.group == "Misc"
    assert len({e.external_id for e in pl.entries}) == 3


def test_parse_handles_bom_crlf_and_missing_name():
    text = "﻿#EXTM3U\r\n#EXTINF:-1 tvg-name=\"Fallback\",\r\nhttp://x.test/a.ts\r\n"
    pl = parse_m3u(text)
    assert [e.name for e in pl.entries] == ["Fallback"]


def test_normalise_xtream_url():
    assert normalise_base_url("host.test:8080") == "https://host.test:8080"
    assert normalise_base_url("http://host.test:8080") == "http://host.test:8080"
    assert normalise_base_url("http://host.test:8080/") == "http://host.test:8080"
    assert (
        normalise_base_url("http://host.test/player_api.php?username=a&password=b")
        == "http://host.test"
    )
