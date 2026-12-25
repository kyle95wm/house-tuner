package io.github.kyle95wm.housetuner.ui

import kotlinx.coroutines.launch
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.LocalContentColor
import androidx.tv.material3.Surface
import androidx.tv.material3.Text
import kotlinx.coroutines.delay
import io.github.kyle95wm.housetuner.data.Channel
import io.github.kyle95wm.housetuner.data.FavGroup
import io.github.kyle95wm.housetuner.data.LineupIndex

/** A small square button for row actions (↑ ↓ ✎ ✕). */
@Composable
private fun IconButton(text: String, onClick: () -> Unit, danger: Boolean = false) {
    Surface(
        onClick = onClick,
        modifier = Modifier.height(44.dp).width(if (text.length > 2) 110.dp else 48.dp),
        shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(8.dp)),
        colors = ClickableSurfaceDefaults.colors(
            containerColor = Tuner.Row,
            contentColor = if (danger) Tuner.Error else Tuner.Text,
            focusedContainerColor = if (danger) Tuner.Error else Tuner.Gold,
            focusedContentColor = if (danger) Tuner.OnError else Tuner.Navy,
        ),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1.05f),
    ) {
        Row(Modifier.fillMaxSize(), horizontalArrangement = Arrangement.Center, verticalAlignment = Alignment.CenterVertically) {
            Text(text, fontSize = 16.sp, fontWeight = FontWeight.Bold)
        }
    }
}

/**
 * Every favourite group, shared by the whole house. Per row: open (edit its channels),
 * move up/down within its provider, rename, delete (press twice to confirm).
 */
@Composable
fun ManageGroupsOverlay(
    index: LineupIndex,
    onOpen: (FavGroup) -> Unit,
    onMove: (FavGroup, Int) -> Unit,
    onRename: (FavGroup) -> Unit,
    onDelete: (FavGroup) -> Unit,
    onClose: () -> Unit,
) {
    BackHandler(onBack = onClose)
    var confirmDelete by remember { mutableStateOf<Int?>(null) }
    val first = remember { FocusRequester() }
    LaunchedEffect(Unit) { delay(40); runCatching { first.requestFocus() } }
    val done = remember { FocusRequester() }
    val state = rememberLazyListState()
    val scope = rememberCoroutineScope()
    // Up from the first row goes round to the button, and Down from there to the first row.
    fun toBottom() { runCatching { done.requestFocus() } }
    fun toTop() { scope.launch { state.scrollToItem(0); delay(40); runCatching { first.requestFocus() } } }
    val groups = index.lineup.favourites

    SidePanel(820) {
        Column(Modifier.fillMaxSize().padding(start = 40.dp, top = 28.dp, end = 24.dp, bottom = 20.dp)) {
            Text("Manage favourite groups", color = Tuner.Head, fontSize = 22.sp, fontWeight = FontWeight.Bold)
            Text(
                "Changes show on every TV that uses these favourites. To add a group, hold OK on a channel's ★ star.",
                color = Tuner.Muted, fontSize = 14.sp, modifier = Modifier.padding(top = 4.dp, bottom = 14.dp),
            )
            LazyColumn(state = state, verticalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.weight(1f, fill = false)) {
                items(groups, key = { it.id }) { g ->
                    val siblings = groups.filter { it.builtin == null && it.sourceId == g.sourceId }
                    val pos = siblings.indexOfFirst { it.id == g.id }
                    Row(modifier = if (g == groups.first()) Modifier.wrapUp(::toBottom) else Modifier, verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        ListRow(
                            onClick = { onOpen(g) },
                            height = 44,
                            modifier = Modifier.weight(1f).then(if (g == groups.first()) Modifier.focusRequester(first) else Modifier),
                        ) {
                            Text(g.label, fontSize = 17.sp, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                            Text("${g.channelIds.size}", fontSize = 14.sp, color = inRow(Tuner.Muted))
                        }
                        if (g.builtin == null) {
                            if (pos > 0) IconButton("↑", { onMove(g, -1) }) else Spacer(Modifier.width(48.dp))
                            if (pos < siblings.size - 1) IconButton("↓", { onMove(g, 1) }) else Spacer(Modifier.width(48.dp))
                            IconButton("✎", { onRename(g) })
                            if (confirmDelete == g.id) {
                                IconButton("Delete?", { confirmDelete = null; onDelete(g) }, danger = true)
                            } else {
                                IconButton("✕", { confirmDelete = g.id }, danger = true)
                            }
                        } else {
                            // The household Favourites list can't be moved, renamed or deleted.
                            Spacer(Modifier.width(48.dp * 3 + 18.dp + 48.dp))
                        }
                    }
                }
            }
            Spacer(Modifier.height(14.dp))
            Row(Modifier.fillMaxWidth()) { TunerButton("Done", onClose, Modifier.focusRequester(done).wrapDown(::toTop)) }
        }
    }
}

/** The channels of one favourite group: reorder or remove. */
@Composable
fun GroupChannelsOverlay(
    index: LineupIndex,
    groupId: Int,
    onMove: (FavGroup, Channel, Int) -> Unit,
    onRemove: (FavGroup, Channel) -> Unit,
    onClose: () -> Unit,
) {
    BackHandler(onBack = onClose)
    val group = index.lineup.favourites.firstOrNull { it.id == groupId }
    val channels = group?.channelIds.orEmpty().mapNotNull { index.channelsById[it] }
    val providers = remember(index, groupId) { index.providerLabels(group) }
    val first = remember { FocusRequester() }
    LaunchedEffect(Unit) { delay(40); runCatching { first.requestFocus() } }
    val done = remember { FocusRequester() }
    val state = rememberLazyListState()
    val scope = rememberCoroutineScope()
    // Up from the first row goes round to the button, and Down from there to the first row.
    fun toBottom() { runCatching { done.requestFocus() } }
    fun toTop() { scope.launch { state.scrollToItem(0); delay(40); runCatching { first.requestFocus() } } }

    SidePanel(820) {
        Column(Modifier.fillMaxSize().padding(start = 40.dp, top = 28.dp, end = 24.dp, bottom = 20.dp)) {
            Text(group?.label ?: "Group", color = Tuner.Head, fontSize = 22.sp, fontWeight = FontWeight.Bold)
            Text(
                "Reorder or remove channels. To add one, hold OK on it in the channel list (◀) or the TV guide.",
                color = Tuner.Muted, fontSize = 14.sp, modifier = Modifier.padding(top = 4.dp, bottom = 14.dp),
            )
            if (group == null || channels.isEmpty()) {
                Text("No channels in this group yet.", color = Tuner.Text, fontSize = 17.sp, modifier = Modifier.padding(bottom = 14.dp))
                TunerButton("Back", onClose, Modifier.focusRequester(first))
                return@Column
            }
            LazyColumn(state = state, verticalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.weight(1f, fill = false)) {
                items(channels, key = { it.id }) { ch ->
                    val i = channels.indexOf(ch)
                    Row(modifier = if (i == 0) Modifier.wrapUp(::toBottom) else Modifier, verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        ListRow(
                            onClick = {},
                            height = 44,
                            modifier = Modifier.weight(1f).then(if (i == 0) Modifier.focusRequester(first) else Modifier),
                        ) {
                            Text(ch.name, fontSize = 17.sp, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                            providers[ch.id]?.let {
                                Text(it, fontSize = 13.sp, maxLines = 1, modifier = Modifier.padding(start = 12.dp),
                                    color = if (LocalContentColor.current == Tuner.Navy) Tuner.Navy else Tuner.Muted)
                            }
                        }
                        if (i > 0) IconButton("↑", { onMove(group, ch, -1) }) else Spacer(Modifier.width(48.dp))
                        if (i < channels.size - 1) IconButton("↓", { onMove(group, ch, 1) }) else Spacer(Modifier.width(48.dp))
                        IconButton("✕", { onRemove(group, ch) }, danger = true)
                    }
                }
            }
            Spacer(Modifier.height(14.dp))
            TunerButton("Back", onClose, Modifier.focusRequester(done).wrapDown(::toTop))
        }
    }
}
