package io.github.kyle95wm.housetuner.ui

import android.view.KeyEvent
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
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
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.layout.ContentScale
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.LocalContentColor
import androidx.tv.material3.Surface
import androidx.tv.material3.Text
import coil.compose.AsyncImage
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import io.github.kyle95wm.housetuner.data.Channel
import io.github.kyle95wm.housetuner.data.LineupIndex
import io.github.kyle95wm.housetuner.data.SportsAiring
import io.github.kyle95wm.housetuner.data.SportsGame
import io.github.kyle95wm.housetuner.data.SportsResponse
import io.github.kyle95wm.housetuner.data.SportsScore
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale

/*
 * Sports: games on now and over the next two days, from the server's sports hub
 * (/api/v1/sports). League buttons across the top, then rows: the teams followed, on now,
 * starting soon, later today, tomorrow, later. OK on a game on now plays it on its best
 * channel (a favourite, then one from the household's countries); on one later, sets a
 * reminder. Holding OK opens its details: follow either team, and every channel showing it.
 * Games the server found in its sports calendar show both teams' badges and, if turned on
 * for this TV, the live score (never on a repeat).
 */

private var lastLeague = "" // kept while the app runs

private fun isKey(ev: androidx.compose.ui.input.key.KeyEvent, code: Int) =
    ev.type == KeyEventType.KeyDown && ev.nativeKeyEvent.keyCode == code

/** The airing a card offers: the first on now, else the next to start. */
private fun nextAiring(g: SportsGame, now: Long): SportsAiring? =
    g.airings.firstOrNull { it.isOn(now) } ?: g.airings.firstOrNull { it.start > now }

private fun dayOffset(s: Long): Int {
    val c = Calendar.getInstance()
    val today = c.apply { set(Calendar.HOUR_OF_DAY, 0); set(Calendar.MINUTE, 0); set(Calendar.SECOND, 0); set(Calendar.MILLISECOND, 0) }.timeInMillis
    return Math.floorDiv(s * 1000 - today, 86_400_000L).toInt()
}

private fun whenText(a: SportsAiring, now: Long): String = when {
    a.isOn(now) -> if (a.live) "Live" else "On now"
    dayOffset(a.start) == 0 -> clock(a.start)
    dayOffset(a.start) == 1 -> "Tomorrow ${clock(a.start)}"
    else -> SimpleDateFormat("EEE", Locale.getDefault()).format(Date(a.start * 1000)) + " " + clock(a.start)
}

@Composable
fun SportsOverlay(
    vm: AppViewModel,
    index: LineupIndex,
    onWatch: (SportsGame, Channel) -> Unit,
    onClose: () -> Unit,
) {
    var data by remember { mutableStateOf<SportsResponse?>(null) }
    var failed by remember { mutableStateOf(false) }
    var league by remember { mutableStateOf(lastLeague) }
    var details by remember { mutableStateOf<SportsGame?>(null) }
    var reload by remember { mutableIntStateOf(0) }
    val reminders by vm.reminders.collectAsStateWithLifecycle()
    val nowS = rememberNowS()
    // Where focus goes, when [focusTick] changes: the game whose details were open, else the
    // first game. It moves on first load, on closing the details and when the list reloads.
    var refocusId by remember { mutableStateOf<String?>(null) }
    var focusTick by remember { mutableIntStateOf(0) }

    LaunchedEffect(reload) {
        val got = vm.sports()
        if (got != null) { data = got; focusTick++ } else if (data == null) failed = true
    }
    // Live scores, every minute while they're on here; sooner when the first are on their way.
    var scoresOn by remember { mutableStateOf(vm.scoresOn) }
    var scores by remember { mutableStateOf<Map<String, SportsScore>>(emptyMap()) }
    val canScore = data?.scores == true
    LaunchedEffect(scoresOn, canScore) {
        scores = emptyMap()
        var failures = 0
        while (scoresOn && canScore) {
            val got = vm.sportsScores()
            if (got != null) { scores = got.scores; failures = 0 }
            else if (++failures >= 5) scores = emptyMap() // too old to trust
            delay(if (got?.waiting == true) 6_000 else 60_000)
        }
    }
    BackHandler {
        if (details != null) { refocusId = details?.id; details = null; focusTick++ } else onClose()
    }

    fun channelOf(a: SportsAiring): Channel? = index.channelsById[a.channelId]

    fun pick(g: SportsGame) {
        val a = nextAiring(g, nowS) ?: return
        val ch = channelOf(a)
        when {
            ch == null -> details = g // not in this TV's lineup any more: show the others
            a.isOn(nowS) -> onWatch(g, ch)
            else -> vm.toggleGameReminder(ch, a, g.title)
        }
    }

    val d = data
    Box(
        Modifier.fillMaxSize()
            .background(Brush.horizontalGradient(listOf(Tuner.PanelSolid, Tuner.Panel, Tuner.PanelSolid.copy(alpha = 0.9f)))),
    ) {
        Column(Modifier.fillMaxSize().padding(start = 40.dp, top = 24.dp, end = 24.dp)) {
            Row(verticalAlignment = Alignment.Bottom) {
                Text("Sports", color = Tuner.Head, fontSize = 22.sp, fontWeight = FontWeight.Bold)
                Spacer(Modifier.width(16.dp))
                Text("OK: watch, or remind me  ·  Hold OK: channels and follow a team", color = Tuner.Muted, fontSize = 14.sp)
            }
            Spacer(Modifier.height(12.dp))
            when {
                d == null && failed -> Text("Couldn't load the games. Try again in a moment.", color = Tuner.Muted, fontSize = 18.sp)
                d == null -> Text("Finding games…", color = Tuner.Muted, fontSize = 18.sp)
                else -> SportsBody(
                    vm, d, scores, nowS, league, reminders.map { it.channelId to it.start }.toSet(),
                    focusId = refocusId, focusTick = focusTick, canFocus = details == null,
                    onLeague = { league = it; lastLeague = it },
                    scoresOn = scoresOn.takeIf { canScore },
                    onScores = { scoresOn = !scoresOn; vm.scoresOn = scoresOn },
                    onPick = ::pick,
                    onDetails = { details = it },
                )
            }
        }
        details?.let { g ->
            GameDetails(
                vm, g, d, nowS, ::channelOf,
                onWatch = onWatch,
                onChanged = { reload++ },
                modifier = Modifier.align(Alignment.CenterEnd),
            )
        }
    }
}

private data class Section(val title: String, val games: List<Pair<SportsGame, SportsAiring>>)

@Composable
private fun SportsBody(
    vm: AppViewModel,
    d: SportsResponse,
    scores: Map<String, SportsScore>,
    now: Long,
    league: String,
    reminders: Set<Pair<Int, Long>>,
    focusId: String?,
    focusTick: Int,
    canFocus: Boolean,
    onLeague: (String) -> Unit,
    scoresOn: Boolean?, // null: the server has no scores
    onScores: () -> Unit,
    onPick: (SportsGame) -> Unit,
    onDetails: (SportsGame) -> Unit,
) {
    val leagues = d.leagues
    val chosen = league.takeIf { l -> leagues.any { it.id == l } } ?: ""
    val sections = remember(d, chosen, now / 60) {
        val shown = d.games.filter { chosen.isEmpty() || it.league == chosen }
        val mine = mutableListOf<Pair<SportsGame, SportsAiring>>()
        val rows = List(5) { mutableListOf<Pair<SportsGame, SportsAiring>>() }
        for (g in shown) {
            val a = nextAiring(g, now) ?: continue
            if (g.mine.isNotEmpty()) { mine += g to a; continue }
            val row = when {
                a.isOn(now) -> 0
                a.start - now < 2 * 3600 -> 1
                dayOffset(a.start) == 0 -> 2
                dayOffset(a.start) == 1 -> 3
                else -> 4
            }
            rows[row] += g to a
        }
        // On now: live first, then the most recent start. Coming up: soonest first.
        val order = compareByDescending<Pair<SportsGame, SportsAiring>> { it.second.isOn(now) }
            .thenByDescending { it.second.isOn(now) && it.second.live }
            .thenBy { if (it.second.start <= now) now - it.second.start else it.second.start - now }
            .thenByDescending { it.first.airings.size + it.first.more }
        buildList {
            add(Section("Your teams", mine.sortedWith(order)))
            listOf("On now", "Starting soon", "Later today", "Tomorrow", "Later").forEachIndexed { i, t ->
                if (rows[i].isNotEmpty()) add(Section(t, rows[i].sortedWith(order)))
            }
        }
    }
    val cardFocus = remember { mutableMapOf<String, FocusRequester>() }
    val chipFocus = remember { FocusRequester() }
    val listState = rememberLazyListState()
    val rowStates = remember { mutableMapOf<String, LazyListState>() }
    // Scroll the game into view first: a card off screen isn't there to take focus.
    LaunchedEffect(focusTick) {
        if (!canFocus) return@LaunchedEffect
        delay(60)
        val want = focusId?.takeIf { id -> sections.any { sec -> sec.games.any { it.first.id == id } } }
            ?: sections.firstOrNull { it.games.isNotEmpty() }?.games?.first()?.first?.id
        val si = sections.indexOfFirst { sec -> sec.games.any { it.first.id == want } }
        if (want != null && si >= 0) {
            val gi = sections[si].games.indexOfFirst { it.first.id == want }
            listState.scrollToItem(si)
            delay(30)
            rowStates[sections[si].title]?.scrollToItem(gi)
            delay(30)
            val fr = cardFocus[want]
            if (fr != null && runCatching { fr.requestFocus() }.isSuccess) return@LaunchedEffect
        }
        runCatching { chipFocus.requestFocus() }
    }
    // Down from the last row of games goes round to the leagues at the top, and Up from there back.
    val scope = rememberCoroutineScope()
    val lastWithGames = sections.indexOfLast { it.games.isNotEmpty() }
    fun toTop() { scope.launch { listState.scrollToItem(0); runCatching { chipFocus.requestFocus() } } }
    fun toBottom() {
        val sec = sections.getOrNull(lastWithGames) ?: return
        scope.launch {
            listState.scrollToItem(lastWithGames)
            delay(40)
            val g = sec.games.getOrNull(rowStates[sec.title]?.firstVisibleItemIndex ?: 0) ?: sec.games.first()
            runCatching { cardFocus[g.first.id]?.requestFocus() }
        }
    }
    val chipState = rememberLazyListState()
    val scoresFocus = remember { FocusRequester() }
    Row(Modifier.wrapUp(::toBottom), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
    LazyRow(modifier = Modifier.weight(1f), state = chipState, horizontalArrangement = Arrangement.spacedBy(8.dp), contentPadding = PaddingValues(end = 24.dp)) {
        val all = listOf("" to "All") + leagues.map { it.id to it.name }
        items(all, key = { it.first }) { (id, name) ->
            Chip(name, id == chosen, (if (id == chosen) Modifier.focusRequester(chipFocus) else Modifier).onPreviewKeyEvent { ev ->
                // Left of All is the scores button, at the other end.
                (id.isEmpty() && scoresOn != null && isKey(ev, KeyEvent.KEYCODE_DPAD_LEFT)).also { if (it) runCatching { scoresFocus.requestFocus() } }
            }) { onLeague(id) }
        }
    }
    if (scoresOn != null) Chip("Scores: ${if (scoresOn) "on" else "off"}", scoresOn, Modifier.focusRequester(scoresFocus), onScores)
    }
    Spacer(Modifier.height(10.dp))
    LazyColumn(state = listState, verticalArrangement = Arrangement.spacedBy(6.dp), contentPadding = PaddingValues(bottom = 24.dp)) {
        sections.forEachIndexed { si, sec ->
            item(key = "s:${sec.title}") {
                Column(if (si == lastWithGames) Modifier.wrapDown(::toTop) else Modifier) {
                    Text(sec.title.uppercase(), color = Tuner.Muted, fontSize = 13.sp, fontWeight = FontWeight.Bold,
                        modifier = Modifier.padding(start = 4.dp, top = 6.dp, bottom = 6.dp))
                    if (sec.games.isEmpty()) {
                        Text(
                            if (d.teams.isEmpty()) "Hold OK on a game to follow a team: its games then show here first."
                            else "No games for your teams in the next two days${if (chosen.isNotEmpty()) " in this league" else ""}.",
                            color = Tuner.Muted, fontSize = 15.sp, modifier = Modifier.padding(start = 4.dp, bottom = 4.dp),
                        )
                    } else {
                        val rowState = rowStates.getOrPut(sec.title) { LazyListState() }
                        LazyRow(state = rowState, horizontalArrangement = Arrangement.spacedBy(12.dp), contentPadding = PaddingValues(end = 24.dp)) {
                            items(sec.games, key = { it.first.id }) { (g, a) ->
                                val fr = cardFocus.getOrPut(g.id) { FocusRequester() }
                                GameCard(vm, g, a, a.event?.takeIf { a.isOn(now) }?.let { scores[it] }, now, reminders.contains(a.channelId to a.start), Modifier.focusRequester(fr),
                                    onClick = { onPick(g) }, onLongClick = { onDetails(g) })
                            }
                        }
                    }
                }
            }
        }
        if (sections.all { it.games.isEmpty() }) item {
            Text("No games found in the guide for the next two days.", color = Tuner.Muted, fontSize = 17.sp,
                modifier = Modifier.padding(start = 4.dp, top = 8.dp))
        }
    }
}

@Composable
private fun Chip(text: String, on: Boolean, modifier: Modifier = Modifier, onClick: () -> Unit) {
    Surface(
        onClick = onClick,
        modifier = modifier,
        shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(50)),
        colors = ClickableSurfaceDefaults.colors(
            containerColor = if (on) Tuner.Head.copy(alpha = 0.25f) else Tuner.Row,
            contentColor = if (on) Tuner.Head else Tuner.Text,
            focusedContainerColor = Tuner.Gold, focusedContentColor = Tuner.Navy,
            pressedContainerColor = Tuner.Gold, pressedContentColor = Tuner.Navy,
        ),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1.05f),
    ) {
        Text(text, fontSize = 15.sp, fontWeight = FontWeight.SemiBold, maxLines = 1,
            modifier = Modifier.padding(horizontal = 14.dp, vertical = 6.dp))
    }
}

@Composable
private fun GameCard(
    vm: AppViewModel,
    g: SportsGame,
    a: SportsAiring,
    score: SportsScore?,
    now: Long,
    reminded: Boolean,
    modifier: Modifier,
    onClick: () -> Unit,
    onLongClick: () -> Unit,
) {
    Surface(
        onClick = onClick,
        onLongClick = onLongClick,
        modifier = modifier.width(272.dp).height(112.dp),
        shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(12.dp)),
        colors = ClickableSurfaceDefaults.colors(
            containerColor = Tuner.Row, contentColor = Tuner.Text,
            focusedContainerColor = Tuner.Gold, focusedContentColor = Tuner.Navy,
            pressedContainerColor = Tuner.Gold, pressedContentColor = Tuner.Navy,
        ),
        border = ClickableSurfaceDefaults.border(
            border = if (g.mine.isNotEmpty()) androidx.tv.material3.Border(androidx.compose.foundation.BorderStroke(2.dp, Tuner.Head))
            else androidx.tv.material3.Border.None,
        ),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1.04f),
    ) {
        val focused = LocalContentColor.current == Tuner.Navy
        val muted = if (focused) Tuner.Navy.copy(alpha = 0.75f) else Tuner.Muted
        Column(Modifier.fillMaxSize().padding(horizontal = 12.dp, vertical = 9.dp)) {
            Row {
                Text(g.leagueName, fontSize = 13.sp, color = muted, maxLines = 1, overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f))
                val w = score?.label?.ifEmpty { "Live" } ?: whenText(a, now)
                val live = if (score != null) w != "Final" else w == "Live"
                Text(if (reminded) "⏰ $w" else w, fontSize = 13.sp, fontWeight = FontWeight.Bold, maxLines = 1,
                    color = if (live && !focused) Tuner.Live else if (reminded && !focused) Tuner.Head else muted)
            }
            Spacer(Modifier.height(3.dp))
            if (g.sides.size == 2) Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                val points = score?.let { if (a.awayFirst) listOf(it.away, it.home) else listOf(it.home, it.away) }
                val badges = g.sides.any { it.badge.isNotEmpty() } // with only one, the names still line up
                g.sides.forEachIndexed { i, side ->
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        if (badges) Box(Modifier.size(22.dp)) {
                            if (side.badge.isNotEmpty()) AsyncImage(model = vm.badgeUrl(side.badge), imageLoader = vm.badgeLoader,
                                contentDescription = null, contentScale = ContentScale.Fit, modifier = Modifier.fillMaxSize())
                        }
                        if (badges) Spacer(Modifier.width(8.dp))
                        Text(side.name, fontSize = 16.sp, fontWeight = FontWeight.Bold, maxLines = 1, lineHeight = 22.sp,
                            overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                        if (points != null) Text("${points[i]}", fontSize = 17.sp, fontWeight = FontWeight.Bold, maxLines = 1,
                            lineHeight = 22.sp, modifier = Modifier.padding(start = 8.dp))
                    }
                }
            } else Text(g.title, fontSize = 17.sp, fontWeight = FontWeight.Bold, maxLines = 2, overflow = TextOverflow.Ellipsis,
                lineHeight = 20.sp, modifier = Modifier.weight(1f))
            val n = g.airings.size + g.more
            Row {
                Text((if (a.fav) "★ " else "") + a.name, fontSize = 13.sp, color = muted, maxLines = 1,
                    overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f, fill = false))
                if (n > 1) Text("  +${n - 1}", fontSize = 13.sp, color = muted, maxLines = 1)
            }
        }
    }
}

/** A game's details: follow either team, remind me, and every channel showing it (other
 *  countries' after a row that shows them). One column, so focus can't wander off it. */
@Composable
private fun GameDetails(
    vm: AppViewModel,
    g: SportsGame,
    d: SportsResponse?,
    now: Long,
    channelOf: (SportsAiring) -> Channel?,
    onWatch: (SportsGame, Channel) -> Unit,
    onChanged: () -> Unit,
    modifier: Modifier,
) {
    var full by remember(g.id) { mutableStateOf<SportsGame?>(null) }
    var showOthers by remember(g.id) { mutableStateOf(false) }
    var busy by remember { mutableStateOf(false) }
    val reminders by vm.reminders.collectAsStateWithLifecycle()
    val scope = rememberCoroutineScope()
    val first = remember { FocusRequester() }
    LaunchedEffect(g.id) { full = vm.sportsGame(g.id) }
    LaunchedEffect(g.id) { delay(60); runCatching { first.requestFocus() } }

    val airings = (full ?: g).airings.filter { it.stop > now }
    val ours = airings.filterNot { it.other }
    val others = airings.filter { it.other }
    val hideOthers = others.isNotEmpty() && ours.isNotEmpty() && !showOthers
    val teams = d?.teams.orEmpty()
    fun followed(team: String) = teams.firstOrNull {
        it.name.equals(team, ignoreCase = true) && (it.sport.isEmpty() || g.sport.isEmpty() || it.sport == g.sport)
    }

    Box(
        modifier.fillMaxHeight().width(560.dp).background(Tuner.PanelSolid)
            .onPreviewKeyEvent { ev -> isKey(ev, KeyEvent.KEYCODE_DPAD_LEFT) || isKey(ev, KeyEvent.KEYCODE_DPAD_RIGHT) },
    ) {
        // Round from the last row to the first, and back.
        val state = rememberLazyListState()
        val last = remember { FocusRequester() }
        val top = Modifier.focusRequester(first).wrapUp {
            scope.launch { state.scrollToItem(maxOf(0, state.layoutInfo.totalItemsCount - 1)); delay(40); runCatching { last.requestFocus() } }
        }
        val bottom = Modifier.focusRequester(last).wrapDown {
            scope.launch { state.scrollToItem(0); delay(40); runCatching { first.requestFocus() } }
        }
        LazyColumn(
            state = state,
            verticalArrangement = Arrangement.spacedBy(4.dp),
            contentPadding = PaddingValues(start = 28.dp, end = 24.dp, top = 24.dp, bottom = 24.dp),
        ) {
            item {
                Column(Modifier.padding(start = 6.dp, bottom = 8.dp)) {
                    Text(g.leagueName + if (g.heading.isNotEmpty() && g.heading != g.leagueName) "  ·  ${g.heading}" else "",
                        color = Tuner.Muted, fontSize = 14.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                    Text(g.fullTitle, color = Tuner.Head, fontSize = 22.sp, fontWeight = FontWeight.Bold, maxLines = 2,
                        overflow = TextOverflow.Ellipsis)
                }
            }
            g.teams.forEachIndexed { i, team ->
                item(key = "t:$team") {
                    val t = followed(team)
                    ListRow(
                        onClick = {
                            if (!busy) {
                                busy = true
                                scope.launch {
                                    if (vm.setFollowing(team, g.sport, t, t == null)) onChanged()
                                    else vm.showMessage("Couldn't reach the server. Try again in a moment.")
                                    busy = false
                                }
                            }
                        },
                        height = 48,
                        modifier = if (i == 0) top else Modifier,
                    ) {
                        Text(if (t != null) "★" else "☆", fontSize = 18.sp, color = if (LocalContentColor.current == Tuner.Navy) Tuner.Navy else Tuner.Head,
                            modifier = Modifier.width(30.dp))
                        Text(if (t != null) "Following $team" else "Follow $team", fontSize = 17.sp, maxLines = 1,
                            overflow = TextOverflow.Ellipsis)
                    }
                }
            }
            item {
                Text("CHANNELS", color = Tuner.Muted, fontSize = 13.sp, fontWeight = FontWeight.Bold,
                    modifier = Modifier.padding(start = 6.dp, top = 12.dp, bottom = 4.dp))
            }
            val list = if (hideOthers) ours else ours + others
            list.forEachIndexed { i, a ->
                item(key = "a:${a.channelId}:${a.start}") {
                    val ch = channelOf(a)
                    val on = a.isOn(now)
                    val reminded = reminders.any { it.channelId == a.channelId && it.start == a.start }
                    ListRow(
                        onClick = {
                            when {
                                ch == null -> vm.showMessage("That channel isn't on this TV.")
                                on -> onWatch(full ?: g, ch)
                                else -> vm.toggleGameReminder(ch, a, g.title)
                            }
                        },
                        height = 62,
                        modifier = (if (i == 0 && g.teams.isEmpty()) top else Modifier).then(if (i == list.size - 1 && !hideOthers) bottom else Modifier),
                    ) {
                        val focused = LocalContentColor.current == Tuner.Navy
                        Column(Modifier.weight(1f)) {
                            Text((if (a.fav) "★ " else "") + a.name, fontSize = 17.sp, fontWeight = FontWeight.SemiBold,
                                maxLines = 1, overflow = TextOverflow.Ellipsis)
                            Text(
                                listOfNotNull(
                                    if (on) (if (a.live) "Live" else "On now") else whenText(a, now),
                                    a.provider.takeIf { it.isNotEmpty() },
                                    "time from the channel's name".takeIf { !a.guide },
                                    "not working lately".takeIf { a.down },
                                ).joinToString("  ·  "),
                                fontSize = 13.sp, maxLines = 1, color = if (focused) Tuner.Navy else Tuner.Muted,
                            )
                        }
                        Text(
                            when { on -> "▶ Watch"; reminded -> "⏰ Reminder set"; else -> "Remind me" },
                            fontSize = 14.sp, fontWeight = FontWeight.Bold, color = if (focused) Tuner.Navy else Tuner.Head,
                        )
                    }
                }
            }
            if (hideOthers) item(key = "others") {
                ListRow(onClick = { showOthers = true }, height = 48, modifier = bottom) {
                    Text("Show ${others.size} channel${if (others.size == 1) "" else "s"} from other countries",
                        fontSize = 16.sp, color = if (LocalContentColor.current == Tuner.Navy) Tuner.Navy else Tuner.Muted)
                }
            }
            if (full == null && g.more > 0) item {
                Text("Loading ${g.more} more channels…", color = Tuner.Muted, fontSize = 14.sp, modifier = Modifier.padding(6.dp))
            }
        }
    }
}
