package io.github.kyle95wm.housetuner.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.layout.layout
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.LocalContentColor
import androidx.tv.material3.Surface
import androidx.tv.material3.Text
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin

enum class HudIcon { Guide, Search, Sports, Captions, Audio, Favourite, Previous, TwoPictures, Record, Recordings, Info, Update }

/**
 * A round icon button for the player HUD. Its name (with any state, like "Captions on")
 * appears in a small bubble above it while it has focus, drawn over whatever is above
 * without moving anything.
 */
@Composable
fun HudIconButton(
    icon: HudIcon,
    label: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    /** Captions on / channel already a favourite: the icon is drawn filled. */
    active: Boolean = false,
    /** A small gold dot, e.g. an update waiting. */
    badge: Boolean = false,
    /** Holding OK, e.g. captions: their style. */
    onLongClick: (() -> Unit)? = null,
) {
    var focused by remember { mutableStateOf(false) }
    Box(contentAlignment = Alignment.TopCenter) {
        Surface(
            onClick = onClick,
            onLongClick = onLongClick,
            modifier = modifier.size(48.dp).onFocusChanged { focused = it.isFocused },
            shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(24.dp)),
            colors = buttonColors(),
            scale = ClickableSurfaceDefaults.scale(focusedScale = 1.12f),
        ) {
            Box(Modifier.size(48.dp), contentAlignment = Alignment.Center) {
                val c = LocalContentColor.current
                Canvas(Modifier.size(24.dp)) { drawHudIcon(icon, c, active) }
                if (badge) Box(
                    Modifier.align(Alignment.TopEnd).padding(top = 8.dp, end = 8.dp).size(9.dp)
                        .background(if (focused) Tuner.Navy else Tuner.Head, RoundedCornerShape(5.dp)),
                )
            }
        }
        if (focused) Tooltip(label)
    }
}

/** A label centred above its parent, taking no space in the layout. */
@Composable
private fun Tooltip(text: String) {
    Box(
        Modifier.layout { measurable, _ ->
            val p = measurable.measure(Constraints())
            layout(0, 0) { p.place(-p.width / 2, -p.height - 10.dp.roundToPx()) }
        },
    ) {
        Box(
            Modifier
                .background(Tuner.Tip, RoundedCornerShape(6.dp))
                .border(1.dp, Tuner.Head.copy(alpha = 0.6f), RoundedCornerShape(6.dp))
                .padding(horizontal = 10.dp, vertical = 4.dp),
        ) {
            Text(text, color = Tuner.Text, fontSize = 14.sp, fontWeight = FontWeight.SemiBold, maxLines = 1)
        }
    }
}

private fun DrawScope.drawHudIcon(icon: HudIcon, c: Color, active: Boolean) {
    val w = size.width
    val h = size.height
    val sw = w * 0.09f
    val line = Stroke(width = sw, cap = StrokeCap.Round)
    when (icon) {
        HudIcon.Guide -> {
            // A grid: an outline with a channel column and programme rows.
            drawRoundRect(c, Offset(sw / 2, h * 0.12f), Size(w - sw, h * 0.76f), CornerRadius(w * 0.1f), style = line)
            drawLine(c, Offset(w * 0.34f, h * 0.12f), Offset(w * 0.34f, h * 0.88f), sw)
            drawLine(c, Offset(sw / 2, h * 0.37f), Offset(w - sw / 2, h * 0.37f), sw)
            drawLine(c, Offset(sw / 2, h * 0.63f), Offset(w - sw / 2, h * 0.63f), sw)
            drawLine(c, Offset(w * 0.66f, h * 0.37f), Offset(w * 0.66f, h * 0.63f), sw)
        }
        HudIcon.Search -> {
            drawCircle(c, radius = w * 0.29f, center = Offset(w * 0.42f, h * 0.42f), style = line)
            drawLine(c, Offset(w * 0.64f, h * 0.64f), Offset(w * 0.92f, h * 0.92f), sw * 1.4f, StrokeCap.Round)
        }
        HudIcon.Sports -> {
            // A basketball: a circle, its cross seams, and a curved seam each side.
            drawCircle(c, radius = w * 0.42f, style = line)
            drawLine(c, Offset(w * 0.5f, h * 0.08f), Offset(w * 0.5f, h * 0.92f), sw)
            drawLine(c, Offset(w * 0.08f, h * 0.5f), Offset(w * 0.92f, h * 0.5f), sw)
            drawArc(c, -60f, 120f, false, Offset(w * -0.12f, h * 0.2f), Size(w * 0.6f, h * 0.6f), style = line)
            drawArc(c, 120f, 120f, false, Offset(w * 0.52f, h * 0.2f), Size(w * 0.6f, h * 0.6f), style = line)
        }
        HudIcon.Captions -> {
            // A screen with two caption lines; filled when captions are on.
            val tl = Offset(sw / 2, h * 0.16f)
            val sz = Size(w - sw, h * 0.68f)
            if (active) drawRoundRect(c, tl, sz, CornerRadius(w * 0.12f))
            else drawRoundRect(c, tl, sz, CornerRadius(w * 0.12f), style = line)
            // On a filled screen the lines take the button's own colour (gold when focused).
            val ink = if (!active) c else if (c == Tuner.Navy) Tuner.Gold else Tuner.Row
            drawLine(ink, Offset(w * 0.2f, h * 0.45f), Offset(w * 0.42f, h * 0.45f), sw, StrokeCap.Round)
            drawLine(ink, Offset(w * 0.54f, h * 0.45f), Offset(w * 0.8f, h * 0.45f), sw, StrokeCap.Round)
            drawLine(ink, Offset(w * 0.2f, h * 0.62f), Offset(w * 0.6f, h * 0.62f), sw, StrokeCap.Round)
            if (!active) drawLine(c, Offset(w * 0.08f, h * 0.92f), Offset(w * 0.92f, h * 0.08f), sw, StrokeCap.Round)
        }
        HudIcon.Audio -> {
            // A speaker with two sound waves.
            val speaker = Path().apply {
                moveTo(w * 0.08f, h * 0.36f); lineTo(w * 0.26f, h * 0.36f); lineTo(w * 0.5f, h * 0.14f)
                lineTo(w * 0.5f, h * 0.86f); lineTo(w * 0.26f, h * 0.64f); lineTo(w * 0.08f, h * 0.64f); close()
            }
            drawPath(speaker, c)
            drawArc(c, -50f, 100f, false, Offset(w * 0.42f, h * 0.3f), Size(w * 0.32f, h * 0.4f), style = line)
            drawArc(c, -55f, 110f, false, Offset(w * 0.4f, h * 0.14f), Size(w * 0.56f, h * 0.72f), style = line)
        }
        HudIcon.Favourite -> {
            val star = Path()
            for (i in 0 until 10) {
                val r = if (i % 2 == 0) w * 0.48f else w * 0.2f
                val a = -PI / 2 + i * PI / 5
                val x = w / 2 + (r * cos(a)).toFloat()
                val y = h * 0.53f + (r * sin(a)).toFloat()
                if (i == 0) star.moveTo(x, y) else star.lineTo(x, y)
            }
            star.close()
            if (active) drawPath(star, c) else drawPath(star, c, style = Stroke(width = sw * 0.9f))
        }
        HudIcon.Previous -> {
            // Two arrows swapping: the channel before this one.
            drawLine(c, Offset(w * 0.12f, h * 0.32f), Offset(w * 0.82f, h * 0.32f), sw, StrokeCap.Round)
            drawPath(Path().apply { moveTo(w * 0.04f, h * 0.32f); lineTo(w * 0.3f, h * 0.14f); lineTo(w * 0.3f, h * 0.5f); close() }, c)
            drawLine(c, Offset(w * 0.18f, h * 0.7f), Offset(w * 0.88f, h * 0.7f), sw, StrokeCap.Round)
            drawPath(Path().apply { moveTo(w * 0.96f, h * 0.7f); lineTo(w * 0.7f, h * 0.52f); lineTo(w * 0.7f, h * 0.88f); close() }, c)
        }
        HudIcon.TwoPictures -> {
            // Two screens side by side; the second filled while it's showing.
            val sz = Size(w * 0.44f, h * 0.44f)
            drawRoundRect(c, Offset(sw / 2, h * 0.28f), sz, CornerRadius(w * 0.06f), style = line)
            if (active) drawRoundRect(c, Offset(w * 0.56f - sw / 2, h * 0.28f), sz, CornerRadius(w * 0.06f))
            else drawRoundRect(c, Offset(w * 0.56f - sw / 2, h * 0.28f), sz, CornerRadius(w * 0.06f), style = line)
        }
        HudIcon.Record -> {
            // The red dot in a ring; filled right up while it's recording.
            val dot = if (c == Tuner.Navy) c else Tuner.LiveBar
            drawCircle(c, radius = w * 0.42f, style = line)
            drawCircle(dot, radius = w * if (active) 0.42f else 0.22f)
        }
        HudIcon.Recordings -> {
            // A shelf of recordings: a play triangle with lines beside it.
            drawPath(Path().apply { moveTo(w * 0.06f, h * 0.2f); lineTo(w * 0.44f, h * 0.44f); lineTo(w * 0.06f, h * 0.68f); close() }, c)
            drawLine(c, Offset(w * 0.56f, h * 0.28f), Offset(w * 0.94f, h * 0.28f), sw, StrokeCap.Round)
            drawLine(c, Offset(w * 0.56f, h * 0.56f), Offset(w * 0.94f, h * 0.56f), sw, StrokeCap.Round)
            drawLine(c, Offset(w * 0.08f, h * 0.84f), Offset(w * 0.94f, h * 0.84f), sw, StrokeCap.Round)
        }
        HudIcon.Info -> {
            drawCircle(c, radius = w * 0.44f, style = line)
            drawCircle(c, radius = sw * 0.75f, center = Offset(w / 2, h * 0.3f))
            drawLine(c, Offset(w / 2, h * 0.46f), Offset(w / 2, h * 0.74f), sw * 1.2f, StrokeCap.Round)
        }
        HudIcon.Update -> {
            // An arrow down into a tray.
            drawLine(c, Offset(w / 2, h * 0.06f), Offset(w / 2, h * 0.6f), sw * 1.2f, StrokeCap.Round)
            drawPath(Path().apply { moveTo(w * 0.26f, h * 0.42f); lineTo(w / 2, h * 0.7f); lineTo(w * 0.74f, h * 0.42f); close() }, c)
            drawLine(c, Offset(w * 0.08f, h * 0.68f), Offset(w * 0.08f, h * 0.92f), sw, StrokeCap.Round)
            drawLine(c, Offset(w * 0.08f, h * 0.92f), Offset(w * 0.92f, h * 0.92f), sw, StrokeCap.Round)
            drawLine(c, Offset(w * 0.92f, h * 0.92f), Offset(w * 0.92f, h * 0.68f), sw, StrokeCap.Round)
        }
    }
}
