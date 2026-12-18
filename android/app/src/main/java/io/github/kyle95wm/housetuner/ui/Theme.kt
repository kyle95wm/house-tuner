package io.github.kyle95wm.housetuner.ui

import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.LocalContentColor
import androidx.tv.material3.MaterialTheme
import androidx.tv.material3.darkColorScheme

@Composable
fun TunerTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = darkColorScheme(primary = Tuner.Gold, background = Color.Black, surface = Tuner.PanelSolid),
        content = content,
    )
}

/** [idle] for text in a row, except on the highlight, where greys and the highlight's own colour
 *  vanish: dark there, like the row's other text. */
@Composable
internal fun inRow(idle: Color) = if (LocalContentColor.current == Tuner.Navy) Tuner.Navy else idle

/** Row colours: clear when idle, the highlight with dark text when focused (Palette.kt). */
@Composable
fun rowColors() = ClickableSurfaceDefaults.colors(
    containerColor = Color.Transparent,
    contentColor = Tuner.Text,
    focusedContainerColor = Tuner.Gold,
    focusedContentColor = Tuner.Navy,
    pressedContainerColor = Tuner.Gold,
    pressedContentColor = Tuner.Navy,
)

@Composable
fun buttonColors() = ClickableSurfaceDefaults.colors(
    containerColor = Tuner.Row,
    contentColor = Tuner.Text,
    focusedContainerColor = Tuner.Gold,
    focusedContentColor = Tuner.Navy,
    pressedContainerColor = Tuner.Gold,
    pressedContentColor = Tuner.Navy,
)
