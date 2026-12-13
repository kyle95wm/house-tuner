package io.github.kyle95wm.housetuner.ui

import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.basicMarquee
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.TextUnit
import androidx.tv.material3.Text

/**
 * One line of text. With [scroll] on, text too long to fit scrolls sideways after a pause
 * (a marquee), so long titles can be read; short text stays put. With it off, long text
 * ends in "…". Lists turn it on for the focused row only, so the screen isn't full of
 * moving text; banners and detail panels, which show one thing, turn it on always.
 */
@OptIn(ExperimentalFoundationApi::class)
@Composable
fun OneLine(
    text: String,
    scroll: Boolean,
    modifier: Modifier = Modifier,
    color: Color = Color.Unspecified,
    fontSize: TextUnit = TextUnit.Unspecified,
    fontWeight: FontWeight? = null,
) {
    Text(
        text,
        color = color,
        fontSize = fontSize,
        fontWeight = fontWeight,
        maxLines = 1,
        overflow = if (scroll) TextOverflow.Clip else TextOverflow.Ellipsis,
        modifier = if (scroll) {
            modifier.basicMarquee(iterations = Int.MAX_VALUE, initialDelayMillis = 1_500, repeatDelayMillis = 2_000)
        } else modifier,
    )
}
