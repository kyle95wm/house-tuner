package io.github.kyle95wm.housetuner.ui

import android.view.KeyEvent
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.border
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
import kotlinx.coroutines.launch
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import io.github.kyle95wm.housetuner.data.nowAndNext
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.compose.runtime.snapshotFlow
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.ClipOp
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.clipPath
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.tv.material3.LocalContentColor
import androidx.tv.material3.Text
import coil.compose.AsyncImage
import kotlinx.coroutines.delay
import io.github.kyle95wm.housetuner.data.Channel
import io.github.kyle95wm.housetuner.data.ChannelList
import io.github.kyle95wm.housetuner.data.LineupIndex
import io.github.kyle95wm.housetuner.data.WATCHING_KEY
import java.text.DateFormat
import java.util.Date

/** Where the live preview sits while the guide is open. MainScreen moves the video here. */
object GuideLayout {
    val previewX = 48.dp
    val previewY = 32.dp
    val previewW = 400.dp
    val previewH = 225.dp
}

private fun startKey(index: LineupIndex, current: Channel?, listKey: String?): String? =
    listKey?.takeIf { index.listsByKey.containsKey(it) }
        ?: current?.let { index.defaultListFor(it)?.key }
        ?: index.lists.firstOrNull()?.key

private fun isKey(ev: androidx.compose.ui.input.key.KeyEvent, code: Int) =
    ev.type == KeyEventType.KeyDown && ev.nativeKeyEvent.keyCode == code

// ---- shared lists --------------------------------------------------------------

/**
 * Every group, under "Favourites" and provider headings. Focus starts on [selectedKey].
 * With [leftJumps], Left jumps to the first group of the current section (provider), and
 * from there to the first group of the section above.
 */
/** A row of the list picker: a section heading, a folder, or a list (index in [LineupIndex.lists]). */
private sealed interface PickerRow { val key: String }
private data class HeadingRow(val text: String, val first: Boolean, override val key: String) : PickerRow
private data class FolderRow(val folderId: Int, val title: String, val lists: Int, val open: Boolean, override val key: String) : PickerRow
private data class ListItemRow(val i: Int, val inFolder: Boolean, override val key: String) : PickerRow
private data class FilterRow(val label: String, val spaced: Boolean, override val key: String = "provider-filter") : PickerRow
private data object SportsRow : PickerRow { override val key = "sports" }

@Composable
internal fun GroupList(
    vm: AppViewModel,
    index: LineupIndex,
    selectedKey: String?,
    rowHeight: Int,
    leftJumps: Boolean = false,
    refocus: Int = 0,
    onFocusList: (String) -> Unit = {},
    /** A Sports row at the top, opening the sports hub. */
    onSports: (() -> Unit)? = null,
    onSelect: (String) -> Unit,
) {
    // With more than one provider, a row at the top picks which provider's lists show.
    // It only hides providers' own lists ("All channels" and categories): favourites and
    // custom lists, a provider's included, and "On other TVs" always show.
    val filterId by vm.providerFilter.collectAsStateWithLifecycle()
    val providers = index.lineup.providers
    val only = providers.firstOrNull { it.id == filterId }?.takeIf { providers.size > 1 }
    val lists = remember(index, only) {
        if (only == null) index.lists
        else {
            val keep = setOf("all:${only.id}") + only.categories.map { "cat:${it.id}" }
            index.lists.filter { it.favGroup != null || !(it.key.startsWith("all:") || it.key.startsWith("cat:")) || it.key in keep }
        }
    }
    val state = rememberLazyListState()
    val focus = remember { FocusRequester() }
    val jumpFocus = remember { FocusRequester() }
    // Folders start closed, except the one holding the list in use. (Keyed on the lineup,
    // not the index: "On other TVs" coming and going mustn't close an open folder.)
    var open by remember(index.lineup) {
        mutableStateOf(setOfNotNull(lists.firstOrNull { it.key == selectedKey }?.folder?.id))
    }
    val rows: List<PickerRow> = remember(lists, open) {
        buildList {
            if (onSports != null) add(SportsRow)
            // The provider filter sits just before the first provider's lists.
            val firstProviderList = lists.indexOfFirst { it.favGroup == null && (it.key.startsWith("all:") || it.key.startsWith("cat:")) }
            lists.forEachIndexed { i, l ->
                if (i == firstProviderList && providers.size > 1) add(FilterRow(only?.name ?: "All providers", i > 0))
                if (i == 0 || lists[i - 1].section != l.section) {
                    add(HeadingRow(l.section.uppercase(), i == 0 && onSports == null || i == firstProviderList && providers.size > 1, "section-${l.section}"))
                }
                val f = l.folder
                if (f != null) {
                    if (lists.getOrNull(i - 1)?.folder?.id != f.id) {
                        add(FolderRow(f.id, f.label, lists.count { it.folder?.id == f.id }, f.id in open, "folder-${f.id}"))
                    }
                    if (f.id in open) add(ListItemRow(i, true, l.key))
                } else {
                    add(ListItemRow(i, false, l.key))
                }
            }
        }
    }
    // Where focus starts: the list in use, or the first one shown when that's hidden (another
    // provider's, with the filter on). Without a row to land on, the arrows would do nothing.
    val startAt = rows.firstOrNull { it.key == selectedKey }?.key ?: rows.firstOrNull { it is ListItemRow }?.key
    var focusedKey by remember { mutableStateOf<String?>(null) }
    var jumpKey by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()
    // Left: to the top of this section, or from there to the previous section's top.
    fun sectionStart(r: Int): Int {
        var j = r
        while (j > 0 && rows[j - 1] !is HeadingRow) j--
        return j
    }
    // On open, and again each time [refocus] changes (coming back from the channel column).
    LaunchedEffect(refocus) {
        val at = rows.indexOfFirst { it.key == startAt }.coerceAtLeast(0)
        if (refocus == 0 || state.layoutInfo.visibleItemsInfo.none { it.index == at }) state.scrollToItem(maxOf(0, at - 2))
        delay(40)
        runCatching { focus.requestFocus() }
    }
    LazyColumn(
        state = state,
        verticalArrangement = Arrangement.spacedBy(4.dp),
        modifier = Modifier.fillMaxSize().onPreviewKeyEvent { ev ->
            val focusedRow = rows.indexOfFirst { it.key == focusedKey }
            if (!leftJumps || focusedRow < 0 || !isKey(ev, KeyEvent.KEYCODE_DPAD_LEFT)) return@onPreviewKeyEvent false
            val top = sectionStart(focusedRow)
            val target = if (focusedRow != top) top else if (top > 1) sectionStart(top - 2) else top
            if (target != focusedRow) {
                jumpKey = rows[target].key
                scope.launch {
                    state.scrollToItem(maxOf(0, target - 1)) // its heading too
                    delay(40)
                    runCatching { jumpFocus.requestFocus() }
                }
            }
            true
        },
    ) {
        for (row in rows) {
            item(key = row.key) {
                when (row) {
                    is HeadingRow -> Text(
                        row.text,
                        color = Tuner.Muted,
                        fontSize = 13.sp,
                        fontWeight = FontWeight.Bold,
                        modifier = Modifier.padding(start = 14.dp, top = if (row.first) 0.dp else 12.dp, bottom = 2.dp),
                    )
                    is SportsRow -> ListRow(
                        onClick = { onSports?.invoke() },
                        height = rowHeight,
                        modifier = (if (row.key == jumpKey) Modifier.focusRequester(jumpFocus) else Modifier)
                            .onFocusChanged { if (it.isFocused) focusedKey = row.key },
                    ) {
                        OneLine("Sports: games on now and coming up", scroll = LocalContentColor.current == Tuner.Navy,
                            fontSize = 17.sp, modifier = Modifier.weight(1f))
                    }
                    is FilterRow -> ListRow(
                        // OK steps through the providers.
                        onClick = { vm.nextProviderFilter() },
                        height = rowHeight,
                        modifier = (if (row.spaced) Modifier.padding(top = 12.dp) else Modifier)
                            .then(if (row.key == jumpKey) Modifier.focusRequester(jumpFocus) else Modifier)
                            .onFocusChanged { if (it.isFocused) focusedKey = row.key },
                    ) {
                        Text("Provider", fontSize = 14.sp, color = if (LocalContentColor.current == Tuner.Navy) Tuner.Navy else Tuner.Muted,
                            modifier = Modifier.width(80.dp))
                        OneLine(row.label, scroll = LocalContentColor.current == Tuner.Navy, fontSize = 17.sp, modifier = Modifier.weight(1f))
                    }
                    is FolderRow -> ListRow(
                        // OK opens or closes the folder; the lists in it show indented below.
                        onClick = { open = if (row.open) open - row.folderId else open + row.folderId },
                        height = rowHeight,
                        modifier = (if (row.key == jumpKey) Modifier.focusRequester(jumpFocus) else Modifier)
                            .onFocusChanged { if (it.isFocused) focusedKey = row.key },
                    ) {
                        Text(if (row.open) "▾" else "▸", fontSize = 15.sp, modifier = Modifier.width(22.dp))
                        OneLine(row.title, scroll = LocalContentColor.current == Tuner.Navy, fontSize = 17.sp, modifier = Modifier.weight(1f))
                        Text("${row.lists} lists", fontSize = 14.sp, color = inRow(Tuner.Muted))
                    }
                    is ListItemRow -> {
                        val l = lists[row.i]
                        val selected = l.key == selectedKey || (selectedKey == null && row.i == 0)
                        ListRow(
                            onClick = { onSelect(l.key) },
                            height = rowHeight,
                            highlighted = selected,
                            modifier = (if (row.inFolder) Modifier.padding(start = 22.dp) else Modifier)
                                .then(if (row.key == startAt) Modifier.focusRequester(focus) else Modifier)
                                .then(if (row.key == jumpKey) Modifier.focusRequester(jumpFocus) else Modifier)
                                .onFocusChanged { if (it.isFocused) { focusedKey = row.key; onFocusList(l.key) } },
                        ) {
                            // In a folder, just the group's own name (the folder row says the rest).
                            OneLine(if (row.inFolder) l.favGroup?.name ?: l.title else l.title,
                                scroll = LocalContentColor.current == Tuner.Navy, fontSize = 17.sp, modifier = Modifier.weight(1f))
                            Text("${l.channels.size}", fontSize = 14.sp, color = inRow(Tuner.Muted))
                        }
                    }
                }
            }
        }
    }
}

/** The channels of one group. Focus starts on the playing channel if it's in the group. */
@Composable
private fun ChannelColumn(
    vm: AppViewModel,
    list: ChannelList?,
    current: Channel?,
    favouriteIds: Set<Int>,
    rowHeight: Int,
    onFocus: (Channel) -> Unit,
    onPick: (Channel) -> Unit,
    onLongPress: (Channel) -> Unit,
    onEmpty: () -> Unit,
    showNow: Boolean = true,
    takeFocus: Boolean = true,
    /** "On other TVs": who is on each channel, shown under its name. */
    watchers: Map<Int, String> = emptyMap(),
    /** Favourites from any provider: whose each channel is, shown under its name. */
    providers: Map<Int, String> = emptyMap(),
) {
    val channels = list?.channels.orEmpty()
    val state = rememberLazyListState()
    val focus = remember { FocusRequester() }
    val start = channels.indexOfFirst { it.id == current?.id }.coerceAtLeast(0)
    LaunchedEffect(list?.key) { state.scrollToItem(maxOf(0, start - 2)) }
    LaunchedEffect(list?.key, takeFocus) {
        if (!takeFocus) return@LaunchedEffect
        // Back on the playing channel (or the top) if it's scrolled away.
        if (state.layoutInfo.visibleItemsInfo.none { it.index == start }) state.scrollToItem(maxOf(0, start - 2))
        delay(40)
        runCatching { focus.requestFocus() }
    }
    val hasLogos = channels.any { it.logo.isNotBlank() }
    val nowS = rememberNowS()
    val guide by vm.nowNext.data.collectAsStateWithLifecycle()
    // What's on, for the rows on screen (and a screenful either side).
    LaunchedEffect(list?.key, nowS) {
        snapshotFlow { state.firstVisibleItemIndex to state.layoutInfo.visibleItemsInfo.size }
            .collect { (first, count) ->
                val from = (first - 15).coerceAtLeast(0)
                val to = (first + count + 15).coerceAtMost(channels.size)
                if (from < to) vm.nowNext.want(channels.subList(from, to))
            }
    }
    LazyColumn(state = state, verticalArrangement = Arrangement.spacedBy(4.dp), modifier = Modifier.fillMaxSize()) {
        if (channels.isEmpty()) {
            item {
                ListRow(onClick = onEmpty, height = rowHeight, modifier = Modifier.focusRequester(focus)) {
                    Text(
                        if (list?.favGroup != null) "Empty. Long-press OK on any channel to add it here."
                        else "No channels in this group.",
                        fontSize = 16.sp,
                    )
                }
            }
        }
        itemsIndexed(channels, key = { _, ch -> ch.id }) { i, ch ->
            ListRow(
                onClick = { onPick(ch) },
                onLongClick = { onLongPress(ch) },
                height = rowHeight,
                modifier = (if (i == start) Modifier.focusRequester(focus) else Modifier)
                    .onFocusChanged { if (it.isFocused) onFocus(ch) },
            ) {
                if (hasLogos) {
                    Box(Modifier.size(52.dp, 30.dp), contentAlignment = Alignment.Center) {
                        if (ch.logo.isNotBlank()) {
                            AsyncImage(model = ch.logo, imageLoader = vm.imageLoader, contentDescription = null, modifier = Modifier.fillMaxSize())
                        }
                    }
                    Spacer(Modifier.width(12.dp))
                }
                val who = watchers[ch.id]
                val under = who ?: providers[ch.id]
                if (under == null) {
                    OneLine(ch.name, scroll = LocalContentColor.current == Tuner.Navy, fontSize = 18.sp, modifier = Modifier.weight(1f))
                } else {
                    val focused = LocalContentColor.current == Tuner.Navy
                    Column(Modifier.weight(1f)) {
                        OneLine(ch.name, scroll = focused, fontSize = 17.sp)
                        Text(under, fontSize = 13.sp, color = if (focused) Tuner.Navy else if (who != null) Tuner.Gold else Tuner.Muted, maxLines = 1, overflow = TextOverflow.Ellipsis)
                    }
                }
                if (showNow) {
                    val on = guide[ch.id].nowAndNext(nowS).first
                    Spacer(Modifier.width(12.dp))
                    // Row colours follow focus (dark text on the gold highlight).
                    val focused = LocalContentColor.current == Tuner.Navy
                    Column(Modifier.weight(1.3f)) {
                        OneLine(on?.title ?: "", scroll = focused, fontSize = 15.sp, color = if (focused) Tuner.Navy else Tuner.Muted)
                        if (on != null) ProgressBar(on.progress(nowS), Modifier.fillMaxWidth(0.6f).padding(top = 2.dp), color = if (focused) Tuner.Navy else Tuner.Gold)
                    }
                }
                if (ch.id in favouriteIds) Text("★", fontSize = 16.sp, color = inRow(Tuner.Gold))
                if (ch.id == current?.id) Text("  ▶", fontSize = 14.sp)
            }
        }
    }
}

// ---- drawer (Left) ---------------------------------------------------------------

/**
 * Left: the channels of the current group. Left again: two columns, the groups on the
 * left and, beside them, the channels of the highlighted group, following as you move.
 * Right (or OK) moves into the channels; Left there goes back to the groups. Back closes.
 */
@Composable
fun ChannelDrawer(
    vm: AppViewModel,
    index: LineupIndex,
    current: Channel?,
    listKey: String?,
    onPick: (Channel, String) -> Unit,
    onLongPress: (Channel) -> Unit,
    onSports: () -> Unit,
    onClose: () -> Unit,
) {
    var key by remember { mutableStateOf(startKey(index, current, listKey)) }
    var groups by remember { mutableStateOf(false) }      // the two-column view
    var inChannels by remember { mutableStateOf(false) }  // ... with focus in its channel column
    var focusedGroup by remember { mutableStateOf(key) }
    var refocusGroups by remember { mutableStateOf(0) }
    val list = key?.let { index.listsByKey[it] }
    val favouriteIds = remember(index) { index.lineup.favourites.flatMap { it.channelIds }.toSet() }
    BackHandler { if (groups && inChannels) { inChannels = false; refocusGroups++ } else onClose() }
    // The channel column follows the highlighted group once the highlight settles, so
    // holding Up/Down through the groups doesn't rebuild it at every step.
    LaunchedEffect(focusedGroup) {
        if (groups && !inChannels && focusedGroup != key) { delay(150); key = focusedGroup }
    }
    fun enterChannels() { focusedGroup?.let { key = it }; inChannels = true }

    SidePanel(if (groups) 1120 else 560) {
        Row(
            Modifier.fillMaxSize().padding(start = 36.dp, top = 28.dp, end = 20.dp, bottom = 20.dp)
                .onPreviewKeyEvent { ev ->
                    when {
                        !groups && isKey(ev, KeyEvent.KEYCODE_DPAD_LEFT) -> { groups = true; inChannels = false; focusedGroup = key; true }
                        // Right in the single channel list would leave the drawer: close it instead.
                        !groups && isKey(ev, KeyEvent.KEYCODE_DPAD_RIGHT) -> { onClose(); true }
                        groups && !inChannels && isKey(ev, KeyEvent.KEYCODE_DPAD_RIGHT) -> { enterChannels(); true }
                        groups && inChannels && isKey(ev, KeyEvent.KEYCODE_DPAD_LEFT) -> { inChannels = false; refocusGroups++; true }
                        groups && inChannels && isKey(ev, KeyEvent.KEYCODE_DPAD_RIGHT) -> true
                        else -> false
                    }
                },
        ) {
            if (groups) {
                Column(Modifier.width(400.dp).fillMaxHeight()) {
                    PanelHeading("Groups", if (inChannels) "◀ Groups" else "▶ channels · ◀ top of provider")
                    GroupList(
                        vm, index, key, rowHeight = 50, leftJumps = true, refocus = refocusGroups,
                        onFocusList = { focusedGroup = it }, onSports = onSports,
                    ) { focusedGroup = it; enterChannels() }
                }
                Spacer(Modifier.width(20.dp))
            }
            Column(Modifier.weight(1f).fillMaxHeight()) {
                PanelHeading(
                    list?.let { if (it.section == it.title) it.title else "${it.section} · ${it.title}" } ?: "Channels",
                    when { !groups -> "◀ Groups"; inChannels -> "OK to watch"; else -> "" },
                )
                ChannelColumn(
                    vm, list, current, favouriteIds, rowHeight = 50,
                    onFocus = {},
                    onPick = { ch -> list?.let { onPick(ch, it.key) } },
                    onLongPress = onLongPress,
                    onEmpty = { if (groups) { inChannels = false; refocusGroups++ } else { groups = true; focusedGroup = key } },
                    takeFocus = !groups || inChannels,
                    watchers = if (list?.key == WATCHING_KEY) index.watchersById else emptyMap(),
                    providers = remember(index, list?.key) { index.providerLabels(list?.favGroup) },
                )
            }
        }
    }
}

@Composable
internal fun PanelHeading(title: String, hint: String) {
    Row(Modifier.fillMaxWidth().padding(start = 14.dp, end = 8.dp, bottom = 10.dp), verticalAlignment = Alignment.Bottom) {
        Text(title, color = Tuner.Gold, fontSize = 20.sp, fontWeight = FontWeight.Bold, maxLines = 1,
            overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
        Text(hint, color = Tuner.Muted, fontSize = 13.sp)
    }
}
