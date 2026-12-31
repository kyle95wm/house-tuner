package io.github.kyle95wm.housetuner.player

import android.content.Context
import android.os.SystemClock
import androidx.annotation.OptIn
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.Format
import androidx.media3.common.MediaItem
import androidx.media3.common.MimeTypes
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.TrackSelectionOverride
import androidx.media3.common.Tracks
import androidx.media3.common.util.UnstableApi
import androidx.media3.common.Timeline
import androidx.media3.datasource.HttpDataSource
import androidx.media3.datasource.okhttp.OkHttpDataSource
import androidx.media3.exoplayer.DefaultLoadControl
import androidx.media3.exoplayer.DefaultRenderersFactory
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.audio.AudioSink
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.extractor.DefaultExtractorsFactory
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import okhttp3.OkHttpClient
import io.github.kyle95wm.housetuner.data.EventLog
import io.github.kyle95wm.housetuner.data.NightModeParams
import java.util.Locale

data class AudioTrack(val id: String, val label: String, val selected: Boolean)

private const val NO_RECORDING = "Couldn't get the recording from the server"

/** What audio-description tracks are called in the Audio menu and in a saved choice. */
const val AUDIO_DESCRIPTION = "Audio description"

/** A narrated track describing the picture for blind viewers (HLS CHARACTERISTICS
 *  public.accessibility.describes-video). Providers often name it just "English". */
private fun Format.describesVideo(): Boolean = roleFlags and C.ROLE_FLAG_DESCRIBES_VIDEO != 0

/**
 * An audio track picked on this TV, kept across channels and restarts: the same language
 * and format (and name, for HLS tracks) is picked on every channel that has one.
 */
data class AudioPref(val language: String?, val mime: String?, val label: String?) {
    fun encode(): String = listOf(language, mime, label).joinToString("|") { it.orEmpty().replace("|", "") }

    companion object {
        fun decode(s: String?): AudioPref? {
            val p = s?.split('|') ?: return null
            if (p.size != 3) return null
            return AudioPref(p[0].ifEmpty { null }, p[1].ifEmpty { null }, p[2].ifEmpty { null })
        }
    }
}


/**
 * Time-shift: [positionMs] into a recording [durationMs] long so far. [atMs] is the moment
 * playing and [startMs] the recording's oldest kept moment (server clock, epoch ms; null if
 * the playlist has no clock).
 */
data class ShiftPosition(val atMs: Long?, val startMs: Long?, val positionMs: Long, val durationMs: Long) {
    /** How far behind the newest recorded moment, which is live (give or take a segment). */
    val behindMs: Long get() = (durationMs - positionMs).coerceAtLeast(0)
}

data class PlaybackState(
    val buffering: Boolean = false,
    val playing: Boolean = false,
    val error: String? = null,
    val audioTracks: List<AudioTrack> = emptyList(),
    val hasCaptions: Boolean = false,
    /** How many channels the playing audio has (2 stereo, 6 for 5.1), when known. */
    val audioChannels: Int? = null,
    /** Key press to first frame for the last zap, in ms. */
    val lastZapMs: Long? = null,
)

/**
 * Wraps ExoPlayer for live TV: a short start-up buffer for quick zaps, the provider's
 * user agent per stream, captions on/off for every channel, and audio track choice.
 */
@OptIn(UnstableApi::class)
class PlayerController(
    private val context: Context,
    httpClient: OkHttpClient,
    serverClient: OkHttpClient,
    private val token: () -> String?,
) {
    // Direct mode: the provider's URL, with the provider's user agent.
    private val dataSourceFactory = OkHttpDataSource.Factory(httpClient)
    // TS streams: always look for CEA-608 captions in the video. By default Media3 only does
    // when the stream's header announces them, and IPTV streams rarely do.
    private fun extractors() = DefaultExtractorsFactory().setTsSubtitleFormats(
        listOf(Format.Builder().setSampleMimeType(MimeTypes.APPLICATION_CEA608).setAccessibilityChannel(1).build()),
    )
    private val mediaSourceFactory = DefaultMediaSourceFactory(dataSourceFactory, extractors())
    // Proxy mode: our server, over the pinned HTTPS client, with this TV's token.
    private val serverDataSourceFactory = OkHttpDataSource.Factory(serverClient)
    private val serverMediaSourceFactory = DefaultMediaSourceFactory(serverDataSourceFactory, extractors())
    private val endedAt = ArrayDeque<Long>()

    /** Night Mode's compressor and limiter, and the sink that has Dolby decoded for them. */
    private val nightMode = NightMode()

    val player: ExoPlayer = ExoPlayer.Builder(context)
        .setRenderersFactory(object : DefaultRenderersFactory(context) {
            override fun buildAudioSink(
                context: Context,
                enableFloatOutput: Boolean,
                enableAudioOutputPlaybackParams: Boolean,
            ): AudioSink? = super.buildAudioSink(context, enableFloatOutput, enableAudioOutputPlaybackParams)
                ?.let { NightModeAudioSink(it, nightMode) }
        })
        .setMediaSourceFactory(mediaSourceFactory)
        .setLoadControl(
            DefaultLoadControl.Builder()
                // Start after 0.7 s of video instead of the default 2.5 s: the biggest zap-time win.
                .setBufferDurationsMs(15_000, 50_000, 700, 2_000)
                .build()
        )
        .build()

    private val _state = MutableStateFlow(PlaybackState())
    val state: StateFlow<PlaybackState> = _state.asStateFlow()

    private val _running = MutableStateFlow(false)
    /** The picture is moving: not paused, stopped, buffering or failed. */
    val running: StateFlow<Boolean> = _running.asStateFlow()

    /** Called on errors the controller can't fix itself (the caller re-tunes or gives up). */
    var onFatalError: ((PlaybackException) -> Unit)? = null

    private var zapStartedAt = 0L
    /** Called when a stream shows its first picture. */
    var onFirstFrame: (() -> Unit)? = null
    /** The audio track to pick on every channel (null: each channel's default). */
    var audioPreference: AudioPref? = null
    /** Called when the viewer picks an audio track (to save it). */
    var onAudioPicked: ((AudioPref) -> Unit)? = null
    private var audioMatched = false // the preference was applied to this channel already
    private val audioOverrides = mutableMapOf<String, Pair<Tracks.Group, Int>>()

    init {
        nightMode.bind(player)
        player.addListener(object : Player.Listener {
            override fun onIsPlayingChanged(isPlaying: Boolean) {
                _running.value = isPlaying
            }

            override fun onPlaybackStateChanged(playbackState: Int) {
                noteStall(playbackState)
                _state.value = _state.value.copy(
                    buffering = playbackState == Player.STATE_BUFFERING,
                    playing = playbackState == Player.STATE_READY,
                )
                if (playbackState == Player.STATE_ENDED) {
                    when {
                        recording -> onRecordingEnded?.invoke()
                        catchup -> onCatchupEnded?.invoke()
                        // The recording's playlist ended (ENDLIST): the server stopped it for good.
                        shifted -> onShiftEnded?.invoke()
                        else -> liveStreamEnded()
                    }
                }
            }

            override fun onTimelineChanged(timeline: Timeline, reason: Int) {
                if (shifted) startShiftAt()
            }

            override fun onRenderedFirstFrame() {
                onFirstFrame?.invoke()
                if (zapStartedAt > 0) {
                    _state.value = _state.value.copy(lastZapMs = SystemClock.elapsedRealtime() - zapStartedAt)
                    zapStartedAt = 0
                }
            }

            override fun onTracksChanged(tracks: Tracks) = publishTracks(tracks)

            override fun onPlayerError(error: PlaybackException) {
                if (error.errorCode == PlaybackException.ERROR_CODE_BEHIND_LIVE_WINDOW) {
                    if (shifted) {
                        // Paused so long the server dropped this part of the recording (it keeps
                        // ~3 h): carry on from the oldest part it still has.
                        EventLog.add("Time-shift: this part of the recording was dropped, playing from the oldest kept")
                        onShiftTrimmed?.invoke()
                    } else {
                        // Fell behind the live edge (e.g. after a long stall): jump back to live.
                        EventLog.add("Fell behind the live window: jumped back to live")
                    }
                    // Time-shift: 0 is the oldest part kept. (Its default position would be
                    // too, by EXT-X-START, but not from a server that leaves that out.)
                    if (shifted) player.seekTo(0) else player.seekToDefaultPosition()
                    player.prepare()
                    return
                }
                EventLog.add("Player error ${error.errorCodeName}: ${causes(error)}")
                _state.value = _state.value.copy(error = describe(error), buffering = false, playing = false)
                onFatalError?.invoke(error)
            }
        })
    }


    /** Marks the moment the viewer asked for a channel, for zap timing. */
    fun markZapStart() {
        zapStartedAt = SystemClock.elapsedRealtime()
        // The banner shows the new channel from now: its sound isn't known until it loads.
        _state.value = _state.value.copy(audioChannels = null)
    }

    /** A channel change fell through and the last channel plays on: show its sound again. */
    fun showPlayingAudio() = publishTracks(player.currentTracks)

    /**
     * A live stream shouldn't end. When it does (the provider dropped it, or the proxy
     * restarted it), reconnect a few times before giving up.
     */
    private fun liveStreamEnded() {
        val now = SystemClock.elapsedRealtime()
        while (endedAt.isNotEmpty() && now - endedAt.first() > 60_000) endedAt.removeFirst()
        endedAt.addLast(now)
        if (endedAt.size <= 5) {
            EventLog.add("Stream ended: reconnecting (${endedAt.size} in the last minute)")
            player.seekToDefaultPosition()
            // prepare() keeps playWhenReady: a live channel the viewer paused stays paused.
            player.prepare()
        } else {
            EventLog.add("Stream ended ${endedAt.size} times in a minute: giving up on it")
            _state.value = _state.value.copy(error = "The stream keeps stopping", buffering = false, playing = false)
            onFatalError?.invoke(PlaybackException("stream ended", null, PlaybackException.ERROR_CODE_IO_UNSPECIFIED))
        }
    }

    /** Playing a past programme: a seekable file, not live. */
    var catchup = false
        private set
    /** Catch-up reached the end of the programme. */
    var onCatchupEnded: (() -> Unit)? = null

    /** Playing one of the server's recordings: a file, perhaps still growing. */
    var recording = false
        private set
    /** A recording played to its end. */
    var onRecordingEnded: (() -> Unit)? = null

    /** Playing this TV's own recording of a paused live channel (time-shift), not live. */
    var shifted = false
        private set
    /** The recording ended for good (the provider gave up on the channel). */
    var onShiftEnded: (() -> Unit)? = null
    /** Where playback should begin (or carry on) is older than the server still keeps. */
    var onShiftTrimmed: (() -> Unit)? = null
    /** The recording's moment to start at (server clock, ms), once its playlist has loaded. */
    private var shiftStartAtMs: Long? = null
    /** Seek to [shiftStartAtMs] (false: it's the recording's start, only checked for being dropped). */
    private var shiftSeek = false

    /**
     * Night Mode for the channel playing ([value] null: off). A change while it plays
     * applies at once; [play] takes the new channel's own.
     */
    fun setNightMode(value: NightModeParams?) = nightMode.set(value, restartAudio = true)

    /** Whether Night Mode is on for the channel playing, and whether this TV can apply it. */
    val nightStatus: StateFlow<NightStatus> get() = nightMode.status

    /** Whether Night Mode is on for the channel playing (as set, whether or not it can apply). */
    val nightModeOn: Boolean get() = nightMode.params != null

    fun play(
        url: String,
        userAgent: String,
        proxied: Boolean = false,
        catchup: Boolean = false,
        night: NightModeParams? = null,
    ) {
        this.catchup = catchup
        shifted = false
        recording = false
        shiftStartAtMs = null
        // Before the new stream: its sound is then decoded (or not) from the start.
        nightMode.set(night, restartAudio = false)
        dataSourceFactory.setUserAgent(userAgent)
        endedAt.clear()
        val factory = if (proxied) {
            serverDataSourceFactory.setDefaultRequestProperties(
                token()?.let { mapOf("Authorization" to "Bearer $it") } ?: emptyMap()
            )
            serverMediaSourceFactory
        } else {
            mediaSourceFactory
        }
        val item = MediaItem.Builder()
            .setUri(url)
            .apply { if (url.contains(".m3u8", ignoreCase = true)) setMimeType(MimeTypes.APPLICATION_M3U8) }
            .setLiveConfiguration(
                if (catchup) {
                    MediaItem.LiveConfiguration.UNSET
                } else if (url.contains(".m3u8", ignoreCase = true)) {
                    // HLS from a provider (Plex, Pluto: straight or relayed by the server) comes
                    // in pieces of 6 s or so, and its newest piece is already ~11 s behind the
                    // clock times in the playlist, which Media3 measures from. 4 s (or the
                    // playlist's own 3 pieces) then means always waiting for the next piece.
                    // 30 s leaves ~3 pieces in hand, and no speeding up to close in.
                    MediaItem.LiveConfiguration.Builder()
                        .setTargetOffsetMs(30_000)
                        .setMinPlaybackSpeed(1f)
                        .setMaxPlaybackSpeed(1f)
                        .build()
                } else {
                    MediaItem.LiveConfiguration.Builder().setTargetOffsetMs(4_000).build()
                }
            )
            .build()
        load(factory, item)
    }

    private fun load(factory: DefaultMediaSourceFactory, item: MediaItem, startPositionMs: Long? = null) {
        _state.value = _state.value.copy(error = null, audioTracks = emptyList(), hasCaptions = false, audioChannels = null)
        // The last channel's audio choice doesn't apply here: the preference decides.
        audioMatched = false
        player.trackSelectionParameters = player.trackSelectionParameters.buildUpon()
            .clearOverridesOfType(C.TRACK_TYPE_AUDIO)
            .build()
        if (startPositionMs != null) {
            player.setMediaSource(factory.createMediaSource(item), startPositionMs)
        } else {
            player.setMediaSource(factory.createMediaSource(item))
        }
        player.prepare()
        player.play()
    }

    /**
     * Time-shift: play the server's recording of this lease's channel ([url], on our server,
     * with this TV's token), from [atMs] (server clock, ms: the playlist's PROGRAM-DATE-TIME)
     * or, if that's unknown, [fromPositionMs] into it.
     *
     * The playlist grows (a live HLS playlist), so Media3 treats it as live: left alone it
     * would play faster to creep up on the newest part, and might start there. So the speed
     * is held at exactly 1×, no target offset is set (the 4 s used for live would mean "start
     * 4 s from the end"), and playback starts at position 0 of the window, the start of the
     * recording (the playlist's EXT-X-START says so too). [atMs], when later than that, is
     * sought to once the playlist's clock is known. [fromStart]: [atMs] is the recording's own
     * start, so play from position 0 and only check it hasn't been dropped (the first segment's
     * clock can be a few seconds off the server's start time, which isn't worth a seek).
     */
    fun playShift(url: String, atMs: Long?, fromPositionMs: Long = 0, night: NightModeParams? = null, fromStart: Boolean = false) {
        catchup = false
        recording = false
        shifted = true
        shiftStartAtMs = atMs
        shiftSeek = !fromStart
        loadOurPlaylist(url, if (atMs != null) 0 else fromPositionMs, night)
    }

    /**
     * One of the server's recordings ([url], with this TV's token), from [fromMs] into it.
     * Made already, its playlist is complete; still being made, it grows, and is played the way
     * a pause's recording is: from where we say, at exactly 1×.
     */
    fun playRecording(url: String, fromMs: Long, night: NightModeParams? = null) {
        catchup = false
        shifted = false
        recording = true
        shiftStartAtMs = null
        loadOurPlaylist(url, fromMs, night)
    }

    /** Whether the recording playing is still being made, as its playlist says. */
    val recordingGrows: Boolean get() = recording && player.isCurrentMediaItemDynamic

    private fun loadOurPlaylist(url: String, fromMs: Long, night: NightModeParams?) {
        nightMode.set(night, restartAudio = false)
        endedAt.clear()
        serverDataSourceFactory.setDefaultRequestProperties(
            token()?.let { mapOf("Authorization" to "Bearer $it") } ?: emptyMap()
        )
        val item = MediaItem.Builder()
            .setUri(url)
            .setMimeType(MimeTypes.APPLICATION_M3U8)
            .setLiveConfiguration(
                MediaItem.LiveConfiguration.Builder()
                    .setMinPlaybackSpeed(1f)
                    .setMaxPlaybackSpeed(1f)
                    .build()
            )
            .build()
        load(serverMediaSourceFactory, item, startPositionMs = fromMs.coerceAtLeast(0))
    }

    /** The recording's playlist has loaded (or grown): go to [shiftStartAtMs], once. */
    private fun startShiftAt() {
        val at = shiftStartAtMs ?: return
        val w = shiftWindow()?.takeIf { !it.isPlaceholder } ?: return // not loaded yet
        if (w.windowStartTimeMs == C.TIME_UNSET) { shiftStartAtMs = null; return } // no clock in the playlist
        shiftStartAtMs = null
        val into = at - w.windowStartTimeMs
        when {
            // Asked for a moment the server has already dropped: it plays from the oldest kept.
            into < -60_000 -> { EventLog.add("Time-shift: the start was dropped (${secs(-into)} missing)"); onShiftTrimmed?.invoke() }
            // Already there (the start of the recording, a second or so out).
            into < 2_000 || !shiftSeek -> Unit
            else -> player.seekTo(if (w.durationMs != C.TIME_UNSET) into.coerceAtMost(w.durationMs - 3_000).coerceAtLeast(0) else into)
        }
    }

    private fun shiftWindow(): Timeline.Window? {
        val tl = player.currentTimeline
        if (tl.isEmpty) return null
        return tl.getWindow(player.currentMediaItemIndex, Timeline.Window())
    }

    /** Where time-shift playback is: see [ShiftPosition]. Null when not time-shifted. */
    fun shiftPosition(): ShiftPosition? {
        if (!shifted) return null
        val w = shiftWindow()
        val start = w?.windowStartTimeMs?.takeIf { it != C.TIME_UNSET }
        val pos = player.currentPosition
        return ShiftPosition(start?.let { it + pos }, start, pos, durationMs)
    }

    /** How far behind live the player is, or null if it can't tell (not playing, or not live). */
    fun liveOffsetMs(): Long? =
        player.currentLiveOffset.takeIf { it != androidx.media3.common.C.TIME_UNSET && player.isPlaying }

    // -- Catch-up controls.
    val positionMs: Long get() = player.currentPosition
    val durationMs: Long get() = player.duration.takeIf { it != C.TIME_UNSET } ?: 0L
    val paused: Boolean get() = !player.playWhenReady

    fun seekBy(deltaMs: Long) {
        val d = durationMs
        val to = (player.currentPosition + deltaMs).coerceAtLeast(0).let { if (d > 0) it.coerceAtMost(d - 1_000) else it }
        player.seekTo(to)
    }

    fun seekTo(ms: Long) = player.seekTo(ms.coerceAtLeast(0))

    fun setPaused(paused: Boolean) {
        player.playWhenReady = !paused
    }

    fun togglePause() {
        player.playWhenReady = !player.playWhenReady
    }

    fun stop() {
        catchup = false
        shifted = false
        recording = false
        shiftStartAtMs = null
        player.stop()
        player.clearMediaItems()
    }

    /** Multi view: only one picture plays its sound. Switched off, not turned down (Dolby
     *  sent to a soundbar ignores the volume). Kept across channel changes. */
    fun setSound(on: Boolean) {
        player.trackSelectionParameters = player.trackSelectionParameters.buildUpon()
            .setTrackTypeDisabled(C.TRACK_TYPE_AUDIO, !on)
            .build()
    }

    fun setCaptions(on: Boolean) {
        val language = Locale.getDefault().language
        player.trackSelectionParameters = player.trackSelectionParameters.buildUpon()
            .setTrackTypeDisabled(C.TRACK_TYPE_TEXT, !on)
            .setPreferredTextLanguage(if (on) language else null)
            .setSelectUndeterminedTextLanguage(on)
            .build()
    }

    fun selectAudio(id: String) {
        val (group, index) = audioOverrides[id] ?: return
        val f = group.getTrackFormat(index)
        audioMatched = true
        EventLog.add("Audio picked: ${f.label ?: f.language ?: "?"} (${f.sampleMimeType?.removePrefix("audio/")})")
        // An audio-description pick is saved under that name, so it's only ever matched
        // to another audio-description track, whatever the provider calls it.
        val label = if (f.describesVideo()) AUDIO_DESCRIPTION else f.label
        onAudioPicked?.invoke(AudioPref(f.language?.lowercase(), f.sampleMimeType, label))
        player.trackSelectionParameters = player.trackSelectionParameters.buildUpon()
            .setOverrideForType(TrackSelectionOverride(group.mediaTrackGroup, index))
            .build()
    }

    fun release() {
        nightMode.release()
        player.release()
    }

    /** Pick the preferred audio track on this channel, once: the viewer can still change it. */
    private fun matchAudioPreference(tracks: Tracks) {
        val pref = audioPreference ?: return
        if (audioMatched) return
        var best: Pair<Tracks.Group, Int>? = null
        var bestScore = 0
        val wantsDescription = pref.label == AUDIO_DESCRIPTION
        for (group in tracks.groups) {
            if (group.type != C.TRACK_TYPE_AUDIO) continue
            for (i in 0 until group.length) {
                if (!group.isTrackSupported(i)) continue
                val f = group.getTrackFormat(i)
                // Never switch to audio description unless that's what was picked, and
                // the other way round: same language and name isn't enough.
                if (f.describesVideo() != wantsDescription) continue
                val lang = f.language?.lowercase()
                var score = 0
                if (pref.language != null && lang == pref.language) score += 4
                if (pref.label != null && (wantsDescription || f.label == pref.label)) score += 2
                if (pref.mime != null && f.sampleMimeType == pref.mime) score += 1
                // Language (or the exact name) must match: a format alone isn't a choice.
                if (score >= 2 && score > bestScore) { best = group to i; bestScore = score }
            }
        }
        if (tracks.groups.none { it.type == C.TRACK_TYPE_AUDIO && it.length > 0 }) return
        audioMatched = true
        val (group, i) = best ?: return
        if (group.isTrackSelected(i)) return
        player.trackSelectionParameters = player.trackSelectionParameters.buildUpon()
            .setOverrideForType(TrackSelectionOverride(group.mediaTrackGroup, i))
            .build()
    }

    private fun publishTracks(tracks: Tracks) {
        matchAudioPreference(tracks)
        audioOverrides.clear()
        val audio = mutableListOf<AudioTrack>()
        var hasText = false
        var playing: Int? = null
        for ((g, group) in tracks.groups.withIndex()) {
            when (group.type) {
                C.TRACK_TYPE_AUDIO -> for (i in 0 until group.length) {
                    if (!group.isTrackSupported(i)) continue
                    val f = group.getTrackFormat(i)
                    val id = "$g:$i"
                    audioOverrides[id] = group to i
                    val lang = f.language?.takeIf { it != "und" }?.let {
                        Locale.forLanguageTag(it).getDisplayLanguage(Locale.getDefault())
                    }
                    val label = if (f.describesVideo()) {
                        AUDIO_DESCRIPTION + (lang?.let { " ($it)" } ?: "")
                    } else {
                        listOfNotNull(f.label, lang.takeIf { f.label == null })
                            .firstOrNull() ?: "Track ${audio.size + 1}"
                    }
                    val channels = when (f.channelCount) {
                        1 -> " · mono"; 2 -> " · stereo"; 6 -> " · 5.1"; 8 -> " · 7.1"; else -> ""
                    }
                    audio += AudioTrack(id, label + channels, group.isTrackSelected(i))
                    if (group.isTrackSelected(i) && f.channelCount > 0) playing = f.channelCount
                }
                C.TRACK_TYPE_TEXT -> if (group.length > 0) hasText = true
            }
        }
        _state.value = _state.value.copy(audioTracks = audio, hasCaptions = hasText, audioChannels = playing)
    }

    // -- Stalls: playing, then waiting for data.
    private var lastState = Player.STATE_IDLE
    private var stallStart = 0L

    private fun noteStall(state: Int) {
        val now = SystemClock.elapsedRealtime()
        if (state == Player.STATE_BUFFERING && lastState == Player.STATE_READY) stallStart = now
        if (state != Player.STATE_BUFFERING && stallStart > 0) {
            if (state == Player.STATE_READY) EventLog.add("Stalled ${secs(now - stallStart)}")
            stallStart = 0
        }
        lastState = state
    }

    /**
     * The HTTP status a playlist (.m3u8) request was refused with, e.g. 404 when the server no
     * longer has a recording. Not for segments: one missing there may just have been dropped
     * as the recording was trimmed, and reopening carries on from what's kept.
     */
    fun playlistRefused(e: PlaybackException): Int? = generateSequence<Throwable>(e) { it.cause }.take(6)
        .filterIsInstance<HttpDataSource.InvalidResponseCodeException>().firstOrNull()
        ?.takeIf { it.dataSpec.uri.path.orEmpty().endsWith(".m3u8") }?.responseCode

    private fun secs(ms: Long?): String = if (ms == null) "?" else String.format(Locale.US, "%.1f s", ms / 1000.0)

    /** "SampleQueueMappingException: Unable to bind…" for each cause, outermost first. */
    private fun causes(e: Throwable): String = generateSequence(e) { it.cause }.take(4)
        .joinToString(" ← ") { t -> t.javaClass.simpleName + (t.message?.let { ": ${it.take(120)}" } ?: "") }

    private fun describe(e: PlaybackException): String = when (e.errorCode) {
        PlaybackException.ERROR_CODE_IO_BAD_HTTP_STATUS -> if (recording) NO_RECORDING else "The provider refused the stream"
        PlaybackException.ERROR_CODE_IO_NETWORK_CONNECTION_FAILED,
        PlaybackException.ERROR_CODE_IO_NETWORK_CONNECTION_TIMEOUT -> if (recording) NO_RECORDING else "Couldn't reach the provider"
        PlaybackException.ERROR_CODE_PARSING_CONTAINER_MALFORMED,
        PlaybackException.ERROR_CODE_PARSING_MANIFEST_MALFORMED -> if (recording) "The recording is damaged here" else "The stream data is damaged"
        PlaybackException.ERROR_CODE_DECODER_INIT_FAILED,
        PlaybackException.ERROR_CODE_DECODING_FORMAT_UNSUPPORTED -> "This TV can't decode this channel's video or audio"
        else -> "Playback failed (${e.errorCodeName})"
    }
}
