package io.github.kyle95wm.housetuner.ui

import android.view.ViewGroup
import android.widget.FrameLayout
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.media3.common.Player
import androidx.media3.common.text.Cue
import androidx.media3.common.text.CueGroup
import androidx.media3.common.util.UnstableApi
import androidx.media3.ui.CaptionStyleCompat
import androidx.media3.ui.PlayerView
import androidx.media3.ui.SubtitleView
import androidx.tv.material3.Text
import kotlinx.coroutines.delay
import io.github.kyle95wm.housetuner.data.CaptionLook

/**
 * Draws the player's captions in this TV's chosen look. It replaces PlayerView's own caption
 * view with one of ours in the same place (sized to the picture), so cues can be moved to the
 * top of the screen before they're drawn.
 */
@UnstableApi
class CaptionRenderer(playerView: PlayerView) : Player.Listener {
    private val view = SubtitleView(playerView.context)
    private var raw: List<Cue> = emptyList()
    private var look: CaptionLook? = null

    init {
        val theirs = playerView.subtitleView
        val frame = theirs?.parent as? ViewGroup ?: playerView
        theirs?.visibility = android.view.View.GONE
        frame.addView(view, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        view.applyLook(null)
    }

    fun attach(player: Player) {
        player.addListener(this)
        raw = player.currentCues.cues
        render()
    }

    fun detach(player: Player) = player.removeListener(this)

    fun setLook(l: CaptionLook?) {
        look = l
        view.applyLook(l)
        render()
    }

    override fun onCues(cueGroup: CueGroup) {
        raw = cueGroup.cues
        render()
    }

    private fun render() = view.setCues(placeCues(raw, look))
}

/** Text size, colours and edges; with no look, Google TV's caption settings and the channel's own styling. */
@UnstableApi
fun SubtitleView.applyLook(look: CaptionLook?) {
    if (look == null) {
        setApplyEmbeddedStyles(true)
        setApplyEmbeddedFontSizes(true)
        setUserDefaultStyle()
        setUserDefaultTextSize()
        return
    }
    // The picked look always wins over colours, boxes and sizes the channel sends.
    setApplyEmbeddedStyles(false)
    setApplyEmbeddedFontSizes(false)
    setStyle(
        CaptionStyleCompat(
            look.textColor, look.backgroundColor, android.graphics.Color.TRANSPARENT,
            look.edgeType, android.graphics.Color.BLACK, null,
        ),
    )
    setFractionalTextSize(SubtitleView.DEFAULT_TEXT_SIZE_FRACTION * look.sizeScale)
}

/**
 * "Top" mirrors each caption's line from the bottom of the picture to the top, so captions the
 * channel stacks (two roll-up lines, say) keep their order. Captions with no line of their own
 * go just below the top edge.
 */
@UnstableApi
fun placeCues(cues: List<Cue>, look: CaptionLook?): List<Cue> {
    if (look?.atTop != true) return cues
    return cues.map { c ->
        val b = c.buildUpon()
        val anchor = when (c.lineAnchor) {
            Cue.ANCHOR_TYPE_START -> Cue.ANCHOR_TYPE_END
            Cue.ANCHOR_TYPE_END -> Cue.ANCHOR_TYPE_START
            else -> c.lineAnchor
        }
        when {
            c.line == Cue.DIMEN_UNSET -> b.setLine(0.06f, Cue.LINE_TYPE_FRACTION).setLineAnchor(Cue.ANCHOR_TYPE_START)
            c.lineType == Cue.LINE_TYPE_FRACTION -> b.setLine(1f - c.line, Cue.LINE_TYPE_FRACTION).setLineAnchor(anchor)
            // Line numbers count from the top (0, 1, …) or the bottom (-1, -2, …).
            else -> b.setLine(-c.line - 1f, Cue.LINE_TYPE_NUMBER).setLineAnchor(anchor)
        }
        b.build()
    }
}

// ---- the caption style panel (hold OK on the captions button) ------------------

private data class LookRow(val name: String, val options: List<String>, val get: (CaptionLook) -> Int, val set: (CaptionLook, Int) -> CaptionLook)

private val ROWS = listOf(
    LookRow("Text size", CaptionLook.SIZES.map { it.first }, { it.size }, { l, i -> l.copy(size = i) }),
    LookRow("Text colour", CaptionLook.COLORS.map { it.first }, { it.color }, { l, i -> l.copy(color = i) }),
    LookRow("Background", CaptionLook.BACKGROUNDS.map { it.first }, { it.background }, { l, i -> l.copy(background = i) }),
    LookRow("Edge", CaptionLook.EDGES, { it.edge }, { l, i -> l.copy(edge = i) }),
    LookRow("Position", CaptionLook.POSITIONS, { it.position }, { l, i -> l.copy(position = i) }),
)

@androidx.annotation.OptIn(UnstableApi::class)
@Composable
fun CaptionStyleOverlay(vm: AppViewModel, onClose: () -> Unit) {
    BackHandler(onBack = onClose)
    val saved by vm.captionLook.collectAsStateWithLifecycle()
    val captionsOn by vm.captionsOn.collectAsStateWithLifecycle()
    val look = saved ?: CaptionLook()
    val first = remember { FocusRequester() }
    val done = remember { FocusRequester() }
    LaunchedEffect(Unit) { delay(30); runCatching { first.requestFocus() } }
    SidePanel(460) {
        Column(Modifier.fillMaxSize().padding(horizontal = 32.dp, vertical = 22.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text("Caption style", color = Tuner.Head, fontSize = 22.sp, fontWeight = androidx.compose.ui.text.font.FontWeight.Bold)
            Text(
                if (saved == null) "Now: Google TV's caption settings" else "Saved on this TV, for every channel",
                color = Tuner.Muted, fontSize = 14.sp,
            )
            Spacer(Modifier.height(6.dp))
            CaptionPreview(saved, Modifier.size(396.dp, 130.dp))
            if (!captionsOn) Text("Captions are off: press OK on CC to turn them on", color = Tuner.Muted, fontSize = 13.sp)
            Spacer(Modifier.height(6.dp))
            ROWS.forEachIndexed { i, row ->
                val cur = row.get(look).coerceIn(row.options.indices)
                fun pick(d: Int) = vm.setCaptionLook(row.set(look, (cur + d + row.options.size) % row.options.size))
                ListRow(
                    onClick = { pick(1) },
                    height = 40,
                    modifier = (if (i == 0) Modifier.focusRequester(first).wrapUp { runCatching { done.requestFocus() } } else Modifier).onPreviewKeyEvent { ev ->
                        if (ev.type != KeyEventType.KeyDown) return@onPreviewKeyEvent false
                        when (ev.key) {
                            Key.DirectionLeft -> { pick(-1); true }
                            Key.DirectionRight -> { pick(1); true }
                            else -> false
                        }
                    },
                ) {
                    Text(row.name, fontSize = 16.sp, modifier = Modifier.width(140.dp))
                    Text("‹  ${row.options[cur]}  ›", fontSize = 16.sp)
                }
            }
            Spacer(Modifier.height(4.dp))
            Row(Modifier.wrapDown { runCatching { first.requestFocus() } }, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                TunerButton("Done", onClose, Modifier.focusRequester(done))
                if (saved != null) TunerButton("Use Google TV's", { vm.setCaptionLook(null) })
            }
        }
    }
}

/** A small picture with sample captions drawn exactly as the player would draw them. */
@UnstableApi
@Composable
private fun CaptionPreview(look: CaptionLook?, modifier: Modifier) {
    Box(
        modifier.clip(RoundedCornerShape(10.dp))
            .background(Brush.linearGradient(listOf(Color(0xFF3A6EA5), Color(0xFF8BB8D8), Color(0xFF4E7D3A))))
            .border(1.dp, Tuner.Head.copy(alpha = 0.5f), RoundedCornerShape(10.dp)),
        contentAlignment = Alignment.Center,
    ) {
        AndroidView(
            factory = { SubtitleView(it) },
            update = { v ->
                v.applyLook(look)
                val sample = Cue.Builder().setText("This is how captions\nwill look on this TV.").build()
                v.setCues(placeCues(listOf(sample), look))
            },
            modifier = Modifier.fillMaxSize(),
        )
    }
}
