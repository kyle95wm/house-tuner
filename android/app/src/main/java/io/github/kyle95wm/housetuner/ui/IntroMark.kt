package io.github.kyle95wm.housetuner.ui

import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathMeasure
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.graphics.vector.PathParser

// The mark, in the icon's 100×100 units.
private val ROOF = PathParser().parsePathString("M14,42 L50,12 L86,42").toPath()
private val G = PathParser().parsePathString("M71,50 A24,24 0 1,0 74,66 H54").toPath()
private val PLAY = PathParser().parsePathString("M44,57 L56,64 L44,71 Z").toPath()

internal const val INTRO_DRAW_MS = 1500
internal const val INTRO_NAME_AT = 0.62f   // how far through the drawing the name starts
internal const val INTRO_HOLD_MS = 900L    // after the drawing, to let the name sit

/** Fraction of [start, end] that [t] has covered, eased. */
private fun part(t: Float, start: Float, end: Float): Float {
    val x = ((t - start) / (end - start)).coerceIn(0f, 1f)
    return 1f - (1f - x) * (1f - x) * (1f - x)
}

/** The roof draws in, the G sweeps round and the play button appears. */
internal fun DrawScope.drawMark(t: Float) {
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
