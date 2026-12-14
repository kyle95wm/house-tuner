package io.github.kyle95wm.housetuner.ui

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandHorizontally
import androidx.compose.animation.fadeIn
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.focusable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.remember
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathMeasure
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.graphics.vector.PathParser
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.tv.material3.Text
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first

// The app's mark (a "G" under a roof, with a play button), in the icon's 100×100 units.
private val ROOF = PathParser().parsePathString("M14,42 L50,12 L86,42").toPath()
private val G = PathParser().parsePathString("M71,50 A24,24 0 1,0 74,66 H54").toPath()
private val PLAY = PathParser().parsePathString("M44,57 L56,64 L44,71 Z").toPath()

/** Did this run of the app already show the intro? Coming back from the background skips it. */
object IntroState { var shown = false }

/**
 * A short opening: the roof draws in, the G sweeps round, the play button appears and the name
 * fades in beside it. Black with thin lines, so an OLED screen lights very little. It covers the
 * app while the app starts underneath; any button skips it. If the app isn't ready when it ends,
 * the finished logo stays up until it is.
 */
@Composable
fun Intro(ready: () -> Boolean, onDone: () -> Unit) {
    val t = remember { Animatable(0f) }          // 0..1 across the drawing
    val fade = remember { Animatable(1f) }       // the whole intro's opacity at the end
    val focus = remember { FocusRequester() }
    LaunchedEffect(Unit) {
        focus.requestFocus()
        t.animateTo(1f, tween(1500, easing = LinearEasing))
        delay(900) // let the name sit for a moment
        snapshotFlow { ready() }.first { it }
        fade.animateTo(0f, tween(350))
        onDone()
    }
    Box(
        Modifier.fillMaxSize()
            .graphicsLayer { alpha = fade.value }
            .background(Color.Black)
            .focusRequester(focus).focusable()
            .onPreviewKeyEvent { if (it.type == KeyEventType.KeyDown) onDone(); true },
        contentAlignment = Alignment.Center,
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Canvas(Modifier.size(180.dp)) { drawMark(t.value) }
            AnimatedVisibility(
                visible = t.value > 0.62f,
                enter = expandHorizontally(tween(450, easing = FastOutSlowInEasing)) + fadeIn(tween(450, 150)),
            ) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Spacer(Modifier.width(36.dp))
                    Text(
                        buildAnnotatedString {
                            append(Brand.LEAD)
                            withStyle(SpanStyle(color = Tuner.Gold)) { append(Brand.TAIL) }
                        },
                        color = Tuner.Text, fontSize = 64.sp, fontWeight = FontWeight.Bold, softWrap = false,
                    )
                }
            }
        }
    }
}

/** Fraction of [start, end] that [t] has covered, eased. */
private fun part(t: Float, start: Float, end: Float): Float {
    val x = ((t - start) / (end - start)).coerceIn(0f, 1f)
    return 1f - (1f - x) * (1f - x) * (1f - x)
}

private fun DrawScope.drawMark(t: Float) {
    val roof = part(t, 0f, 0.35f)
    val g = part(t, 0.2f, 0.6f)
    val play = part(t, 0.5f, 0.68f)
    scale(size.width / 100f, size.height / 100f, pivot = Offset.Zero) {
        trace(ROOF, roof, Tuner.Gold)
        trace(G, g, Tuner.Muted)
        if (play > 0f) scale(play, play, pivot = Offset(48f, 64f)) {
            drawPath(PLAY, Tuner.Gold)
            drawPath(PLAY, Tuner.Gold, style = Stroke(2f, join = StrokeJoin.Round))
        }
    }
}

/** Draw the first [fraction] of [path], like a pen tracing it. */
private fun DrawScope.trace(path: Path, fraction: Float, color: Color) {
    if (fraction <= 0f) return
    val measure = PathMeasure().apply { setPath(path, false) }
    val part = Path()
    measure.getSegment(0f, measure.length * fraction, part, true)
    drawPath(part, color, style = Stroke(7f, cap = StrokeCap.Round, join = StrokeJoin.Round))
}
