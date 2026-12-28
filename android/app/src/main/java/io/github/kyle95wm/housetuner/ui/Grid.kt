package io.github.kyle95wm.housetuner.ui

import android.view.KeyEvent
import androidx.activity.compose.BackHandler
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.slideInHorizontally
import androidx.compose.animation.slideOutHorizontally
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.focusable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.ClipOp
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.clipPath
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.nativeKeyCode
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.tv.material3.Text
import coil.compose.AsyncImage
import kotlinx.coroutines.delay
import io.github.kyle95wm.housetuner.data.Channel
import io.github.kyle95wm.housetuner.data.ChannelList
import io.github.kyle95wm.housetuner.data.LineupIndex
import io.github.kyle95wm.housetuner.data.Programme
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

private object GridLayout {
    val channelW = 200.dp
    val timeW = 654.dp        // 2 hours
    const val WINDOW_S = 2 * 3600L
    const val STEP_S = 30 * 60L
    val rowH = 38.dp
    const val BACK_S = 3 * 86_400L   // catch-up goes back 3 days at most
    const val AHEAD_S = 3 * 86_400L
}

/** A grid cell: a programme, or (no guide data) a filler spanning the window. */
private data class Cell(val start: Long, val stop: Long, val programme: Programme?)

private fun floorStep(s: Long) = s - Math.floorMod(s, GridLayout.STEP_S)

/**
 * The TV guide grid: channels of the current group down, time across (2 hours at a time).
 * The video keeps playing in the preview window at top left; the highlighted programme's
 * details are at top right. The grid keeps its own focus (row + programme) so remote keys
 * always move one programme or one channel.
 */
@Composable
fun GridOverlay(
    vm: AppViewModel,
    index: LineupIndex,
    current: Channel?,
    /** The channel playing: [current], unless a recording is. */
    playingId: Int?,
    listKey: String?,
    onTune: (Channel, String) -> Unit,
    onCatchup: (Channel, Programme, String) -> Unit,
    onMessage: (String) -> Unit,
    onClose: () -> Unit,
    /** Back: by default closes the grid (MainScreen makes it "Back twice to exit"). */
    onBack: () -> Unit = onClose,
    /** OK held: choose lists for these channels (the highlighted one, or the ones ticked), or
     *  record the highlighted programme. */
    onLists: (List<Channel>, Programme?) -> Unit = { _, _ -> },
    /** Several channels being picked, by id (null: not picking). OK then ticks a channel. */
    picked: Set<Int>? = null,
    onPicked: (Set<Int>?) -> Unit = {},
    /** The lists window is open over this. */
    covered: Boolean = false,
) {
    // Back returns to what's on now, if the highlight is elsewhere; then it slides out the
    // categories drawer, to switch list; with that out, Back (twice) is [onBack].
    var drawer by remember { mutableStateOf(false) }
    var chosenKey by remember { mutableStateOf<String?>(null) } // picked in the drawer
    // Keyed on the lineup: "On other TVs" changing mustn't move the grid.
    val list: ChannelList? = remember(index.lineup, listKey, current?.id, chosenKey) {
        chosenKey?.let { index.listsByKey[it] }
            ?: listKey?.let { index.listsByKey[it] }?.takeIf { l -> l.channels.any { it.id == current?.id } }
            ?: current?.let { index.defaultListFor(it) }
            ?: index.lists.firstOrNull { it.channels.isNotEmpty() && it.key != io.github.kyle95wm.housetuner.data.WATCHING_KEY }
    }
    val channels = list?.channels.orEmpty()
    val nowS = rememberNowS()
    val firstNow = remember { System.currentTimeMillis() / 1000 }
    var winStart by remember { mutableLongStateOf(floorStep(firstNow)) }
    var row by remember { mutableIntStateOf(channels.indexOfFirst { it.id == current?.id }.coerceAtLeast(0)) }
    var anchor by remember { mutableLongStateOf(firstNow) } // the time the highlight follows up and down
    var focusStart by remember { mutableStateOf<Long?>(null) } // start of the highlighted cell
    val version by vm.gridCache.version.collectAsStateWithLifecycle()
    val state = rememberLazyListState(initialFirstVisibleItemIndex = (row - 3).coerceAtLeast(0))
    val focus = remember { FocusRequester() }
    // Focus back on the grid when it opens, and when the drawer or a window over it closes.
    LaunchedEffect(drawer, covered) { if (!drawer && !covered) { delay(30); runCatching { focus.requestFocus() } } }
    // A list picked in the drawer starts on the playing channel if it's in it, else the top.
    var shownKey by remember { mutableStateOf(list?.key) }
    LaunchedEffect(list?.key) {
        if (list?.key == shownKey) return@LaunchedEffect
        shownKey = list?.key
        row = channels.indexOfFirst { it.id == current?.id }.coerceAtLeast(0)
        focusStart = null
        state.scrollToItem((row - 3).coerceAtLeast(0))
    }

    // What will be recorded has a red dot.
    val canRecord by vm.recordingsOn.collectAsStateWithLifecycle()
    LaunchedEffect(canRecord) { while (canRecord) { vm.loadRecordings(); delay(60_000) } }

    val winEnd = winStart + GridLayout.WINDOW_S
    // Load the rows on screen and a screenful either side, a little beyond the window.
    LaunchedEffect(winStart, state.firstVisibleItemIndex, list?.key) {
        val from = (state.firstVisibleItemIndex - 10).coerceAtLeast(0)
        val to = (state.firstVisibleItemIndex + 20).coerceAtMost(channels.size)
        if (from < to) vm.gridCache.want(channels.subList(from, to), winStart - 3600, winEnd + 3600)
    }

    fun cells(ch: Channel, from: Long, to: Long): List<Cell> {
        val progs = if (ch.epgId.isBlank()) emptyList() else vm.gridCache.programmes(ch.id, from, to)
        return if (progs.isEmpty()) listOf(Cell(from, to, null)) else progs.map { Cell(it.start, it.stop, it) }
    }

    fun rowCells(i: Int): List<Cell> = channels.getOrNull(i)?.let { cells(it, winStart - 12 * 3600, winEnd + 12 * 3600) }.orEmpty()

    // The highlighted cell: the one starting at focusStart in this row, else the one at the anchor time.
    fun cellAt(t: Long): Cell? {
        val cs = rowCells(row)
        return cs.firstOrNull { it.programme != null && t >= it.start && t < it.stop }
            ?: cs.firstOrNull { it.programme == null }?.let { Cell(winStart, winEnd, null) }
            ?: cs.minByOrNull { kotlin.math.abs(it.start - t) }
    }

    fun focused(): Cell? {
        @Suppress("UNUSED_EXPRESSION") version // re-read when data arrives
        val fs = focusStart
        return rowCells(row).firstOrNull { fs != null && it.start == fs && it.programme != null } ?: cellAt(anchor)
    }

    /** Back to what's on now on the highlighted channel. False if the highlight is already there. */
    fun returnToNow(): Boolean {
        val now = System.currentTimeMillis() / 1000
        val f = focused()
        if (f?.programme?.isOn(now) == true) return false
        // Nothing on now in this channel's guide: the nearest programme counts, so Back never gets stuck.
        if (now in winStart until winStart + GridLayout.WINDOW_S && f?.start == cellAt(now)?.start) return false
        winStart = floorStep(now)
        anchor = now
        focusStart = null
        return true
    }

    BackHandler { if (picked != null) onPicked(null) else if (drawer) onBack() else if (!returnToNow()) drawer = true }

    fun show(t: Long) {
        // Keep [t] on screen: scroll the window in 30-minute steps.
        while (t < winStart && winStart > firstNow - GridLayout.BACK_S) winStart -= GridLayout.STEP_S
        while (t >= winStart + GridLayout.WINDOW_S - 15 * 60 && winStart < firstNow + GridLayout.AHEAD_S) winStart += GridLayout.STEP_S
    }

    /** Stops at either end; a new press there goes round to the other. */
    fun moveRow(by: Int, newPress: Boolean) {
        if (channels.isEmpty()) return
        val last = channels.size - 1
        row = when {
            newPress && by > 0 && row >= last -> 0
            newPress && by < 0 && row <= 0 -> last
            else -> (row + by).coerceIn(0, last)
        }
        focusStart = null
    }

    fun moveTime(forward: Boolean) {
        val f = focused()
        val cs = rowCells(row).filter { it.programme != null }
        val next = when {
            f?.programme == null || cs.isEmpty() -> null
            forward -> cs.firstOrNull { it.start >= f.stop }
            else -> cs.lastOrNull { it.stop <= f.start }
        }
        if (next != null) {
            focusStart = next.start
            show(next.start)
            anchor = maxOf(next.start, winStart)
        } else {
            // No data that way: move the window itself.
            val step = if (forward) GridLayout.STEP_S else -GridLayout.STEP_S
            val target = (winStart + step).coerceIn(floorStep(firstNow - GridLayout.BACK_S), floorStep(firstNow + GridLayout.AHEAD_S))
            winStart = target
            anchor = if (forward) target + GridLayout.WINDOW_S - GridLayout.STEP_S else target
            focusStart = null
        }
    }

    /** The same time a day earlier or later (a remote's ⏪ / ⏩). */
    fun moveDay(forward: Boolean) {
        val step = if (forward) 86_400L else -86_400L
        val lo = floorStep(firstNow - GridLayout.BACK_S)
        val hi = floorStep(firstNow + GridLayout.AHEAD_S)
        val target = (winStart + step).coerceIn(lo, hi)
        if (target == winStart) { onMessage(if (forward) "That's as far ahead as the guide goes" else "That's as far back as the guide goes"); return }
        anchor = (anchor + (target - winStart)).coerceIn(target, target + GridLayout.WINDOW_S - GridLayout.STEP_S)
        winStart = target
        focusStart = null
    }

    LaunchedEffect(row) {
        // Keep the highlighted row fully on screen, with one row of context either side.
        val info = state.layoutInfo
        val full = info.visibleItemsInfo.filter { it.offset >= 0 && it.offset + it.size <= info.viewportEndOffset }
        val first = full.firstOrNull()?.index ?: state.firstVisibleItemIndex
        val last = full.lastOrNull()?.index ?: (first + 5)
        val span = (last - first).coerceAtLeast(2)
        if (row <= first) state.animateScrollToItem((row - 1).coerceAtLeast(0))
        else if (row >= last) state.animateScrollToItem((row - span + 1).coerceAtLeast(0))
    }

    fun pressOk() {
        val ch = channels.getOrNull(row)
        val p = focused()?.programme
        val now = System.currentTimeMillis() / 1000
        when {
            ch == null -> Unit
            picked != null -> onPicked(if (ch.id in picked) picked - ch.id else picked + ch.id)
            p == null || p.isOn(now) -> list?.let { onTune(ch, it.key) }
            p.start > now -> vm.askAboutProgramme(ch, p)
            ch.catchupDays > 0 && p.start >= now - ch.catchupDays * 86_400L -> list?.let { onCatchup(ch, p, it.key) }
            ch.catchupDays > 0 -> onMessage("${ch.name} keeps only ${ch.catchupDays} days")
            else -> onMessage("${ch.name} doesn't keep past programmes")
        }
    }
    var okDown by remember { mutableStateOf(false) } // OK went down here and hasn't been held yet

    val fc = run { @Suppress("UNUSED_EXPRESSION") version; focused() }
    val fch = channels.getOrNull(row)

    Box(
        Modifier.fillMaxSize().drawBehind {
            val hole = Rect(
                Offset(GuideLayout.previewX.toPx(), GuideLayout.previewY.toPx()),
                Size(GuideLayout.previewW.toPx(), GuideLayout.previewH.toPx()),
            )
            clipPath(Path().apply { addRect(hole) }, ClipOp.Difference) { drawRect(Tuner.PanelSolid) }
        }
            .focusRequester(focus)
            .focusable()
            .onPreviewKeyEvent { ev ->
                // OK acts when it's let go, so that holding it can choose lists instead.
                if (!drawer && ev.nativeKeyEvent.keyCode in OK_KEYS) {
                    val e = ev.nativeKeyEvent
                    when {
                        ev.type == KeyEventType.KeyUp -> { if (okDown) { okDown = false; pressOk() } }
                        e.repeatCount == 0 -> okDown = true
                        okDown && (e.isLongPress || e.eventTime - e.downTime >= OK_HOLD_MS) -> {
                            okDown = false
                            channels.getOrNull(row)?.let { onLists(index.pickedOr(picked, it), focused()?.programme) }
                        }
                    }
                    return@onPreviewKeyEvent true
                }
                if (ev.type != KeyEventType.KeyDown) return@onPreviewKeyEvent false
                okDown = false
                if (drawer) {
                    // The drawer has the keys; Right (or Guide) puts it away.
                    return@onPreviewKeyEvent when (ev.key.nativeKeyCode) {
                        KeyEvent.KEYCODE_DPAD_RIGHT -> { drawer = false; true }
                        KeyEvent.KEYCODE_GUIDE -> { onClose(); true }
                        else -> false
                    }
                }
                // Held keys speed up: remotes without Channel or Page keys (Google TV, Shield)
                // still get through thousands of channels and days of programmes quickly.
                val held = ev.nativeKeyEvent.repeatCount > 3
                val fresh = ev.nativeKeyEvent.repeatCount == 0
                when (ev.key.nativeKeyCode) {
                    KeyEvent.KEYCODE_DPAD_UP -> { moveRow(if (held) -5 else -1, fresh); true }
                    KeyEvent.KEYCODE_DPAD_DOWN -> { moveRow(if (held) 5 else 1, fresh); true }
                    // A remote with a Record button.
                    KeyEvent.KEYCODE_MEDIA_RECORD -> {
                        val ch = channels.getOrNull(row)
                        val p = focused()?.programme
                        if (fresh && canRecord && ch != null && p != null && p.stop > System.currentTimeMillis() / 1000) {
                            if (p.start > System.currentTimeMillis() / 1000) vm.askAboutProgramme(ch, p) else vm.record(ch, p)
                        }
                        true
                    }
                    KeyEvent.KEYCODE_MEDIA_REWIND -> { moveDay(false); true }
                    KeyEvent.KEYCODE_MEDIA_FAST_FORWARD -> { moveDay(true); true }
                    KeyEvent.KEYCODE_CHANNEL_UP, KeyEvent.KEYCODE_PAGE_UP -> { moveRow(-8, fresh); true }
                    KeyEvent.KEYCODE_CHANNEL_DOWN, KeyEvent.KEYCODE_PAGE_DOWN -> { moveRow(8, fresh); true }
                    KeyEvent.KEYCODE_DPAD_LEFT -> { repeat(if (held) 3 else 1) { moveTime(false) }; true }
                    KeyEvent.KEYCODE_DPAD_RIGHT -> { repeat(if (held) 3 else 1) { moveTime(true) }; true }
                    KeyEvent.KEYCODE_GUIDE -> { onClose(); true }
                    else -> false
                }
            },
    ) {
        Column(Modifier.fillMaxSize().padding(start = GuideLayout.previewX, top = GuideLayout.previewY, end = 48.dp, bottom = 16.dp)) {
            Row(Modifier.height(GuideLayout.previewH)) {
                Box(Modifier.size(GuideLayout.previewW, GuideLayout.previewH).border(1.dp, Tuner.Row), contentAlignment = Alignment.Center) {
                    if (current == null) Text("Nothing playing", color = Tuner.Muted, fontSize = 16.sp)
                }
                Spacer(Modifier.width(32.dp))
                GridDetails(vm, index, fch, fc?.programme, playingId, canRecord, nowS, picked, Modifier.weight(1f).fillMaxHeight())
            }
            Spacer(Modifier.height(12.dp))
            TimeHeader(list, winStart, nowS)
            Spacer(Modifier.height(4.dp))
            Box(Modifier.weight(1f)) {
                LazyColumn(state = state, userScrollEnabled = false, verticalArrangement = Arrangement.spacedBy(3.dp)) {
                    itemsIndexed(channels, key = { _, ch -> ch.id }) { i, ch ->
                        @Suppress("UNUSED_EXPRESSION") version
                        GridRow(
                            vm, ch, cells(ch, winStart, winEnd), winStart, nowS,
                            focusedStart = if (i == row) fc?.start else null,
                            playing = ch.id == playingId,
                            ticked = picked?.contains(ch.id),
                        )
                    }
                }
                // Now: a gold line down the grid.
                if (nowS in winStart until winEnd) {
                    val x = GridLayout.channelW + GridLayout.timeW * ((nowS - winStart).toFloat() / GridLayout.WINDOW_S)
                    Box(Modifier.offset(x = x).width(2.dp).fillMaxHeight().background(Tuner.Head.copy(alpha = 0.55f)))
                }
            }
        }
        // The groups drawer, from the left.
        AnimatedVisibility(
            visible = drawer,
            enter = slideInHorizontally { -it },
            exit = slideOutHorizontally { -it },
        ) {
            Column(
                Modifier.fillMaxHeight().width(440.dp).background(Tuner.PanelSolid)
                    .border(1.dp, Tuner.Row).padding(start = 24.dp, top = 28.dp, end = 16.dp, bottom = 16.dp),
            ) {
                PanelHeading("Groups", "OK to open · Back twice to exit")
                GroupList(vm, index, list?.key, rowHeight = 46) { chosenKey = it; drawer = false }
            }
        }
    }
}

@Composable
private fun TimeHeader(list: ChannelList?, winStart: Long, nowS: Long) {
    Row(Modifier.fillMaxWidth().height(26.dp), verticalAlignment = Alignment.CenterVertically) {
        val day = SimpleDateFormat("EEE d MMM", Locale.getDefault()).format(Date(winStart * 1000))
        val today = SimpleDateFormat("EEE d MMM", Locale.getDefault()).format(Date(nowS * 1000))
        Text(
            (if (day == today) "Today" else day) + (list?.let { " · ${it.title}" } ?: ""),
            color = Tuner.Head, fontSize = 13.sp, fontWeight = FontWeight.Bold, maxLines = 1, overflow = TextOverflow.Ellipsis,
            modifier = Modifier.width(GridLayout.channelW).padding(end = 8.dp),
        )
        Box(Modifier.width(GridLayout.timeW).fillMaxHeight().clipToBounds()) {
            for (k in 0 until (GridLayout.WINDOW_S / GridLayout.STEP_S).toInt()) {
                val t = winStart + k * GridLayout.STEP_S
                Text(clock(t), color = Tuner.Muted, fontSize = 12.sp,
                    modifier = Modifier.offset(x = GridLayout.timeW * (k * GridLayout.STEP_S.toFloat() / GridLayout.WINDOW_S)).padding(start = 4.dp))
            }
        }
    }
}

@Composable
private fun GridRow(
    vm: AppViewModel,
    ch: Channel,
    cells: List<Cell>,
    winStart: Long,
    nowS: Long,
    focusedStart: Long?,
    playing: Boolean,
    /** Several channels being picked: is this one ticked (null: not picking). */
    ticked: Boolean? = null,
) {
    val winEnd = winStart + GridLayout.WINDOW_S
    val reminders by vm.reminders.collectAsStateWithLifecycle()
    val recordings by vm.recordings.collectAsStateWithLifecycle()
    val reminded = remember(reminders) { reminders.map { it.channelId to it.start }.toSet() }
    Row(Modifier.fillMaxWidth().height(GridLayout.rowH)) {
        Row(
            Modifier.width(GridLayout.channelW).fillMaxHeight().padding(end = 6.dp)
                .background(if (focusedStart != null) Tuner.Row else Tuner.PanelSolid, RoundedCornerShape(6.dp))
                .padding(horizontal = 8.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            if (ticked != null) {
                Tick(ticked, size = 16, color = Tuner.Text)
                Spacer(Modifier.width(6.dp))
            }
            Box(Modifier.size(38.dp, 24.dp), contentAlignment = Alignment.Center) {
                if (ch.logo.isNotBlank()) AsyncImage(model = ch.logo, imageLoader = vm.imageLoader, contentDescription = null, modifier = Modifier.fillMaxSize())
            }
            Spacer(Modifier.width(8.dp))
            Column {
                Text(ch.name + if (playing) "  ▶" else "", color = Tuner.Text, fontSize = 12.sp, fontWeight = FontWeight.SemiBold,
                    maxLines = 2, overflow = TextOverflow.Ellipsis, lineHeight = 14.sp)
            }
        }
        Box(Modifier.width(GridLayout.timeW).fillMaxHeight().clipToBounds()) {
            for (c in cells) {
                val from = maxOf(c.start, winStart)
                val to = minOf(c.stop, winEnd)
                if (to <= from) continue
                val x: Dp = GridLayout.timeW * ((from - winStart).toFloat() / GridLayout.WINDOW_S)
                val w: Dp = GridLayout.timeW * ((to - from).toFloat() / GridLayout.WINDOW_S)
                val isFocused = focusedStart != null && c.start == focusedStart
                val p = c.programme
                val past = p != null && p.stop <= nowS
                val on = p != null && p.isOn(nowS)
                val bg = when {
                    isFocused -> Tuner.Gold
                    on -> Tuner.Row
                    past -> Tuner.PanelSolid
                    else -> Tuner.Row.copy(alpha = 0.6f)
                }
                val fg = when {
                    isFocused -> Tuner.Navy
                    past -> Tuner.Muted.copy(alpha = 0.7f)
                    else -> Tuner.Text
                }
                Box(
                    Modifier.offset(x = x).width((w - 3.dp).coerceAtLeast(2.dp)).fillMaxHeight()
                        .background(bg, RoundedCornerShape(6.dp))
                        .then(if (past && !isFocused) Modifier.border(1.dp, Tuner.Row, RoundedCornerShape(6.dp)) else Modifier)
                        .padding(horizontal = 8.dp),
                    contentAlignment = Alignment.CenterStart,
                ) {
                    Column {
                        val rec = p?.let { recordings?.of(ch.id, it) ?: if (on) recordings?.now(ch.id, nowS) else null }
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            if (rec != null) {
                                RecordDot(if (isFocused) Tuner.Navy else Tuner.LiveBar, 8)
                                Spacer(Modifier.width(5.dp))
                            }
                            Text(
                                (if (c.start < winStart) "‹ " else "") + (if (p != null && p.start > nowS && reminded.contains(ch.id to p.start)) "🔔 " else "") + (p?.title ?: if (ch.epgId.isBlank()) "No guide for this channel" else "No information"),
                                color = fg, fontSize = 12.sp, lineHeight = 14.sp, fontWeight = if (isFocused) FontWeight.Bold else FontWeight.Normal,
                                maxLines = 1, overflow = TextOverflow.Ellipsis,
                            )
                        }
                        if (p != null && w > 120.dp) {
                            Text(
                                (if (past && ch.catchupDays > 0) "⟲ " else "") + clock(p.start),
                                color = fg.copy(alpha = 0.75f), fontSize = 10.sp, lineHeight = 12.sp, maxLines = 1,
                            )
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun GridDetails(vm: AppViewModel, index: LineupIndex, ch: Channel?, p: Programme?, playingId: Int?, canRecord: Boolean, nowS: Long, picked: Set<Int>?, modifier: Modifier) {
    Column(modifier) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(if (picked != null) "${picked.size} picked" else "TV Guide",
                color = Tuner.Head, fontSize = 20.sp, fontWeight = FontWeight.Bold, maxLines = 1, modifier = Modifier.weight(1f))
            Text(if (picked != null) "Hold OK to add" else if (canRecord) "Hold OK: record, lists" else "Hold OK: lists",
                color = Tuner.Muted, fontSize = 13.sp, maxLines = 1, modifier = Modifier.padding(end = 14.dp))
            Text(clock(nowS), color = Tuner.Text, fontSize = 20.sp, maxLines = 1, softWrap = false)
        }
        Spacer(Modifier.height(8.dp))
        if (ch == null) return@Column
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            OneLine(ch.name, scroll = true, color = Tuner.Muted, fontSize = 15.sp, modifier = Modifier.weight(1f, fill = false))
            Text(index.providerName(ch), color = Tuner.Muted, fontSize = 13.sp)
            if (ch.id == playingId) Badge("▶ Playing")
        }
        Spacer(Modifier.height(8.dp))
        if (p == null) {
            Text(if (ch.epgId.isBlank()) "No guide for this channel" else "No programme information", color = Tuner.Muted, fontSize = 18.sp)
            return@Column
        }
        OneLine(p.title, scroll = true, color = Tuner.Text, fontSize = 22.sp, fontWeight = FontWeight.SemiBold)
        if (p.detail.isNotBlank()) OneLine(p.detail, scroll = true, color = Tuner.Text, fontSize = 15.sp)
        Spacer(Modifier.height(4.dp))
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            val day = SimpleDateFormat("EEE", Locale.getDefault()).format(Date(p.start * 1000))
            val today = SimpleDateFormat("EEE", Locale.getDefault()).format(Date(nowS * 1000))
            Text((if (day != today) "$day " else "") + timeRange(p), color = Tuner.Muted, fontSize = 14.sp)
            when {
                p.isOn(nowS) -> ProgressBar(p.progress(nowS), Modifier.width(140.dp))
                p.stop <= nowS && ch.catchupDays > 0 -> Badge("⟲ Catch-up")
                p.start > nowS -> Text("in ${formatIn(p.start - nowS)}", color = Tuner.Muted, fontSize = 14.sp)
            }
        }
        if (p.start > nowS) {
            val reminders by vm.reminders.collectAsStateWithLifecycle()
            val set = reminders.any { it.channelId == ch.id && it.start == p.start }
            val recordings by vm.recordings.collectAsStateWithLifecycle()
            val booked = canRecord && recordings?.of(ch.id, p) != null
            Text(
                when {
                    booked && set -> "● Will be recorded · 🔔 Reminder set"
                    booked -> "● Will be recorded · OK to change"
                    set && canRecord -> "🔔 Reminder set · OK to change"
                    set -> "🔔 Reminder set · OK cancels it"
                    canRecord -> "OK: record it, or remind me"
                    else -> "OK: remind me when it starts"
                },
                color = Tuner.Head, fontSize = 14.sp, maxLines = 1, modifier = Modifier.padding(top = 2.dp),
            )
        }
        if (p.description.isNotBlank()) {
            Spacer(Modifier.height(6.dp))
            Text(p.description, color = Tuner.Muted, fontSize = 14.sp, maxLines = 3, overflow = TextOverflow.Ellipsis)
        }
    }
}

private fun formatIn(s: Long): String {
    val m = s / 60
    return if (m < 60) "$m min" else "${m / 60} h ${"%02d".format(m % 60)} min"
}
