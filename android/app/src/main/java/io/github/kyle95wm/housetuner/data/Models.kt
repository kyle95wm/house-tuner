package io.github.kyle95wm.housetuner.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class RegisterRequest(
    @SerialName("device_id") val deviceId: String,
    @SerialName("claim_secret") val claimSecret: String,
    val model: String,
    @SerialName("android_version") val androidVersion: String,
    @SerialName("app_version") val appVersion: String,
    /** The chosen server's certificate check code (apps that find their own server). */
    @SerialName("cert_check") val certCheck: String = "",
)

@Serializable
data class RegisterResponse(
    val status: String,
    @SerialName("pairing_code") val pairingCode: String? = null,
    val token: String? = null,
    val name: String? = null,
)

@Serializable
data class Lineup(
    val version: Int,
    val favourites: List<FavGroup> = emptyList(),
    val providers: List<Provider> = emptyList(),
    val channels: List<Channel> = emptyList(),
    /** The compressor and limiter for channels with [Channel.nightMode] (servers before 0.9: none). */
    @SerialName("night_mode") val nightMode: NightModeParams = NightModeParams(),
)

/** Night Mode's compressor and limiter, as set on the admin page (server nightmode.py). */
@Serializable
data class NightModeParams(
    @SerialName("compressor_threshold_db") val compressorThresholdDb: Float = -34f,
    @SerialName("compressor_ratio") val compressorRatio: Float = 4f,
    @SerialName("compressor_knee_db") val compressorKneeDb: Float = 6f,
    @SerialName("compressor_attack_ms") val compressorAttackMs: Float = 30f,
    @SerialName("compressor_release_ms") val compressorReleaseMs: Float = 300f,
    @SerialName("compressor_makeup_gain_db") val compressorMakeupGainDb: Float = 15f,
    @SerialName("limiter_threshold_db") val limiterThresholdDb: Float = -3f,
    @SerialName("limiter_ratio") val limiterRatio: Float = 10f,
    @SerialName("limiter_attack_ms") val limiterAttackMs: Float = 1f,
    @SerialName("limiter_release_ms") val limiterReleaseMs: Float = 60f,
)

@Serializable
data class FavGroup(
    val id: Int,
    val name: String,
    val label: String,
    @SerialName("source_id") val sourceId: Int? = null,
    val builtin: String? = null,
    @SerialName("channel_ids") val channelIds: List<Int> = emptyList(),
    /** A folder: holds groups (those with [parentId] = its id), not channels of its own. */
    val folder: Boolean = false,
    @SerialName("parent_id") val parentId: Int? = null,
)

@Serializable
data class Provider(
    val id: Int,
    val name: String,
    val categories: List<Category> = emptyList(),
)

@Serializable
data class Category(
    val id: Int,
    val name: String,
    @SerialName("channel_ids") val channelIds: List<Int> = emptyList(),
)

@Serializable
data class Channel(
    val id: Int,
    val number: Int,
    val name: String,
    val logo: String = "",
    @SerialName("epg_id") val epgId: String = "",
    @SerialName("catchup_days") val catchupDays: Int = 0,
    @SerialName("source_id") val sourceId: Int,
    /** Night Mode: even out the sound with [Lineup.nightMode]'s compressor and limiter. */
    @SerialName("night_mode") val nightMode: Boolean = false,
)

/** A programme from the TV guide (times in epoch seconds). */
@Serializable
data class Programme(
    val start: Long,
    val stop: Long,
    val title: String,
    val subtitle: String = "",
    val episode: String = "",
    val category: String = "",
    val description: String = "",
    val icon: String = "",
) {
    fun isOn(nowS: Long) = nowS in start until stop
    fun progress(nowS: Long): Float = ((nowS - start).toFloat() / (stop - start).coerceAtLeast(1)).coerceIn(0f, 1f)
    /** "S2 E5 · The Episode Name", or "" */
    val detail: String get() = listOf(episode, subtitle).filter { it.isNotBlank() }.joinToString(" · ")
}

/** A programme search result: on [channelId]; [catchup] when it's past and can be watched again. */
@Serializable
data class SearchHit(
    @SerialName("channel_id") val channelId: Int,
    val start: Long,
    val stop: Long,
    val title: String,
    val subtitle: String = "",
    val episode: String = "",
    val category: String = "",
    val description: String = "",
    val icon: String = "",
    val catchup: Boolean = false,
) {
    val programme: Programme get() = Programme(start, stop, title, subtitle, episode, category, description, icon)
}

@Serializable
data class SearchResponse(val now: Long, val results: List<SearchHit> = emptyList())

@Serializable
data class GridResponse(val now: Long, val start: Long, val end: Long, val channels: Map<String, List<Programme>> = emptyMap())

@Serializable
data class NowNextResponse(val now: Long, val channels: Map<String, List<Programme>> = emptyMap())

@Serializable
data class TuneRequest(
    @SerialName("channel_id") val channelId: Int,
    @SerialName("takeover_lease_id") val takeoverLeaseId: String? = null,
    @SerialName("catchup_start") val catchupStart: Long? = null,
    @SerialName("catchup_end") val catchupEnd: Long? = null,
    @SerialName("catchup_title") val catchupTitle: String = "",
    /** A second picture beside the main one (multi view). */
    val second: Boolean = false,
)

/** A past programme being played back (catch-up). Times in epoch seconds. */
data class Catchup(val channelId: Int, val start: Long, val stop: Long, val title: String, val programmeStart: Long = start)

@Serializable
data class TuneResponse(
    @SerialName("lease_id") val leaseId: String? = null,
    val url: String,
    @SerialName("user_agent") val userAgent: String,
    @SerialName("heartbeat_s") val heartbeatS: Int = 0,
    @SerialName("took_over") val tookOver: String? = null,
    /** Proxy mode: [url] is on our server, played with this TV's token. */
    val proxied: Boolean = false,
    val catchup: Boolean = false,
    /** Played from another provider, because this channel's own one was full. */
    val fallback: TuneFallback? = null,
)

/** POST /streams/{lease}/pause: the server records the live channel from now, for this TV to resume from. */
@Serializable
data class PauseResponse(
    val recording: Boolean = false,
    /** How much the server keeps: past that, the oldest part is dropped. */
    @SerialName("max_s") val maxS: Int = 0,
    /** When the recording began (server clock, epoch ms): earlier if it was already recording. */
    @SerialName("started_at_ms") val startedAtMs: Long? = null,
)

/** Whether a pause is being recorded; [why] says why not (a server too old for it, a catch-up stream, disk full…). */
data class PauseResult(val recording: Boolean, val maxS: Int = 0, val startedAtMs: Long? = null, val why: String? = null)

@Serializable
data class TuneFallback(
    val source: String,
    @SerialName("from_source") val fromSource: String,
    val channel: String = "",
    val why: String = "full", // or "down": the provider isn't working
)

/** A TV holding one of a full provider's streams. */
@Serializable
data class SlotHolder(
    @SerialName("lease_id") val leaseId: String,
    val device: String,
    val channel: String,
    @SerialName("channel_number") val channelNumber: Int = 0,
    @SerialName("can_take_over") val canTakeOver: Boolean = false,
    @SerialName("channel_id") val channelId: Int? = null,
)

/** The 409 detail when every stream of a provider is in use. */
@Serializable
data class SourceFull(
    val source: String,
    @SerialName("max_streams") val maxStreams: Int,
    @SerialName("in_use") val inUse: List<SlotHolder> = emptyList(),
    /** Streams the provider says are used by something other than House Tuner. */
    val external: Int = 0,
)

/** A published app version (GET /api/v1/app/latest). */
@Serializable
data class AppRelease(
    @SerialName("version_code") val versionCode: Int,
    @SerialName("version_name") val versionName: String,
    val size: Long,
    val sha256: String,
    val url: String,
    // This TV is set to install updates by itself (Devices page), where Shizuku allows it.
    @SerialName("auto_install") val autoInstall: Boolean = false,
)

/** A live channel other devices are watching, and their names (the "On other TVs" group). */
@Serializable
data class Watching(val id: Int, val devices: List<String> = emptyList())

@Serializable
data class WatchingResponse(val channels: List<Watching> = emptyList())

@Serializable
data class VersionResponse(
    val version: Int,
    /** The admin pressed "Offer update" for this TV. */
    @SerialName("offer_update") val offerUpdate: Boolean = false,
    /** The server can play a second picture (multi view). Older ones would stop the main one. */
    @SerialName("second_picture") val secondPicture: Boolean = false,
    /** The server records (see [Recording]). */
    val recordings: Boolean = false,
)

@Serializable
data class HeartbeatResponse(@SerialName("offer_update") val offerUpdate: Boolean = false)

/** Send to TV: what /watch asked this TV to do (from the listen request). */
@Serializable
data class RemoteCommand(
    val type: String = "",
    @SerialName("channel_id") val channelId: Int = 0,
    @SerialName("takeover_lease_id") val takeoverLeaseId: String? = null,
    val from: String = "",
)

@Serializable
data class ListenResponse(val command: RemoteCommand? = null)

@Serializable
data class NewGroupRequest(val name: String, @SerialName("source_id") val sourceId: Int)

@Serializable
data class RenameRequest(val name: String)

@Serializable
data class MoveRequest(val delta: Int)

@Serializable
data class NewGroupResponse(val id: Int, val version: Int)

// ---- the sports hub (/api/v1/sports) -------------------------------------------------

/** One channel showing a game. [fav]: in the TV's favourites; [other]: from a country the
 *  household didn't pick. Times in epoch seconds. */
@Serializable
data class SportsAiring(
    @SerialName("channel_id") val channelId: Int,
    val name: String,
    val provider: String = "",
    val start: Long,
    val stop: Long,
    val title: String = "",
    val live: Boolean = false,
    val guide: Boolean = true,
    val fav: Boolean = false,
    val other: Boolean = false,
    /** It didn't play lately, on some TV or browser. */
    val down: Boolean = false,
    /** The game in the sports calendar this shows live, for its score; never on a repeat. */
    val event: String? = null,
    /** [SportsGame.sides] names that game's away side first. */
    @SerialName("away_first") val awayFirst: Boolean = false,
) {
    fun isOn(nowS: Long) = nowS in start until stop
}

@Serializable
data class SportsGame(
    val id: String,
    val league: String,
    @SerialName("league_name") val leagueName: String,
    val sport: String = "",
    val title: String,
    val teams: List<String> = emptyList(),
    val heading: String = "",
    val live: Boolean = false,
    val airings: List<SportsAiring> = emptyList(),
    /** Channels left out of [airings] (the full list: /games/{id}). */
    val more: Int = 0,
    /** Followed teams playing in it. */
    val mine: List<Int> = emptyList(),
    /** Both teams as the sports calendar has them, when the server is sure which game it is. */
    val sides: List<SportsSide> = emptyList(),
) {
    val fullTitle: String get() = if (sides.size == 2) "${sides[0].name} v ${sides[1].name}" else title
}

/** [badge]: a picture on the server ("": none, or not yet). */
@Serializable
data class SportsSide(val name: String, val badge: String = "")

@Serializable
data class SportsScore(val home: Int, val away: Int, val label: String = "")

/** Live scores by [SportsAiring.event]. [waiting]: the first ones are on their way. */
@Serializable
data class SportsScores(val scores: Map<String, SportsScore> = emptyMap(), val waiting: Boolean = false)

@Serializable
data class SportsLeague(val id: String, val name: String, val count: Int = 0)

@Serializable
data class SportsTeam(val id: Int, val name: String, val sport: String = "")

@Serializable
data class SportsResponse(
    val now: Long,
    val leagues: List<SportsLeague> = emptyList(),
    val games: List<SportsGame> = emptyList(),
    val teams: List<SportsTeam> = emptyList(),
    /** This server can give live scores. */
    val scores: Boolean = false,
)

@Serializable
data class FollowRequest(val name: String, val sport: String = "")

@Serializable
data class ChannelReport(val working: Boolean)
