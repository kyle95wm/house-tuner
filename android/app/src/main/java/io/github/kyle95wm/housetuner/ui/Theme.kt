package io.github.kyle95wm.housetuner.ui

import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.MaterialTheme
import androidx.tv.material3.darkColorScheme

object Gtv {
    val Navy = Color(0xFF14213D)
    val Gold = Color(0xFFFCA311)
    val Panel = Color(0xF20E1320)       // overlay panels, slightly see-through
    val PanelSolid = Color(0xFF0E1320)
    val Row = Color(0xFF1C2438)
    val Text = Color(0xFFE6E9EF)
    val Muted = Color(0xFF8B94A7)
    val Error = Color(0xFFF87171)
}

@Composable
fun GtvTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = darkColorScheme(primary = Gtv.Gold, background = Color.Black, surface = Gtv.PanelSolid),
        content = content,
    )
}

/** Row colours: navy-grey when idle, gold with navy text when focused. */
@Composable
fun rowColors() = ClickableSurfaceDefaults.colors(
    containerColor = Color.Transparent,
    contentColor = Gtv.Text,
    focusedContainerColor = Gtv.Gold,
    focusedContentColor = Gtv.Navy,
    pressedContainerColor = Gtv.Gold,
    pressedContentColor = Gtv.Navy,
)

@Composable
fun buttonColors() = ClickableSurfaceDefaults.colors(
    containerColor = Gtv.Row,
    contentColor = Gtv.Text,
    focusedContainerColor = Gtv.Gold,
    focusedContentColor = Gtv.Navy,
    pressedContainerColor = Gtv.Gold,
    pressedContentColor = Gtv.Navy,
)
