package io.github.kyle95wm.housetuner.ui

import android.os.SystemClock
import android.view.KeyEvent
import androidx.activity.compose.BackHandler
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
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.tv.material3.LocalContentColor
import androidx.tv.material3.Text
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import io.github.kyle95wm.housetuner.data.Recording
import io.github.kyle95wm.housetuner.data.Recordings
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** 4:38 or 1:04:38. */
internal fun mmss(ms: Long): String {
    val s = ms / 1000
    return if (s >= 3600) "%d:%02d:%02d".format(s / 3600, s / 60 % 60, s % 60) else "%d:%02d".format(s / 60, s % 60)
}

/** "Today 8:00 PM", "Yesterday 8:00 PM" or "Sun 28 Dec 8:00 PM". */
internal fun dayAndTime(s: Long): String {
    val key = SimpleDateFormat("yyyyDDD", Locale.US)
    val now = System.currentTimeMillis()
    val day = when (key.format(Date(s * 1000))) {
        key.format(Date(now)) -> "Today"
        key.format(Date(now + 86_400_000)) -> "Tomorrow"
        key.format(Date(now - 86_400_000)) -> "Yesterday"
        else -> SimpleDateFormat("EEE d MMM", Locale.getDefault()).format(Date(s * 1000))
    }
    return "$day ${clock(s)}"
}

/** "45 s", "2 min" or "1 h 05 min". */
private fun howLong(s: Long): String = when {
    s < 60 -> "$s s"
    s < 3600 -> "${s / 60} min"
    else -> "${s / 3600} h ${"%02d".format(s / 60 % 60)} min"
}

private fun howBig(bytes: Long): String =
    if (bytes < 1_000_000_000) "${bytes / 1_000_000} MB" else "%.1f GB".format(bytes / 1e9)

/** "2 min missing at 8:41 PM, 45 s at 8:52 PM", or null when it's all there. */
private fun missingText(r: Recording): String? {
    val parts = r.missing.filter { it.size == 2 }
    if (parts.isEmpty()) return null
    val shown = parts.take(4).mapIndexed { i, (a, b) -> "${howLong(b - a)}${if (i == 0) " missing" else ""} at ${clock(a)}" }
    return shown.joinToString(", ") + if (parts.size > 4) " and ${parts.size - 4} more" else ""
}

/** A question with its answers, over whatever is open. */
@Composable
fun AskDialog(ask: Ask, onAnswer: (Ask.Option) -> Unit, onDismiss: () -> Unit) {
    BackHandler(onBack = onDismiss)
    val first = remember { FocusRequester() }
    LaunchedEffect(ask) { delay(40); runCatching { first.requestFocus() } }
    Dialog {
        Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(ask.title, color = Tuner.Head, fontSize = 24.sp, fontWeight = FontWeight.Bold, maxLines = 2, overflow = TextOverflow.Ellipsis)
            ask.text?.let { Text(it, color = Tuner.Text, fontSize = 17.sp, maxLines = 6, overflow = TextOverflow.Ellipsis) }
            ask.times?.let { t ->
                Spacer(Modifier.height(2.dp))
                t.before?.let { TimeRow("Starts", it, "early", t::moveBefore) }
                TimeRow("Ends", t.after, "late", t::moveAfter)
            }
            Spacer(Modifier.height(2.dp))
            ask.options.forEachIndexed { i, o ->
                TunerButton(o.label, { onAnswer(o) }, if (i == 0) Modifier.focusRequester(first) else Modifier)
            }
        }
    }
}

/** "Starts ◀ 2 minutes early ▶": Left and Right change it. */
@Composable
private fun TimeRow(what: String, minutes: Int, word: String, onMove: (Int) -> Unit) {
    val amount = when {
        minutes == 0 -> "on time"
        minutes < 60 -> "$minutes minutes $word"
        minutes == 60 -> "1 hour $word"
        minutes % 60 == 0 -> "${minutes / 60} hours $word"
        else -> "${minutes / 60} h ${minutes % 60} min $word"
    }
    TunerButton("$what   ◀  $amount  ▶", { onMove(1) }, Modifier.onPreviewKeyEvent { ev ->
        val by = when (ev.nativeKeyEvent.keyCode) {
            KeyEvent.KEYCODE_DPAD_LEFT -> -1
            KeyEvent.KEYCODE_DPAD_RIGHT -> 1
            else -> return@onPreviewKeyEvent false
        }
        if (ev.nativeKeyEvent.action == KeyEvent.ACTION_DOWN) onMove(by)
        true
    })
}

private enum class RecTab(val title: String, val empty: String) {
    All("All", "Nothing recorded yet. In the guide, press OK on a programme that's coming up. While you watch, press OK and choose the red Record button."),
    Done("Recorded", "Nothing recorded yet."),
    Now("Recording now", "Nothing is recording at the moment. While you watch, press OK and choose the red Record button."),
    Next("Coming up", "Nothing is booked. In the guide, press OK on a programme that's coming up."),
}

private class Part(/** Null: the tab's name says it. */ val heading: String?, val items: List<Recording>)

private fun Recordings.of(tab: RecTab): List<Part> = when (tab) {
    RecTab.All -> listOf(Part("Recording now", recording), Part("Coming up", scheduled), Part("Recorded", done), Part("Didn't record", failed))
    RecTab.Done -> listOf(Part(null, done), Part("Didn't record", failed))
    RecTab.Now -> listOf(Part(null, recording))
    RecTab.Next -> listOf(Part(null, scheduled))
}.filter { it.items.isNotEmpty() }

/** The number on a tab: what didn't record is listed there, but it isn't a recording. */
private fun Recordings.count(tab: RecTab): Int = when (tab) {
    RecTab.All -> recording.size + scheduled.size + done.size
    RecTab.Done -> done.size
    RecTab.Now -> recording.size
    RecTab.Next -> scheduled.size
}

/**
 * What the server has recorded, is recording and will record: all of it, then a tab each. Left
 * and Right move between them. OK asks what to do with one;
 * the highlighted one's details are on the right.
 */
@Composable
fun RecordingsOverlay(vm: AppViewModel, onClose: () -> Unit, /** A question is open over this. */ covered: Boolean) {
    BackHandler(onBack = onClose)
    val data by vm.recordings.collectAsStateWithLifecycle()
    var tried by remember { mutableStateOf(false) }
    LaunchedEffect(Unit) { while (true) { vm.loadRecordings(); tried = true; delay(5_000) } }

    // Back from watching one, it opens where it was: on the same tab and recording.
    var tab by remember { mutableStateOf(RecTab.entries[vm.recordingsTab]) }
    var focusedId by remember { mutableStateOf(vm.lastRecording) }
    var focusedAt by remember { mutableIntStateOf(0) }

    val parts = remember(data, tab) { data?.of(tab).orEmpty() }
    val items = parts.flatMap { it.items }
    val ids = items.map { it.id }
    // Row numbers in the list, headings included.
    val rowOf = remember(parts) {
        buildMap { var n = 0; for (p in parts) { if (p.heading != null) n++; for (r in p.items) put(r.id, n++) } }
    }
    var targetId by remember { mutableStateOf<Int?>(null) }
    val target = remember { FocusRequester() }
    val nothing = remember { FocusRequester() }
    val state = rememberLazyListState()
    val scope = rememberCoroutineScope()
    suspend fun goTo(id: Int) {
        targetId = id
        val row = rowOf[id] ?: return
        if (state.layoutInfo.visibleItemsInfo.none { it.index == row }) state.scrollToItem((row - 1).coerceAtLeast(0))
        delay(40)
        runCatching { target.requestFocus() }
    }
    // On opening, on another tab, after a question, and when the highlighted one goes: the
    // highlight stays, or lands on the one now in its place.
    LaunchedEffect(tab, ids, covered) {
        if (covered) return@LaunchedEffect
        if (ids.isEmpty()) { delay(40); runCatching { nothing.requestFocus() } }
        else goTo(focusedId?.takeIf { it in ids } ?: ids[focusedAt.coerceIn(0, ids.size - 1)])
    }
    fun move(by: Int) {
        val next = RecTab.entries.getOrNull(tab.ordinal + by) ?: return
        focusedId = null
        focusedAt = 0
        tab = next
        vm.recordingsTab = next.ordinal
    }

    SidePanel(1120) {
        Column(
            Modifier.fillMaxSize().padding(start = 40.dp, top = 24.dp, end = 40.dp, bottom = 16.dp).onPreviewKeyEvent { ev ->
                when {
                    newPress(ev, KeyEvent.KEYCODE_DPAD_LEFT) -> { move(-1); true }
                    newPress(ev, KeyEvent.KEYCODE_DPAD_RIGHT) -> { move(1); true }
                    // Held, or let go: not for moving the highlight off the list.
                    ev.nativeKeyEvent.keyCode == KeyEvent.KEYCODE_DPAD_LEFT || ev.nativeKeyEvent.keyCode == KeyEvent.KEYCODE_DPAD_RIGHT -> true
                    ids.size < 2 -> false
                    focusedId == ids.last() && newPress(ev, KeyEvent.KEYCODE_DPAD_DOWN) -> { scope.launch { goTo(ids.first()) }; true }
                    focusedId == ids.first() && newPress(ev, KeyEvent.KEYCODE_DPAD_UP) -> { scope.launch { goTo(ids.last()) }; true }
                    else -> false
                }
            },
        ) {
            PanelHeading("Recordings", "◀ ▶ change tab" + if (items.isEmpty()) "" else "   OK: play, stop or delete")
            Row(Modifier.padding(start = 4.dp, bottom = 10.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for (t in RecTab.entries) {
                    val here = t == tab
                    val n = data?.count(t) ?: 0
                    Text(
                        if (n > 0) "${t.title}  $n" else t.title,
                        color = if (here) Tuner.Head else Tuner.Muted, fontSize = 17.sp,
                        fontWeight = if (here) FontWeight.Bold else FontWeight.Normal, maxLines = 1,
                        modifier = Modifier
                            .then(if (here) Modifier.border(2.dp, Tuner.Head, RoundedCornerShape(50)) else Modifier)
                            .padding(horizontal = 14.dp, vertical = 5.dp),
                    )
                }
            }
            if (items.isEmpty()) {
                Text(
                    when {
                        data != null -> tab.empty
                        tried -> "Couldn't load the recordings. Trying again…"
                        else -> "Loading…"
                    },
                    color = Tuner.Muted, fontSize = 18.sp, modifier = Modifier.focusRequester(nothing).focusable().padding(14.dp),
                )
            } else Row(Modifier.fillMaxSize()) {
                LazyColumn(state = state, verticalArrangement = Arrangement.spacedBy(4.dp), modifier = Modifier.weight(1f).fillMaxHeight()) {
                    for (p in parts) {
                        if (p.heading != null) item(key = p.heading) {
                            Text(p.heading.uppercase(), color = Tuner.Muted, fontSize = 13.sp, fontWeight = FontWeight.Bold,
                                modifier = Modifier.padding(start = 14.dp, top = 8.dp, bottom = 2.dp))
                        }
                        for (r in p.items) item(key = r.id) {
                            RecordingRow(
                                vm, r, onClick = { vm.askAboutRecording(r) },
                                modifier = (if (r.id == targetId) Modifier.focusRequester(target) else Modifier)
                                    .onFocusChanged { if (it.isFocused) { focusedId = r.id; focusedAt = ids.indexOf(r.id) } },
                            )
                        }
                    }
                }
                Spacer(Modifier.width(24.dp))
                items.firstOrNull { it.id == focusedId }?.let { RecordingDetails(it, Modifier.width(300.dp)) }
            }
        }
    }
}

@Composable
private fun RecordingRow(vm: AppViewModel, r: Recording, onClick: () -> Unit, modifier: Modifier) {
    ListRow(onClick = onClick, modifier = modifier, height = 56) {
        val focused = LocalContentColor.current == Tuner.Navy
        val muted = if (focused) Tuner.Navy else Tuner.Muted
        if (r.state == "recording") {
            RecordDot(if (focused) Tuner.Navy else Tuner.LiveBar, 10)
            Spacer(Modifier.width(10.dp))
        }
        Column(Modifier.weight(1f)) {
            OneLine(r.title, scroll = focused, fontSize = 17.sp, fontWeight = FontWeight.SemiBold)
            Text("${r.channel}  ·  ${dayAndTime(r.programmeStart ?: r.start)}", fontSize = 14.sp, color = muted, maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
        Spacer(Modifier.width(12.dp))
        val at = vm.placeOf(r)
        Column(horizontalAlignment = Alignment.End) {
            Text(
                when (r.state) {
                    "recording" -> "until ${clock(r.end)}"
                    "scheduled" -> howLong((r.programmeStop ?: r.end) - (r.programmeStart ?: r.start))
                    "done" -> howLong(r.seconds)
                    else -> ""
                },
                fontSize = 14.sp, color = muted, maxLines = 1, softWrap = false,
            )
            if (r.state == "done" && at > 0 && r.seconds > 0) {
                Spacer(Modifier.height(4.dp))
                ProgressBar((at / 1000f / r.seconds).coerceIn(0f, 1f), Modifier.width(70.dp), color = if (focused) Tuner.Navy else Tuner.Head)
            }
        }
    }
}

@Composable
internal fun RecordDot(color: Color, size: Int) = Box(Modifier.size(size.dp).background(color, RoundedCornerShape(50)))

@Composable
private fun RecordingDetails(r: Recording, modifier: Modifier) {
    Column(modifier.padding(top = 10.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text(r.title, color = Tuner.Text, fontSize = 21.sp, fontWeight = FontWeight.SemiBold, maxLines = 3, overflow = TextOverflow.Ellipsis)
        if (r.subtitle.isNotBlank()) Text(r.subtitle, color = Tuner.Text, fontSize = 15.sp, maxLines = 2, overflow = TextOverflow.Ellipsis)
        val from = r.programmeStart ?: r.start
        Text("${r.channel}\n${dayAndTime(from)} – ${clock(r.programmeStop ?: r.end)}", color = Tuner.Muted, fontSize = 14.sp)
        if (r.state == "recording" || r.state == "done") Text(
            listOfNotNull(
                howLong(r.seconds) + if (r.state == "recording") " so far" else "",
                howBig(r.size),
            ).joinToString(" · "),
            color = Tuner.Muted, fontSize = 14.sp,
        )
        if (r.problem.isNotBlank()) Text("${r.problem}. Still trying.", color = Tuner.Error, fontSize = 14.sp)
        if (r.lateS >= 60) Text("The first ${howLong(r.lateS)} had gone when it was asked for.", color = Tuner.Muted, fontSize = 14.sp)
        if (r.startToComeS > 0) Text(
            "The first ${howLong(r.startToComeS)} comes from catch-up ${if (r.state == "recording") "once it ends" else "soon"}.",
            color = Tuner.Muted, fontSize = 14.sp,
        )
        missingText(r)?.let { Text(it, color = Tuner.Text, fontSize = 14.sp) }
        if (r.message.isNotBlank()) Text((if (r.cutShort) "Cut short: " else "") + r.message, color = Tuner.Text, fontSize = 14.sp,
            maxLines = 3, overflow = TextOverflow.Ellipsis)
        if (r.state == "scheduled" && r.programmeStart != null) Text("Records ${clock(r.start)} – ${clock(r.end)}", color = Tuner.Muted, fontSize = 14.sp)
        if (r.askedBy.isNotBlank()) Text("Asked for by ${r.askedBy}", color = Tuner.Muted, fontSize = 14.sp)
        if (r.description.isNotBlank()) Text(r.description, color = Tuner.Muted, fontSize = 14.sp, maxLines = 7, overflow = TextOverflow.Ellipsis)
    }
}

/** A recording playing: where in it, and paused or not. A few seconds after a skip, and while paused. */
@Composable
internal fun RecordingBar(vm: AppViewModel, r: Recording, shownAt: Long, modifier: Modifier) {
    var tick by remember { mutableLongStateOf(SystemClock.elapsedRealtime()) }
    LaunchedEffect(Unit) { while (true) { delay(500); tick = SystemClock.elapsedRealtime() } }
    val since = remember(r.id) { SystemClock.elapsedRealtime() }
    val paused = vm.player.paused
    if (!(paused || tick - shownAt < 4_000 || tick - since < 6_000)) return
    val pos = vm.player.positionMs
    val all = vm.player.durationMs
    Column(
        modifier.padding(horizontal = 48.dp, vertical = 28.dp).fillMaxWidth()
            .background(Tuner.Panel, RoundedCornerShape(12.dp)).padding(horizontal = 24.dp, vertical = 14.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Badge(if (vm.player.recordingGrows) "Still recording" else "Recording")
            Spacer(Modifier.width(12.dp))
            OneLine(r.title, scroll = true, color = Tuner.Text, fontSize = 20.sp, fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f))
            Text(if (paused) "❚❚ Paused" else "", color = Tuner.Head, fontSize = 18.sp, fontWeight = FontWeight.Bold)
        }
        Spacer(Modifier.height(10.dp))
        ProgressBar((pos.toFloat() / all.coerceAtLeast(1)).coerceIn(0f, 1f), Modifier.fillMaxWidth())
        Spacer(Modifier.height(6.dp))
        Row {
            Text(if (all > 0) "${mmss(pos)} of ${mmss(all)}" else "", color = Tuner.Muted, fontSize = 14.sp, modifier = Modifier.weight(1f))
            Text("◀ 10 s   OK controls   30 s ▶   Back: recordings", color = Tuner.Muted, fontSize = 14.sp)
        }
    }
}
