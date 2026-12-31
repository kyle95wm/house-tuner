package io.github.kyle95wm.housetuner.player

import android.content.Context
import androidx.annotation.OptIn
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.MimeTypes
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.okhttp.OkHttpDataSource
import androidx.media3.exoplayer.DefaultLoadControl
import androidx.media3.exoplayer.DefaultRenderersFactory
import androidx.media3.exoplayer.audio.AudioSink
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import okhttp3.OkHttpClient
import io.github.kyle95wm.housetuner.data.EventLog
import io.github.kyle95wm.housetuner.data.NightModeParams

/**
 * The second picture (multi view): a live channel beside the main one. Plain playback, none
 * of the main player's extras (pause, catch-up, sync, captions), but Night Mode, for when
 * it has the sound. Its sound starts
 * switched off, not just turned down: Dolby sent to a soundbar ignores the volume, and two
 * players' sound would fight over the output.
 */
@OptIn(UnstableApi::class)
class SecondPlayer(
    context: Context,
    httpClient: OkHttpClient,
    serverClient: OkHttpClient,
    private val token: () -> String?,
) {
    data class State(val buffering: Boolean = false, val error: String? = null)

    private val dataSourceFactory = OkHttpDataSource.Factory(httpClient)
    private val mediaSourceFactory = DefaultMediaSourceFactory(dataSourceFactory)
    private val serverDataSourceFactory = OkHttpDataSource.Factory(serverClient)
    private val serverMediaSourceFactory = DefaultMediaSourceFactory(serverDataSourceFactory)

    /** Night Mode for its sound, as the main player has (it applies while this one has it). */
    private val nightMode = NightMode("Second picture: ")

    val player: ExoPlayer = ExoPlayer.Builder(context)
        .setRenderersFactory(object : DefaultRenderersFactory(context) {
            override fun buildAudioSink(
                context: Context,
                enableFloatOutput: Boolean,
                enableAudioOutputPlaybackParams: Boolean,
            ): AudioSink? = super.buildAudioSink(context, enableFloatOutput, enableAudioOutputPlaybackParams)
                ?.let { NightModeAudioSink(it, nightMode) }
        })
        .setLoadControl(
            DefaultLoadControl.Builder().setBufferDurationsMs(15_000, 50_000, 700, 2_000).build()
        )
        .build()

    private val _state = MutableStateFlow(State())
    val state: StateFlow<State> = _state.asStateFlow()

    private val _running = MutableStateFlow(false)
    /** The picture is moving: not stopped, buffering or failed. */
    val running: StateFlow<Boolean> = _running.asStateFlow()

    /** It stopped playing for good (the caller says so and closes it). */
    var onFatalError: ((String) -> Unit)? = null

    init {
        nightMode.bind(player)
        setSound(false)
        player.addListener(object : Player.Listener {
            override fun onIsPlayingChanged(isPlaying: Boolean) {
                _running.value = isPlaying
            }

            override fun onPlaybackStateChanged(playbackState: Int) {
                _state.value = _state.value.copy(buffering = playbackState == Player.STATE_BUFFERING)
                if (playbackState == Player.STATE_ENDED) fail("The channel stopped")
            }

            override fun onPlayerError(error: PlaybackException) {
                // Fallen behind live: start again from the live edge, as the main player does.
                if (error.errorCode == PlaybackException.ERROR_CODE_BEHIND_LIVE_WINDOW) {
                    player.seekToDefaultPosition()
                    player.prepare()
                    return
                }
                EventLog.add("Second picture: ${error.errorCodeName}")
                fail(
                    if (error.errorCode in DECODER_ERRORS) "This TV can't show two pictures of this channel at once"
                    else "The channel stopped"
                )
            }
        })
    }

    private fun fail(message: String) {
        _state.value = State(error = message)
        onFatalError?.invoke(message)
    }

    fun play(url: String, userAgent: String, proxied: Boolean, night: NightModeParams? = null) {
        // Before the new stream: its sound is then decoded (or not) from the start.
        nightMode.set(night, restartAudio = false)
        dataSourceFactory.setUserAgent(userAgent)
        val factory = if (proxied) {
            serverDataSourceFactory.setDefaultRequestProperties(
                token()?.let { mapOf("Authorization" to "Bearer $it") } ?: emptyMap()
            )
            serverMediaSourceFactory
        } else mediaSourceFactory
        val hls = url.contains(".m3u8", ignoreCase = true)
        val item = MediaItem.Builder()
            .setUri(url)
            .apply { if (hls) setMimeType(MimeTypes.APPLICATION_M3U8) }
            .setLiveConfiguration(
                // As the main player: HLS from a provider needs more room behind live.
                if (hls) MediaItem.LiveConfiguration.Builder().setTargetOffsetMs(30_000)
                    .setMinPlaybackSpeed(1f).setMaxPlaybackSpeed(1f).build()
                else MediaItem.LiveConfiguration.Builder().setTargetOffsetMs(4_000).build()
            )
            .build()
        _state.value = State(buffering = true)
        player.setMediaSource(factory.createMediaSource(item))
        player.prepare()
        player.play()
    }

    /** Play this picture's sound (only one picture has it). */
    fun setSound(on: Boolean) {
        player.trackSelectionParameters = player.trackSelectionParameters.buildUpon()
            .setTrackTypeDisabled(C.TRACK_TYPE_AUDIO, !on)
            .build()
    }

    fun stop() {
        player.stop()
        player.clearMediaItems()
        _state.value = State()
    }

    /** The channel's Night Mode setting changed while it plays. */
    fun setNightMode(value: NightModeParams?) = nightMode.set(value, restartAudio = true)

    fun release() {
        nightMode.release()
        player.release()
    }

    private companion object {
        val DECODER_ERRORS = setOf(
            PlaybackException.ERROR_CODE_DECODER_INIT_FAILED,
            PlaybackException.ERROR_CODE_DECODER_QUERY_FAILED,
            PlaybackException.ERROR_CODE_DECODING_FAILED,
            PlaybackException.ERROR_CODE_DECODING_FORMAT_EXCEEDS_CAPABILITIES,
            PlaybackException.ERROR_CODE_DECODING_FORMAT_UNSUPPORTED,
        )
    }
}
