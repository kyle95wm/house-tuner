"""Database tables. SQLite, one file in DATA_DIR."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_session_version() -> int:
    """A new account's first session version (see User.session_version)."""
    return secrets.randbelow(2**31) + 1


class Base(DeclarativeBase):
    pass


class Source(Base):
    """An IPTV provider account: an M3U playlist URL or Xtream Codes login."""

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    sort: Mapped[int] = mapped_column(Integer, default=0)  # order on the TVs
    number_start: Mapped[int] = mapped_column(Integer, default=1)  # first channel number
    # Whether categories the provider adds later start hidden from the TVs.
    new_categories_excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    # Night Mode (nightmode.py) for its channels, unless a category or channel says otherwise.
    night_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    type: Mapped[str] = mapped_column(String(10))  # "m3u" | "xtream" | "pluto" | "plex"
    url: Mapped[str] = mapped_column(Text)  # playlist URL, or Xtream base URL
    username: Mapped[str] = mapped_column(String(200), default="")
    password: Mapped[str] = mapped_column(String(200), default="")
    epg_url: Mapped[str] = mapped_column(Text, default="")
    mode: Mapped[str] = mapped_column(String(10), default="direct")  # "direct" | "proxy"
    # Send this provider's traffic through the VPN (gluetun). Fails closed if it's down.
    via_vpn: Mapped[bool] = mapped_column(Boolean, default=False)
    # Which VPN: 1 the main one (location picked on the dashboard), 2 the second one
    # (its own key and country, e.g. for another country's Pluto TV lineup).
    vpn_slot: Mapped[int] = mapped_column(Integer, default=1)
    max_streams: Mapped[int] = mapped_column(Integer, default=2)
    user_agent_preset: Mapped[str] = mapped_column(String(20), default="vlc")
    user_agent_custom: Mapped[str] = mapped_column(Text, default="")
    refresh_hours: Mapped[int] = mapped_column(Integer, default=24)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Who gets it: every TV and browser, or (False) only those of the accounts in
    # SourceAccount. Kept apart from that list, so a source whose last account is deleted
    # goes to nobody rather than to everyone.
    household: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")

    last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_refresh_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_refresh_message: Mapped[str] = mapped_column(Text, default="")
    # Xtream user_info snapshot: status, exp_date, max_connections, active_cons.
    account_info: Mapped[dict] = mapped_column(JSON, default=dict)
    # Programme guide (XMLTV): last fetch and what came of it.
    epg_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    epg_ok: Mapped[bool | None] = mapped_column(Boolean)
    epg_message: Mapped[str] = mapped_column(Text, default="")

    channels: Mapped[list[SourceChannel]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )

    @property
    def vpn(self) -> int:
        """The VPN this source's traffic goes through: 0 none, else 1 or 2."""
        return (self.vpn_slot if self.vpn_slot in (1, 2) else 1) if self.via_vpn else 0
    categories: Mapped[list[SourceCategory]] = relationship(
        back_populates="source", cascade="all, delete-orphan", order_by="SourceCategory.sort"
    )


class SourceAccount(Base):
    """An account that gets a source which isn't the whole household's (Source.household)."""

    __tablename__ = "source_accounts"

    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True)


class SourceCategory(Base):
    """A provider category (Xtream category, or M3U group-title)."""

    __tablename__ = "source_categories"
    __table_args__ = (UniqueConstraint("source_id", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    external_id: Mapped[str] = mapped_column(String(300))  # Xtream category_id, or the M3U group name
    name: Mapped[str] = mapped_column(String(300))
    sort: Mapped[int] = mapped_column(Integer, default=0)  # provider order
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    present: Mapped[bool] = mapped_column(Boolean, default=True)
    # Night Mode: True on, False off, None as its source says (nightmode.py).
    night_mode: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)

    source: Mapped[Source] = relationship(back_populates="categories")


class SourceChannel(Base):
    """A provider channel. These are the channels the TVs see, minus exclusions."""

    __tablename__ = "source_channels"
    __table_args__ = (UniqueConstraint("source_id", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    # Xtream stream_id, or a hash of the M3U entry's URL.
    external_id: Mapped[str] = mapped_column(String(100))
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_categories.id", ondelete="SET NULL"), index=True
    )
    name: Mapped[str] = mapped_column(String(300))
    num: Mapped[int] = mapped_column(Integer, default=0)  # provider's channel number, 0 if none
    position: Mapped[int] = mapped_column(Integer, default=0)  # order in the provider's list
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    # Night Mode: True on, False off, None as its category says (nightmode.py).
    night_mode: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    url: Mapped[str] = mapped_column(Text, default="")  # M3U only; Xtream URLs are built
    tvg_id: Mapped[str] = mapped_column(String(200), default="")
    logo: Mapped[str] = mapped_column(Text, default="")
    group_title: Mapped[str] = mapped_column(String(300), default="", index=True)
    catchup_type: Mapped[str] = mapped_column(String(30), default="")
    catchup_source: Mapped[str] = mapped_column(Text, default="")
    catchup_days: Mapped[int] = mapped_column(Integer, default=0)
    # Guide channel set by hand on the admin page (wins over everything), and the one in
    # use after the last guide fetch: the override, else tvg-id, else a name match.
    # The override can name a channel in another source's guide (when this provider's own
    # guide lacks it); None means this channel's own source. Likewise for the one in use.
    epg_override: Mapped[str] = mapped_column(String(200), default="")
    epg_override_source_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    epg_id: Mapped[str] = mapped_column(String(200), default="", index=True)
    epg_source_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # The name boiled down for finding the same channel on another provider (links.py);
    # empty for numbered event feeds, whose names say nothing about what's on.
    link_key: Mapped[str] = mapped_column(String(200), default="", index=True)
    # False when a refresh no longer lists it. Kept so lineup links survive blips.
    present: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    source: Mapped[Source] = relationship(back_populates="channels")
    category: Mapped[SourceCategory | None] = relationship()

    @property
    def guide_source_id(self) -> int:
        """The source whose guide [epg_id] is in."""
        return self.epg_source_id or self.source_id

    @property
    def number(self) -> int:
        """Remote-control number: the source's start plus the provider number or position."""
        offset = self.num - 1 if self.num > 0 else self.position
        return self.source.number_start + offset


class FavGroup(Base):
    """Favourites: the household's, or one account's own (user_id set).

    A TV assigned to an account with its own lists shows only those; every other TV shows
    the household's. Browsers at /watch follow their signed-in account the same way.

    source_id None + builtin: the main Favourites list (any provider): "favourites" for the
    household, "favourites:<user id>" for an account's own.
    source_id set: a custom favourite group holding only that provider's channels.
    folder: a provider's folder holding some of its groups (one level: parent_id set on
    them), and no channels of its own.
    """

    __tablename__ = "fav_groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), index=True
    )
    sort: Mapped[int] = mapped_column(Integer, default=0)
    builtin: Mapped[str | None] = mapped_column(String(20), unique=True)
    folder: Mapped[bool] = mapped_column(Boolean, default=False)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("fav_groups.id", ondelete="SET NULL"), index=True)
    # None: the household's. Deleting the account deletes its lists.
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    source: Mapped[Source | None] = relationship()
    members: Mapped[list[FavGroupChannel]] = relationship(
        back_populates="group", cascade="all, delete-orphan", order_by="FavGroupChannel.sort"
    )


class FavGroupChannel(Base):
    __tablename__ = "fav_group_channels"

    group_id: Mapped[int] = mapped_column(
        ForeignKey("fav_groups.id", ondelete="CASCADE"), primary_key=True
    )
    channel_id: Mapped[int] = mapped_column(
        ForeignKey("source_channels.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    sort: Mapped[int] = mapped_column(Integer, default=0)

    group: Mapped[FavGroup] = relationship(back_populates="members")
    channel: Mapped[SourceChannel] = relationship()


class FavTeam(Base):
    """A team followed in the sports hub: its games come first there. The household's, or
    one account's own (user_id set), following the same owner as the favourite lists."""

    __tablename__ = "fav_teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    # "Hockey", "Soccer"...: "Rangers" in hockey isn't "Rangers" in soccer. Empty: any.
    sport: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Fixture(Base):
    """A game in the sports calendar from TheSportsDB (see fixtures.py). Only a copy: it can
    be emptied at any time and is fetched again."""

    __tablename__ = "fixtures"

    id: Mapped[str] = mapped_column(String(20), primary_key=True)  # TheSportsDB's idEvent
    day: Mapped[str] = mapped_column(String(10), index=True)  # the UTC date it was listed under
    start: Mapped[int] = mapped_column(Integer, index=True)
    sport: Mapped[str] = mapped_column(String(60), default="")  # their name: "Ice Hockey"
    league_id: Mapped[str] = mapped_column(String(20), default="")
    league: Mapped[str] = mapped_column(String(200), default="")
    home_id: Mapped[str] = mapped_column(String(20), default="")
    home: Mapped[str] = mapped_column(String(200))
    away_id: Mapped[str] = mapped_column(String(20), default="")
    away: Mapped[str] = mapped_column(String(200))
    postponed: Mapped[bool] = mapped_column(Boolean, default=False)  # often wrong: never shown
    home_badge: Mapped[str] = mapped_column(String(300), default="")  # the pictures' addresses there
    away_badge: Mapped[str] = mapped_column(String(300), default="")


class Device(Base):
    """A TV running the app. Approved in the admin UI before it can do anything."""

    __tablename__ = "devices"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # app-generated UUID
    claim_hash: Mapped[str] = mapped_column(String(64))  # proves the poller is the registrant
    name: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(10), default="pending")  # pending|approved|revoked
    pairing_code: Mapped[str] = mapped_column(String(10), index=True)
    token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    # Plain token held only until the TV collects it once, then cleared.
    token_pending: Mapped[str | None] = mapped_column(String(100))
    priority: Mapped[int] = mapped_column(Integer, default=50)
    # Install app updates by itself (where Shizuku allows), when nothing is playing.
    auto_update: Mapped[bool] = mapped_column(Boolean, default=False)
    # May stop anyone's recording from this TV, and delete recordings.
    manage_recordings: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # What the TV says it can do about updates (X-Silent-Update, app 0.9.7+): "silent",
    # "shizuku", "asks_once", "needs_permission", "shizuku_stopped", "shizuku_not_allowed",
    # "asks"; "" before 0.9.7.
    silent_update: Mapped[str] = mapped_column(String(30), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    android_version: Mapped[str] = mapped_column(String(20), default="")
    app_version: Mapped[str] = mapped_column(String(30), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ip: Mapped[str] = mapped_column(String(64), default="")  # as seen by the server (Docker NAT on a Mac)
    local_ip: Mapped[str] = mapped_column(String(64), default="")  # as reported by the TV itself
    # Whose it is: set in the admin UI for a TV, and to the signed-in account for a browser.
    # It gets that account's sources on top of the household's (see Source.household), and
    # shows its favourites while the account has its own lists (see FavGroup).
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(Text)



class User(Base):
    """Someone who can sign in to the admin page. What they can do is their permissions;
    owners can do everything (including accounts and server settings)."""

    __tablename__ = "users"
    # AUTOINCREMENT: SQLite would otherwise give a deleted account's id to the next one made,
    # and everything still pointing at the old id (a browser's device, the audit log) with it.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(40), unique=True)  # lower case
    name: Mapped[str] = mapped_column(String(80), default="")
    password_hash: Mapped[str] = mapped_column(String(300))
    owner: Mapped[bool] = mapped_column(Boolean, default=False)
    permissions: Mapped[str] = mapped_column(String(300), default="")  # comma-separated keys
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Bumped on a password change or when disabled: signs that user out everywhere. Starts
    # random, so a sign-in (cookie or /watch handoff) made for one account can never match
    # another account that happens to get the same id later.
    session_version: Mapped[int] = mapped_column(Integer, default=new_session_version)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def display(self) -> str:
        return self.name or self.username


class ChannelLink(Base):
    """A link set by hand between two channels on different providers: "link" adds one
    the automatic matching missed, "unlink" removes one it got wrong. a_id < b_id."""

    __tablename__ = "channel_links"
    __table_args__ = (UniqueConstraint("a_id", "b_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    a_id: Mapped[int] = mapped_column(ForeignKey("source_channels.id", ondelete="CASCADE"), index=True)
    b_id: Mapped[int] = mapped_column(ForeignKey("source_channels.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # "link" | "unlink"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Recording(Base):
    """A recording: booked, being made, or finished (streams/recorder.py). Names are kept as
    they were, so it survives its channel being renamed or removed. Times are epoch seconds."""

    __tablename__ = "recordings"

    id: Mapped[int] = mapped_column(primary_key=True)
    # scheduled | recording | done | failed (nothing was recorded) | cancelled
    state: Mapped[str] = mapped_column(String(12), default="scheduled", index=True)
    channel_id: Mapped[int | None] = mapped_column(ForeignKey("source_channels.id", ondelete="SET NULL"), index=True)
    channel_name: Mapped[str] = mapped_column(String(300), default="")
    # The source it was asked for on (it may be recorded from another): who may see it.
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id", ondelete="SET NULL"), index=True)
    title: Mapped[str] = mapped_column(String(300), default="")
    subtitle: Mapped[str] = mapped_column(String(300), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    # The programme's own times in the guide; None when recording for a set time.
    programme_start: Mapped[int | None] = mapped_column(Integer)
    programme_stop: Mapped[int | None] = mapped_column(Integer)
    # When recording starts and ends, padding included.
    start: Mapped[int] = mapped_column(Integer, index=True)
    end: Mapped[int] = mapped_column(Integer)
    # That padding, in seconds: how long before the programme it starts, and after it ends.
    pad_before: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pad_after: Mapped[int] = mapped_column(Integer, default=120, server_default="120")
    # Asked for once the programme had begun, but wanted from its start: [start] is then
    # before it was asked for, and what had gone by comes from catch-up (streams/fill.py).
    from_start: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Who asked: their account decides which providers it may use.
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    asked_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    file: Mapped[str] = mapped_column(String(300), default="")  # its name in RECORDINGS_DIR
    # The video is on the NAS, not here any more (nas.py); its index still is.
    on_nas: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Catch-up has been tried for what's missing, or there's nothing to try (streams/fill.py).
    filled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    size: Mapped[int] = mapped_column(Integer, default=0)
    seconds: Mapped[int] = mapped_column(Integer, default=0)
    gaps: Mapped[list] = mapped_column(JSON, default=list)  # missing parts: [[from, to], ...]
    cut_short: Mapped[bool] = mapped_column(Boolean, default=False)  # ended before its end time
    message: Mapped[str] = mapped_column(Text, default="")  # why it failed or was cut short


class ViewingSession(Base):
    """One stretch of a TV playing one channel (viewing stats). Names are kept as they
    were, so history survives channels and TVs being renamed or removed."""

    __tablename__ = "viewing_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    started: Mapped[float] = mapped_column(Float, index=True)  # epoch seconds
    seconds: Mapped[int] = mapped_column(Integer)
    device_id: Mapped[str] = mapped_column(String(64), index=True)
    device_name: Mapped[str] = mapped_column(String(100), default="")
    source_id: Mapped[int] = mapped_column(Integer, index=True)  # the provider that streamed it
    source_name: Mapped[str] = mapped_column(String(100), default="")
    channel_id: Mapped[int] = mapped_column(Integer, index=True)  # the channel the TV asked for
    channel_name: Mapped[str] = mapped_column(String(300), default="")
    catchup: Mapped[bool] = mapped_column(Boolean, default=False)
    fallback_from: Mapped[str] = mapped_column(String(100), default="")  # provider that was full
    took_over: Mapped[str] = mapped_column(String(100), default="")  # TV whose stream it took
    ended_reason: Mapped[str] = mapped_column(String(20), default="")


class ProviderFullEvent(Base):
    """A TV tuned while a provider had no free stream and nothing to fall back to."""

    __tablename__ = "provider_full_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[float] = mapped_column(Float, index=True)
    source_id: Mapped[int] = mapped_column(Integer)
    source_name: Mapped[str] = mapped_column(String(100), default="")
    device_name: Mapped[str] = mapped_column(String(100), default="")


class AuditEntry(Base):
    """Who changed what on the admin page, and when."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    username: Mapped[str] = mapped_column(String(80), default="")  # as it was then
    what: Mapped[str] = mapped_column(Text)
