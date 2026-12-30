"""SQLite engine, sessions, schema setup and the small key/value settings store."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import get_settings
from .models import Base, FavGroup, Setting

log = logging.getLogger(__name__)

# Bump when the schema changes, and add a step to _migrate().
SCHEMA_VERSION = 22

DEFAULT_SETTINGS = {
    "lineup_version": "1",
    "ua_vlc": "VLC/3.0.21 LibVLC/3.0.21",
}

_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def _on_connect(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def init_db(url: str | None = None) -> Engine:
    """Create the engine and tables. Safe to call again (tests pass their own URL)."""
    global _engine, _SessionLocal
    if url is None:
        settings = get_settings()
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{settings.data_dir / 'housetuner.db'}"
    if _engine is not None:
        _engine.dispose()
    _engine = create_engine(url, connect_args={"check_same_thread": False})
    event.listen(_engine, "connect", _on_connect)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)

    Base.metadata.create_all(_engine)
    with _engine.begin() as conn:
        version = conn.exec_driver_sql("PRAGMA user_version").scalar() or 0
        _migrate(conn, version)
        conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")
    _users_autoincrement(_engine)

    with session_scope() as s:
        for key, value in DEFAULT_SETTINGS.items():
            if s.get(Setting, key) is None:
                s.add(Setting(key=key, value=value))
        if s.scalar(select(FavGroup).where(FavGroup.builtin == "favourites")) is None:
            s.add(FavGroup(name="Favourites", sort=0, builtin="favourites"))
    return _engine


def get_engine() -> Engine:
    assert _engine is not None, "init_db() not called"
    return _engine


def _migrate(conn, from_version: int) -> None:
    """Schema upgrades between versions. v1 is created by create_all()."""
    if from_version < 2:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(devices)")}
        if "local_ip" not in cols:
            conn.exec_driver_sql("ALTER TABLE devices ADD COLUMN local_ip VARCHAR(64) DEFAULT ''")
    if from_version < 3:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(sources)")}
        if "via_vpn" not in cols:
            conn.exec_driver_sql("ALTER TABLE sources ADD COLUMN via_vpn BOOLEAN DEFAULT 0")
    if from_version < 4:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(sources)")}
    if from_version < 5:  # programme guide
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(sources)")}
        for name, kind in (("epg_refreshed_at", "DATETIME"), ("epg_ok", "BOOLEAN"), ("epg_message", "TEXT DEFAULT ''")):
            if name not in cols:
                conn.exec_driver_sql(f"ALTER TABLE sources ADD COLUMN {name} {kind}")
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(source_channels)")}
        for name in ("epg_override", "epg_id"):
            if name not in cols:
                conn.exec_driver_sql(f"ALTER TABLE source_channels ADD COLUMN {name} VARCHAR(200) DEFAULT ''")
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_source_channels_epg_id ON source_channels (epg_id)")
    if from_version < 6:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(devices)")}
        if "auto_update" not in cols:
            conn.exec_driver_sql("ALTER TABLE devices ADD COLUMN auto_update BOOLEAN DEFAULT 0")
    if from_version < 7:  # guide overrides from another source's guide
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(source_channels)")}
        for name in ("epg_override_source_id", "epg_source_id"):
            if name not in cols:
                conn.exec_driver_sql(f"ALTER TABLE source_channels ADD COLUMN {name} INTEGER")
    if from_version < 8:  # links between the same channel on different providers
        from .links import link_key

        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(source_channels)")}
        if "link_key" not in cols:
            conn.exec_driver_sql("ALTER TABLE source_channels ADD COLUMN link_key VARCHAR(200) DEFAULT ''")
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_source_channels_link_key ON source_channels (link_key)")
        rows = conn.exec_driver_sql("SELECT id, name FROM source_channels").fetchall()
        if rows:
            conn.exec_driver_sql(
                "UPDATE source_channels SET link_key = ? WHERE id = ?",
                [(link_key(name), cid) for cid, name in rows],
            )
    if from_version < 9:  # "Are you still watching?" was removed
        conn.exec_driver_sql("DELETE FROM settings WHERE key = 'still_watching_hours'")
    if from_version < 10:  # /watch: everyone who could sign in before may watch in a browser
        for uid, perms in conn.exec_driver_sql("SELECT id, permissions FROM users").fetchall():
            keys = [p for p in (perms or "").split(",") if p]
            if "watch" not in keys:
                conn.exec_driver_sql("UPDATE users SET permissions = ? WHERE id = ?", (",".join(keys + ["watch"]), uid))
    if from_version < 11:  # folders of favourite groups
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(fav_groups)")}
        if "folder" not in cols:
            conn.exec_driver_sql("ALTER TABLE fav_groups ADD COLUMN folder BOOLEAN DEFAULT 0")
        if "parent_id" not in cols:
            conn.exec_driver_sql("ALTER TABLE fav_groups ADD COLUMN parent_id INTEGER REFERENCES fav_groups(id) ON DELETE SET NULL")
    if from_version < 12:  # a second VPN, chosen per source
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(sources)")}
        if "vpn_slot" not in cols:
            conn.exec_driver_sql("ALTER TABLE sources ADD COLUMN vpn_slot INTEGER DEFAULT 1")
    if from_version < 13:  # what each TV can do about updates
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(devices)")}
        if "silent_update" not in cols:
            conn.exec_driver_sql("ALTER TABLE devices ADD COLUMN silent_update VARCHAR(30) DEFAULT ''")
    if from_version < 14:  # each account's own favourites, and whose a TV shows
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(fav_groups)")}
        if "user_id" not in cols:
            conn.exec_driver_sql("ALTER TABLE fav_groups ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE")
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_fav_groups_user_id ON fav_groups (user_id)")
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(devices)")}
        if "user_id" not in cols:
            conn.exec_driver_sql("ALTER TABLE devices ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE SET NULL")
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_devices_user_id ON devices (user_id)")
        # A browser's device id is "web-<user id>-<cookie>": it belongs to that account.
        users = {row[0] for row in conn.exec_driver_sql("SELECT id FROM users")}
        for (device_id,) in conn.exec_driver_sql("SELECT id FROM devices WHERE id LIKE 'web-%'").fetchall():
            parts = device_id.split("-")
            if len(parts) > 2 and parts[1].isdigit() and int(parts[1]) in users:
                conn.exec_driver_sql("UPDATE devices SET user_id = ? WHERE id = ?", (int(parts[1]), device_id))
    if from_version < 15:  # Night Mode, per category and per channel
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(source_categories)")}
        if "night_mode" not in cols:
            conn.exec_driver_sql("ALTER TABLE source_categories ADD COLUMN night_mode BOOLEAN DEFAULT 0")
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(source_channels)")}
        if "night_mode" not in cols:
            conn.exec_driver_sql("ALTER TABLE source_channels ADD COLUMN night_mode BOOLEAN")
    if from_version < 16:  # Night Mode per source; a category not ticked now follows its source
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(sources)")}
        if "night_mode" not in cols:
            conn.exec_driver_sql("ALTER TABLE sources ADD COLUMN night_mode BOOLEAN DEFAULT 0")
        # Categories: on stays on; anything else now means "as its source". A database made
        # new at v15 has the column NOT NULL, which SQLite can't relax: make it afresh.
        cols = {row[1]: row[3] for row in conn.exec_driver_sql("PRAGMA table_info(source_categories)")}
        if cols.get("night_mode"):
            conn.exec_driver_sql("ALTER TABLE source_categories RENAME COLUMN night_mode TO night_mode_v15")
            conn.exec_driver_sql("ALTER TABLE source_categories ADD COLUMN night_mode BOOLEAN")
            conn.exec_driver_sql("UPDATE source_categories SET night_mode = 1 WHERE night_mode_v15 = 1")
            conn.exec_driver_sql("ALTER TABLE source_categories DROP COLUMN night_mode_v15")
        elif "night_mode" in cols:
            conn.exec_driver_sql("UPDATE source_categories SET night_mode = NULL WHERE night_mode = 0")
    if from_version < 17:  # sources for some accounts only (source_accounts is made by create_all)
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(sources)")}
        if "household" not in cols:
            conn.exec_driver_sql("ALTER TABLE sources ADD COLUMN household BOOLEAN NOT NULL DEFAULT 1")
    if from_version < 18:  # team badges in the sports calendar
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(fixtures)")}
        for name in ("home_badge", "away_badge"):
            if name not in cols:
                conn.exec_driver_sql(f"ALTER TABLE fixtures ADD COLUMN {name} VARCHAR(300) DEFAULT ''")
    if from_version < 19:  # TVs that may delete recordings
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(devices)")}
        if "manage_recordings" not in cols:
            conn.exec_driver_sql("ALTER TABLE devices ADD COLUMN manage_recordings BOOLEAN NOT NULL DEFAULT 0")
    if from_version < 20:  # finished recordings: gaps filled from catch-up, then moved to the NAS
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(recordings)")}
        for name in ("on_nas", "filled"):
            if cols and name not in cols:
                conn.exec_driver_sql(f"ALTER TABLE recordings ADD COLUMN {name} BOOLEAN NOT NULL DEFAULT 0")
    if from_version < 21:  # how early each recording starts and how late it ends: 2 and 10 min until then
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(recordings)")}
        for name, was in (("pad_before", 120), ("pad_after", 600)):
            if cols and name not in cols:
                conn.exec_driver_sql(f"ALTER TABLE recordings ADD COLUMN {name} INTEGER NOT NULL DEFAULT {was}")
    if from_version < 22:  # recordings of a programme that had begun, wanted from its start
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(recordings)")}
        if cols and "from_start" not in cols:
            conn.exec_driver_sql("ALTER TABLE recordings ADD COLUMN from_start BOOLEAN NOT NULL DEFAULT 0")


def _forget_reused_ids(db) -> None:
    """Until users had AUTOINCREMENT, a new account could get a deleted account's id, and both started at
    session version 1, so the deleted person's cookie (and /watch handoff) signed in as the
    new one. Give any account that may have inherited an id a new random session version
    (signing only that account out once), and remove browsers left over from deleted
    accounts, which a new account with the same id would otherwise pick up."""
    from .models import new_session_version

    accounts = {row[0] for row in db.execute("SELECT id FROM users")}
    suspect: set[int] = set()
    # Audit entries older than the account itself were written by an earlier holder of its id.
    for (uid,) in db.execute(
        "SELECT DISTINCT a.user_id FROM audit_log a JOIN users u ON u.id = a.user_id WHERE a.at < u.created_at"
    ).fetchall():
        suspect.add(uid)
    # A browser is "web-<user id>-<cookie>"; with no account any more, its person was deleted.
    for (device_id,) in db.execute(
        "SELECT id FROM devices WHERE id LIKE 'web-%' AND user_id IS NULL"
    ).fetchall():
        parts = device_id.split("-")
        if len(parts) > 2 and parts[1].isdigit() and int(parts[1]) in accounts:
            suspect.add(int(parts[1]))
    for uid in suspect:
        db.execute("UPDATE users SET session_version = ? WHERE id = ?", (new_session_version(), uid))
    if "model" in {row[1] for row in db.execute("PRAGMA table_info(devices)")}:
        db.execute(
            "DELETE FROM devices WHERE id LIKE 'web-%' AND user_id IS NULL AND model = 'Web browser'"
        )


def _broken_user_refs(db) -> set[tuple]:
    """Rows whose user_id points at no account (foreign keys to users only)."""
    return {tuple(r) for r in db.execute("PRAGMA foreign_key_check") if r[2] == "users"}


def _users_autoincrement(engine: Engine) -> None:
    """Rebuild a users table made without AUTOINCREMENT, so ids are never reused, and
    clean up after ids that were (_forget_reused_ids). No schema version: the table's own
    definition says whether this is still to do, and it happens once.

    SQLite can't add AUTOINCREMENT to a table, so this is its documented 12-step rebuild:
    foreign keys off (otherwise dropping the old table would delete every account's own
    lists and unassign their TVs), copy, drop, rename, check, all in one transaction. The
    PRAGMA has no effect inside a transaction, so this runs on its own connection after the
    other migrations. Does nothing once the table has AUTOINCREMENT."""
    from sqlalchemy.schema import CreateIndex, CreateTable

    from .models import User

    raw = engine.raw_connection()
    db = raw.driver_connection
    try:
        row = db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'").fetchone()
        if row is None or "AUTOINCREMENT" in (row[0] or "").upper():
            return
        db.commit()
        db.execute("PRAGMA foreign_keys=OFF")
        if db.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise RuntimeError("couldn't turn foreign keys off to rebuild the users table")
        try:
            db.execute("BEGIN IMMEDIATE")
            broken = _broken_user_refs(db)  # any from before stay as they were; none may be added
            create = str(CreateTable(User.__table__).compile(engine)).strip()
            db.execute(create.replace("CREATE TABLE users ", "CREATE TABLE users_new ", 1))
            old = [r[1] for r in db.execute("PRAGMA table_info(users)")]
            new = {r[1] for r in db.execute("PRAGMA table_info(users_new)")}
            cols = ", ".join(c for c in old if c in new)
            db.execute(f"INSERT INTO users_new ({cols}) SELECT {cols} FROM users")
            db.execute("DROP TABLE users")
            db.execute("ALTER TABLE users_new RENAME TO users")
            for index in User.__table__.indexes:
                db.execute(str(CreateIndex(index).compile(engine)))
            if _broken_user_refs(db) - broken:
                raise RuntimeError("the rebuilt users table left foreign keys pointing nowhere")
            # Start after every id ever used, as far as the audit log and browsers remember,
            # so accounts deleted before this upgrade don't hand their ids on either.
            high = [db.execute("SELECT MAX(id) FROM users").fetchone()[0],
                    db.execute("SELECT MAX(user_id) FROM audit_log").fetchone()[0]]
            for (device_id,) in db.execute("SELECT id FROM devices WHERE id LIKE 'web-%'").fetchall():
                parts = device_id.split("-")
                if len(parts) > 2 and parts[1].isdigit() and len(parts[1]) < 10:
                    high.append(int(parts[1]))
            top = max((h for h in high if h is not None), default=0)
            db.execute("DELETE FROM sqlite_sequence WHERE name = 'users'")
            db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('users', ?)", (top,))
            _forget_reused_ids(db)
            db.commit()
        except Exception:
            # Leave the table as it was and carry on: random session versions and removing a
            # deleted account's browsers already keep a reused id from signing anyone in.
            db.rollback()
            log.exception("Couldn't rebuild the users table with AUTOINCREMENT; will try again next start")
    finally:
        db.execute("PRAGMA foreign_keys=ON")
        raw.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request, committed on success."""
    assert _SessionLocal is not None, "init_db() not called"
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    assert _SessionLocal is not None, "init_db() not called"
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_setting(s: Session, key: str) -> str:
    row = s.get(Setting, key)
    return row.value if row else DEFAULT_SETTINGS.get(key, "")


def set_setting(s: Session, key: str, value: str) -> None:
    row = s.get(Setting, key)
    if row is None:
        s.add(Setting(key=key, value=value))
    else:
        row.value = value


def bump_lineup_version(s: Session) -> int:
    """Call after any change the TVs should pick up (refreshes, exclusions, favourites)."""
    v = int(get_setting(s, "lineup_version") or "1") + 1
    set_setting(s, "lineup_version", str(v))
    return v
