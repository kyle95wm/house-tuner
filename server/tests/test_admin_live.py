"""Auto-refreshing admin sections."""


def test_pages_mark_their_live_sections(admin):
    for path, ids in {
        "/admin": ["live-overview"],
        "/admin/devices": ["live-pending", "live-approved"],
        "/admin/sources": ["live-sources"],
    }.items():
        page = admin.get(path).text
        for i in ids:
            assert f'id="{i}" data-live' in page, (path, i)
        assert "/admin/static/live.js" in page
    assert admin.get("/admin/static/live.js").status_code == 200
