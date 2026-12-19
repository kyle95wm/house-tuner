package io.github.kyle95wm.housetuner.ui

import androidx.compose.ui.graphics.Color

/**
 * The app's colours: navy-greys with a gold highlight.
 */
object Tuner {
    val Navy = Color(0xFF14213D)        // text on the highlight
    val Gold = Color(0xFFFCA311)        // the highlight
    val Head = Gold                     // headings, bars and outlines
    val Panel = Color(0xF20E1320)       // overlay panels, slightly see-through
    val PanelSolid = Color(0xFF0E1320)
    val Tip = Color(0xFF0B1220)         // button labels on the HUD
    val Row = Color(0xFF1C2438)
    val Text = Color(0xFFE6E9EF)
    val Muted = Color(0xFF8B94A7)
    val Error = Color(0xFFF87171)
    val OnError = Navy                  // text on a button in the error colour
    val Live = Color(0xFFFF5A5F)
    val LiveBar = Color(0xFFE5484D)     // "● LIVE" beside the progress bar
    /** The Live button's dot, on a button whose text is [ink]. */
    fun liveDot(@Suppress("UNUSED_PARAMETER") ink: Color) = LiveBar
}
