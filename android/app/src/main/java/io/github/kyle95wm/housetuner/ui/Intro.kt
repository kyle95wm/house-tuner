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
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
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

/** Has the intro been shown since the app was last opened? Coming back after leaving the app
 *  resets it (Android keeps the app running after Home or Back, so a new run of it is rare).
 *  Not on leaving: the app is still drawn for a moment then, and would start the intro and its
 *  sound as it goes. */
object IntroState {
    var shown by mutableStateOf(false)

    /** Goes up each time the app is opened again, so an intro that was cut short starts over. */
    var opening by mutableIntStateOf(0)
        private set
    private var away = false

    /** One of Android's screens that the app itself opened is on top (voice search, installing
     *  an update): coming back from it isn't opening the app. */
    var ownScreen = false

    fun left() { away = !ownScreen }

    fun back() {
        if (!away) return
        away = false
        shown = false
        opening++
    }
}

/**
 * A short opening: the mark is drawn (drawMark, in IntroMark.kt) and the name fades in beside it.
 * Black with thin lines, so an OLED screen lights very little. It covers the app while the app
 * starts underneath; any button skips it. If the app isn't ready when it ends, the finished logo
 * stays up until it is.
 */
@Composable
fun Intro(
    ready: () -> Boolean,
    onDone: () -> Unit,
) {
    val t = remember { Animatable(0f) }          // 0..1 across the drawing
    val fade = remember { Animatable(1f) }       // the whole intro's opacity at the end
    val focus = remember { FocusRequester() }
    LaunchedEffect(Unit) {
        focus.requestFocus()
        t.animateTo(1f, tween(INTRO_DRAW_MS, easing = LinearEasing))
        delay(INTRO_HOLD_MS) // let the name sit for a moment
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
                visible = t.value >= INTRO_NAME_AT,
                enter = expandHorizontally(tween(450, easing = FastOutSlowInEasing)) + fadeIn(tween(450, 150)),
            ) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Spacer(Modifier.width(36.dp))
                    Text(
                        buildAnnotatedString {
                            append(Brand.LEAD)
                            withStyle(SpanStyle(color = Tuner.Head)) { append(Brand.TAIL) }
                        },
                        color = Tuner.Text, fontSize = 64.sp, fontWeight = FontWeight.Bold, softWrap = false,
                    )
                }
            }
        }
    }
}
