package io.github.kyle95wm.housetuner.ui

import android.os.SystemClock
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.focusable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.LocalContentColor
import androidx.tv.material3.Surface
import androidx.tv.material3.Text
import kotlinx.coroutines.delay
import io.github.kyle95wm.housetuner.data.Channel

enum class TransportIcon { Rewind, Play, Pause, Forward, Live }

/**
 * Playback controls, shown above the HUD's buttons on Up: a seek bar (focused first; Left and
 * Right skip back 10 s / ahead 30 s, faster when held), then rewind, play/pause, fast forward
 * and back to live. A paused live channel resumes from the server's recording of it (behind
 * live, seekable within what's recorded; Live catches up), or through catch-up where the
 * server can't record it. Live channels rewind through catch-up, where the channel keeps
 * past programmes. Down from the icons goes back to the HUD's buttons.
 */
@Composable
fun TransportControls(vm: AppViewModel, ch: Channel, onExit: () -> Unit) {
    val catchup by vm.catchup.collectAsStateWithLifecycle()
    val livePaused by vm.livePaused.collectAsStateWithLifecycle()
    val shifted by vm.shifted.collectAsStateWithLifecycle()
    val rec by vm.recPlaying.collectAsStateWithLifecycle()
    var tick by remember { mutableLongStateOf(0L) }
    LaunchedEffect(Unit) { while (true) { tick = SystemClock.elapsedRealtime(); delay(500) } }
    val nowS = run { @Suppress("UNUSED_EXPRESSION") tick; System.currentTimeMillis() / 1000 }
    val (on, _) = nowNextOf(vm, ch, rememberNowS())
    val seek = remember { FocusRequester() }
    val playPause = remember { FocusRequester() }
    LaunchedEffect(Unit) { delay(30); runCatching { seek.requestFocus() } }

    val cu = catchup
    val r = rec
    val paused = if (cu != null || shifted || r != null) run { @Suppress("UNUSED_EXPRESSION") tick; vm.player.paused } else livePaused
    val sp = if (shifted) run { @Suppress("UNUSED_EXPRESSION") tick; vm.player.shiftPosition() } else null
    val canRewind = cu != null || shifted || r != null || (ch.catchupDays > 0 && on != null)

    fun down(ev: androidx.compose.ui.input.key.KeyEvent, k: Key) = ev.type == KeyEventType.KeyDown && ev.key == k

    Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
        // ---- seek bar
        var seekFocused by remember { mutableStateOf(false) }
        Column(
            Modifier.fillMaxWidth()
                .focusRequester(seek)
                .onFocusChanged { seekFocused = it.isFocused }
                .onPreviewKeyEvent { ev ->
                    if (ev.type != KeyEventType.KeyDown) return@onPreviewKeyEvent false
                    val fast = ev.nativeKeyEvent.repeatCount > 3
                    when (ev.key) {
                        Key.DirectionLeft -> { vm.skip(if (fast) -60_000 else -10_000); true }
                        Key.DirectionRight -> { vm.skip(if (fast) 120_000 else 30_000); true }
                        Key.DirectionCenter, Key.Enter -> { vm.togglePause(); true }
                        Key.DirectionDown -> { runCatching { playPause.requestFocus() }; true }
                        Key.DirectionUp -> true
                        else -> false
                    }
                }
                .focusable()
                .then(if (seekFocused) Modifier.border(2.dp, Tuner.Head, RoundedCornerShape(8.dp)) else Modifier)
                .padding(horizontal = 10.dp, vertical = 6.dp),
        ) {
            val (fraction, left, right) = when {
                r != null -> {
                    val at = vm.player.positionMs
                    val all = vm.player.durationMs
                    Triple((at.toFloat() / all.coerceAtLeast(1)).coerceIn(0f, 1f), mmss(at), if (all > 0) mmss(all) else "")
                }
                // The recording of a pause: from where it starts to live (its newest part).
                sp != null -> Triple(
                    (sp.positionMs.toFloat() / sp.durationMs.coerceAtLeast(1)).coerceIn(0f, 1f),
                    sp.startMs?.let { clock(it / 1000) } ?: "",
                    "Live",
                )
                cu != null -> {
                    // Measure against the whole programme: the provider's file may cover only part of it.
                    val at = cu.start + vm.player.positionMs / 1000
                    val span = (cu.stop - cu.programmeStart).coerceAtLeast(1)
                    Triple(((at - cu.programmeStart).toFloat() / span).coerceIn(0f, 1f), clock(at), clock(cu.stop))
                }
                on != null -> Triple(on.progress(nowS), clock(on.start), clock(on.stop))
                else -> Triple(1f, "", "")
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    when {
                        r != null -> r.title
                        cu != null -> "⟲ ${cu.title}"
                        // What was on at the moment playing, not what's on now.
                        sp != null -> sp.atMs?.let { ms -> vm.programmeTitleAt(ch, ms / 1000) } ?: ch.name
                        on != null -> on.title
                        else -> ch.name
                    },
                    color = Tuner.Text, fontSize = 15.sp, fontWeight = FontWeight.SemiBold, maxLines = 1,
                    overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f),
                )
                Text(
                    when {
                        sp != null -> (if (paused) "❚❚ Paused · " else "") + behindLive(sp.behindMs)
                        paused -> "❚❚ Paused"
                        r != null -> if (vm.player.recordingGrows) "Still recording" else "Recording"
                        cu != null -> "Catch-up"
                        else -> "● LIVE"
                    },
                    color = if (cu == null && r == null && !paused) Tuner.LiveBar else Tuner.Head,
                    fontSize = 13.sp, fontWeight = FontWeight.Bold,
                )
            }
            Spacer(Modifier.height(6.dp))
            Box(Modifier.fillMaxWidth().height(if (seekFocused) 8.dp else 5.dp).background(Color.Black.copy(alpha = 0.4f), RoundedCornerShape(4.dp))) {
                Box(Modifier.fillMaxHeight().fillMaxWidth(fraction).background(Tuner.Head, RoundedCornerShape(4.dp)))
            }
            Spacer(Modifier.height(4.dp))
            Row {
                Text(left, color = Tuner.Muted, fontSize = 12.sp, modifier = Modifier.weight(1f))
                if (seekFocused) {
                    Text(
                        when {
                            shifted -> "◀ 10 s   ·   30 s ▶   ·   Live catches up"
                            canRewind -> "◀ 10 s   ·   30 s ▶"
                            else -> "${ch.name} can't rewind (no catch-up)"
                        },
                        color = Tuner.Muted, fontSize = 12.sp, modifier = Modifier.weight(1f),
                    )
                }
                Text(right, color = Tuner.Muted, fontSize = 12.sp)
            }
        }
        // ---- icons
        Row(
            horizontalArrangement = Arrangement.spacedBy(10.dp, Alignment.CenterHorizontally),
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth().onPreviewKeyEvent { ev ->
                when {
                    down(ev, Key.DirectionUp) -> { runCatching { seek.requestFocus() }; true }
                    down(ev, Key.DirectionDown) -> { onExit(); true }
                    else -> false
                }
            },
        ) {
            TransportButton(TransportIcon.Rewind, enabled = canRewind, onClick = { vm.skip(-10_000) })
            TransportButton(
                if (paused) TransportIcon.Play else TransportIcon.Pause,
                onClick = { vm.togglePause() },
                modifier = Modifier.focusRequester(playPause),
            )
            TransportButton(TransportIcon.Forward, enabled = cu != null || shifted || r != null, onClick = { vm.skip(30_000) })
            TransportButton(TransportIcon.Live, enabled = cu != null || livePaused || shifted || r != null, onClick = { vm.backToLive() }, label = "Live")
        }
    }
}

/** "12 min behind live", for the recording of a pause. */
fun behindLive(ms: Long): String {
    val min = ms / 60_000
    return when {
        min < 1 -> "Under a minute behind live"
        min < 60 -> "$min min behind live"
        else -> "${min / 60} h ${"%02d".format(min % 60)} min behind live"
    }
}

@Composable
private fun TransportButton(
    icon: TransportIcon,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    enabled: Boolean = true,
    label: String? = null,
) {
    Surface(
        onClick = onClick,
        enabled = enabled,
        modifier = modifier.height(44.dp),
        shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(22.dp)),
        colors = buttonColors(),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1.08f),
    ) {
        Row(Modifier.fillMaxHeight().padding(horizontal = 16.dp), verticalAlignment = Alignment.CenterVertically) {
            val c = LocalContentColor.current.copy(alpha = if (enabled) 1f else 0.35f)
            Canvas(Modifier.size(20.dp)) { drawTransport(icon, c) }
            if (label != null) {
                Spacer(Modifier.width(8.dp))
                Text(label, fontSize = 15.sp, fontWeight = FontWeight.SemiBold, color = c)
            }
        }
    }
}

private fun DrawScope.drawTransport(icon: TransportIcon, c: Color) {
    val w = size.width
    val h = size.height
    fun tri(x0: Float, x1: Float) = Path().apply {
        moveTo(x0, 0f); lineTo(x1, h / 2); lineTo(x0, h); close()
    }
    when (icon) {
        TransportIcon.Play -> drawPath(tri(w * 0.15f, w * 0.9f), c)
        TransportIcon.Pause -> {
            drawRect(c, Offset(w * 0.18f, 0f), Size(w * 0.22f, h))
            drawRect(c, Offset(w * 0.6f, 0f), Size(w * 0.22f, h))
        }
        TransportIcon.Forward -> { drawPath(tri(0f, w / 2), c); drawPath(tri(w / 2, w), c) }
        TransportIcon.Rewind -> { drawPath(tri(w / 2, 0f), c); drawPath(tri(w, w / 2), c) }
        TransportIcon.Live -> drawCircle(Tuner.liveDot(c.copy(alpha = 1f)).copy(alpha = c.alpha), radius = w * 0.3f)
    }
}
