package io.github.kyle95wm.housetuner.player

import android.media.audiofx.AudioEffect
import android.media.audiofx.DynamicsProcessing
import android.media.audiofx.LoudnessEnhancer
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.annotation.OptIn
import androidx.annotation.RequiresApi
import androidx.media3.common.C
import androidx.media3.common.Format
import androidx.media3.common.MimeTypes
import androidx.media3.common.Tracks
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.analytics.AnalyticsListener
import androidx.media3.exoplayer.audio.AudioSink
import androidx.media3.exoplayer.audio.ForwardingAudioSink
import androidx.media3.exoplayer.mediacodec.MediaCodecUtil
import io.github.kyle95wm.housetuner.data.EventLog
import io.github.kyle95wm.housetuner.data.NightModeParams
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.util.concurrent.ConcurrentHashMap

/** What Night Mode is doing on this TV, for the channel banner. */
enum class NightStatus {
    /** Off for this channel. */
    Off,
    /** On (or about to be, while the sound starts). */
    On,
    /** On for this channel, but this TV can't apply it (no decoder for its sound, or no effect). */
    CantApply,
}

/**
 * Night Mode: a compressor and a limiter on the sound, set per channel on the admin page.
 *
 * Android's DynamicsProcessing does the work, attached to the player's audio session: one
 * full-range compressor band with makeup gain, then a limiter (Android 9+). Older Android
 * has no DynamicsProcessing, so it gets a fixed +9 dB LoudnessEnhancer, which limits on
 * its own.
 *
 * An effect only touches sound the TV decodes itself. A channel with Dolby sound normally
 * goes to the TV or receiver undecoded (passthrough), so while Night Mode is on,
 * [NightModeAudioSink] says it can't take Dolby, and ExoPlayer decodes it instead. That is
 * only done when this TV has a decoder for it: without one, the sound stays passthrough
 * and Night Mode can't apply (better than no sound at all).
 */
@OptIn(UnstableApi::class)
/** [logPrefix] marks its lines in the event log (the second picture has its own). */
class NightMode(private val logPrefix: String = "") : AnalyticsListener {
    /** The values in use, or null while Night Mode is off. */
    @Volatile
    var params: NightModeParams? = null
        private set

    private val _status = MutableStateFlow(NightStatus.Off)
    val status: StateFlow<NightStatus> = _status.asStateFlow()

    private val effect = NightModeEffect(logPrefix)
    private var player: ExoPlayer? = null
    private var pcmOutput = false
    private var outputChannels: Int? = null
    private var restoringAudio = false
    private val handler = Handler(Looper.getMainLooper())
    private val restoreTimeout = Runnable { restoreAudio() }

    fun bind(player: ExoPlayer) {
        this.player = player
        player.addAnalyticsListener(this)
    }

    fun release() {
        handler.removeCallbacks(restoreTimeout)
        player?.removeAnalyticsListener(this)
        player = null
        effect.release()
    }

    /** Whether the sink must turn [format] down, so ExoPlayer decodes it for the effect. */
    fun forcesDecoding(format: Format): Boolean {
        val mime = format.sampleMimeType ?: return false
        return params != null && MimeTypes.isAudio(mime) && mime != MimeTypes.AUDIO_RAW && canDecode(mime)
    }

    /**
     * Turn Night Mode on with [value], retune it, or (null) turn it off. With [restartAudio]
     * (the channel's setting changed while it plays), the sound restarts if it has to
     * switch between passthrough and decoded; a new channel needs no restart.
     */
    fun set(value: NightModeParams?, restartAudio: Boolean) {
        val was = params
        if (value == was) return
        params = value
        if ((value == null) != (was == null)) _status.value = if (value == null) NightStatus.Off else NightStatus.On
        if (value != null && was != null) {
            effect.setParameters(value) // retuned in place
            return
        }
        EventLog.add(logPrefix + if (value != null) "Night Mode on" else "Night Mode off")
        if (value != null) effect.setParameters(value)
        attachEffect()
        val p = player ?: return
        val format = p.audioFormat
        val outputChanges = format != null && format.sampleMimeType != MimeTypes.AUDIO_RAW &&
            canDecode(format.sampleMimeType ?: "")
        // Undecoded sound this TV can't decode: it stays that way, so Night Mode can't apply.
        if (value != null && format != null && !pcmOutput && !outputChanges) _status.value = NightStatus.CantApply
        if (restartAudio && outputChanges && !restoringAudio && p.currentTracks.isTypeSelected(C.TRACK_TYPE_AUDIO)) {
            // The renderer decided passthrough or not when the sound started: turning the
            // audio off and on again (once the player confirms it's off) asks it again.
            // Picture and position carry on.
            restoringAudio = true
            p.trackSelectionParameters = p.trackSelectionParameters.buildUpon()
                .setTrackTypeDisabled(C.TRACK_TYPE_AUDIO, true).build()
            handler.postDelayed(restoreTimeout, 1_000)
        }
    }

    override fun onTracksChanged(eventTime: AnalyticsListener.EventTime, tracks: Tracks) {
        if (restoringAudio && !tracks.isTypeSelected(C.TRACK_TYPE_AUDIO)) restoreAudio()
    }

    private fun restoreAudio() {
        if (!restoringAudio) return
        restoringAudio = false
        handler.removeCallbacks(restoreTimeout)
        val p = player ?: return
        p.trackSelectionParameters = p.trackSelectionParameters.buildUpon()
            .setTrackTypeDisabled(C.TRACK_TYPE_AUDIO, false).build()
    }

    override fun onAudioTrackInitialized(eventTime: AnalyticsListener.EventTime, audioTrackConfig: AudioSink.AudioTrackConfig) {
        pcmOutput = audioTrackConfig.encoding in PCM && !audioTrackConfig.tunneling && !audioTrackConfig.offload
        outputChannels = Integer.bitCount(audioTrackConfig.channelConfig).takeIf { it > 0 }
        if (params != null) {
            EventLog.add(logPrefix + (
                if (pcmOutput) "Night Mode: decoded sound, ${outputChannels ?: "?"} channels"
                else "Night Mode can't apply: this TV has no decoder for this sound, so it goes out undecoded"
            ))
        }
        attachEffect()
        if (params != null && !pcmOutput) _status.value = NightStatus.CantApply
    }

    override fun onAudioSessionIdChanged(eventTime: AnalyticsListener.EventTime, audioSessionId: Int) = attachEffect()

    private fun attachEffect() {
        val p = player
        if (params != null && pcmOutput && p != null) {
            effect.attach(p.audioSessionId, outputChannels ?: 2)
            _status.value = if (effect.active) NightStatus.On else NightStatus.CantApply
        } else {
            effect.release()
        }
    }

    private companion object {
        val PCM = setOf(
            C.ENCODING_PCM_8BIT, C.ENCODING_PCM_16BIT, C.ENCODING_PCM_24BIT,
            C.ENCODING_PCM_32BIT, C.ENCODING_PCM_FLOAT,
        )
        private val decodable = ConcurrentHashMap<String, Boolean>()

        /** Whether this TV has a decoder for [mime] (Dolby Atmos in E-AC-3 decodes as E-AC-3). */
        fun canDecode(mime: String): Boolean = decodable.getOrPut(mime) {
            val mimes = if (mime == MimeTypes.AUDIO_E_AC3_JOC) listOf(mime, MimeTypes.AUDIO_E_AC3) else listOf(mime)
            mimes.any { m ->
                runCatching { MediaCodecUtil.getDecoderInfos(m, false, false).isNotEmpty() }.getOrDefault(false)
            }
        }
    }
}

/** The player's audio sink, which turns down undecoded sound while Night Mode needs it decoded. */
@OptIn(UnstableApi::class)
class NightModeAudioSink(sink: AudioSink, private val night: NightMode) : ForwardingAudioSink(sink) {
    override fun supportsFormat(format: Format): Boolean =
        !night.forcesDecoding(format) && super.supportsFormat(format)

    override fun getFormatSupport(format: Format): Int =
        if (night.forcesDecoding(format)) AudioSink.SINK_FORMAT_UNSUPPORTED else super.getFormatSupport(format)
}

/** The compressor and limiter, bound to one audio session. */
private class NightModeEffect(private val logPrefix: String) {
    private var dynamics: DynamicsProcessing? = null
    private var enhancer: LoudnessEnhancer? = null
    private var session = 0
    private var channels = 0
    private var params = NightModeParams()

    val active: Boolean get() = dynamics != null || enhancer != null

    fun setParameters(value: NightModeParams) {
        if (value == params) return
        params = value
        val d = dynamics ?: return
        if (Build.VERSION.SDK_INT >= 28 && runCatching {
                d.setMbcBandAllChannelsTo(0, band(value))
                d.setLimiterAllChannelsTo(limiter(value))
            }.isSuccess) return
        val (s, c) = session to channels
        release()
        attach(s, c)
    }

    fun attach(sessionId: Int, channelCount: Int) {
        val count = channelCount.coerceIn(1, 8)
        if (sessionId == session && count == channels && (dynamics != null || enhancer != null)) return
        release()
        if (sessionId == C.AUDIO_SESSION_ID_UNSET) return
        session = sessionId
        channels = count
        if (Build.VERSION.SDK_INT >= 28 && attachDynamics()) return
        attachEnhancer()
    }

    fun release() {
        dynamics?.let { runCatching { it.enabled = false }; runCatching { it.release() } }
        enhancer?.let { runCatching { it.enabled = false }; runCatching { it.release() } }
        dynamics = null
        enhancer = null
        session = 0
        channels = 0
    }

    @RequiresApi(28)
    private fun band(p: NightModeParams) = DynamicsProcessing.MbcBand(
        true, 20_000f, // in use, cutoff: one band for everything
        p.compressorAttackMs, p.compressorReleaseMs, p.compressorRatio, p.compressorThresholdDb, p.compressorKneeDb,
        -90f, 1f, // noise gate and expander off
        0f, p.compressorMakeupGainDb, // pre-gain, post-gain (makeup)
    )

    @RequiresApi(28)
    private fun limiter(p: NightModeParams) = DynamicsProcessing.Limiter(
        true, true, 0, // in use, enabled, every channel in one link group
        p.limiterAttackMs, p.limiterReleaseMs, p.limiterRatio, p.limiterThresholdDb,
        0f, // post-gain
    )

    @RequiresApi(28)
    private fun attachDynamics(): Boolean = try {
        val mbc = DynamicsProcessing.Mbc(true, true, 1).apply { setBand(0, band(params)) }
        val channel = DynamicsProcessing.Channel(0f, false, 0, true, 1, false, 0, true).apply {
            setMbc(mbc)
            setLimiter(limiter(params))
        }
        val config = DynamicsProcessing.Config.Builder(
            DynamicsProcessing.VARIANT_FAVOR_FREQUENCY_RESOLUTION, channels,
            false, 0, true, 1, false, 0, true, // pre-EQ off, one compressor band, post-EQ off, limiter on
        ).setPreferredFrameDuration(10f).setAllChannelsTo(channel).build()
        val d = DynamicsProcessing(0, session, config)
        dynamics = d
        check(d.setEnabled(true) == AudioEffect.SUCCESS && d.enabled) { "didn't enable" }
        EventLog.add(logPrefix + "Night Mode: compressor and limiter on ($channels channels)")
        true
    } catch (e: Exception) {
        EventLog.add(logPrefix + "Night Mode: DynamicsProcessing unavailable (${e.javaClass.simpleName}: ${e.message})")
        dynamics?.let { runCatching { it.release() } }
        dynamics = null
        false
    }

    private fun attachEnhancer() {
        try {
            val e = LoudnessEnhancer(session)
            enhancer = e
            e.setTargetGain(900) // +9 dB, limited by the effect itself
            check(e.setEnabled(true) == AudioEffect.SUCCESS && e.enabled) { "didn't enable" }
            EventLog.add(logPrefix + "Night Mode: this Android has no DynamicsProcessing, using a +9 dB loudness boost")
        } catch (e: Exception) {
            EventLog.add(logPrefix + "Night Mode: no sound effect available on this TV (${e.javaClass.simpleName})")
            enhancer?.let { runCatching { it.release() } }
            enhancer = null
            session = 0
            channels = 0
        }
    }
}
