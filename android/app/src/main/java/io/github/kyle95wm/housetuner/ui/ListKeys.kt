package io.github.kyle95wm.housetuner.ui

import android.view.KeyEvent
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.tv.material3.LocalContentColor
import androidx.tv.material3.Text

/**
 * A new press of [code], not one being held. Lists go round from one end to the other on a
 * new press only: holding Down stops at the bottom instead of racing past it.
 */
internal fun newPress(ev: androidx.compose.ui.input.key.KeyEvent, code: Int) =
    ev.type == KeyEventType.KeyDown && ev.nativeKeyEvent.keyCode == code && ev.nativeKeyEvent.repeatCount == 0

/** On a list's last row: Down goes round to the top. */
internal fun Modifier.wrapDown(toTop: () -> Unit) =
    onPreviewKeyEvent { ev -> newPress(ev, KeyEvent.KEYCODE_DPAD_DOWN).also { if (it) toTop() } }

/** On a list's first row: Up goes round to the bottom. */
internal fun Modifier.wrapUp(toBottom: () -> Unit) =
    onPreviewKeyEvent { ev -> newPress(ev, KeyEvent.KEYCODE_DPAD_UP).also { if (it) toBottom() } }

/** "1 channel", "5 channels". */
internal fun channelCount(n: Int) = if (n == 1) "1 channel" else "$n channels"

/** The box beside a channel while several are being picked. */
@Composable
internal fun Tick(on: Boolean, size: Int = 20, color: Color = LocalContentColor.current) {
    val shape = RoundedCornerShape(4.dp)
    Box(
        Modifier.size(size.dp).border(2.dp, color, shape).background(if (on) color else Color.Transparent, shape),
        contentAlignment = Alignment.Center,
    ) {
        if (on) Text("✓", color = if (color == Tuner.Navy) Tuner.Gold else Tuner.PanelSolid, fontSize = (size * 0.65f).sp,
            lineHeight = (size * 0.7f).sp, fontWeight = FontWeight.Bold)
    }
}
