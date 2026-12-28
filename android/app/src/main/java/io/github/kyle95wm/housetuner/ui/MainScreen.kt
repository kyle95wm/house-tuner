package io.github.kyle95wm.housetuner.ui

import io.github.kyle95wm.housetuner.data.LineupIndex
import androidx.compose.ui.focus.focusProperties
import androidx.compose.foundation.focusGroup
import android.app.Activity
import android.os.SystemClock
import android.view.KeyEvent
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.focusable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.FocusDirection
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import io.github.kyle95wm.housetuner.player.NightStatus
import androidx.media3.common.util.UnstableApi
import androidx.media3.ui.AspectRatioFrameLayout
import androidx.media3.ui.PlayerView
import androidx.tv.material3.Text
import coil.compose.AsyncImage
import kotlinx.coroutines.delay
import io.github.kyle95wm.housetuner.data.Channel
import io.github.kyle95wm.housetuner.data.FavGroup
import io.github.kyle95wm.housetuner.data.Programme

/** What is drawn over the video. The video itself never stops for these. */
sealed interface Overlay {
    data object None : Overlay
    data object Drawer : Overlay
    data object Grid : Overlay
    data object Hud : Overlay
    data object Search : Overlay
    data object Sports : Overlay
    data object Recordings : Overlay
    data object Audio : Overlay
    data object CaptionStyle : Overlay
    data object Info : Overlay

    /** The favourites windows. They open over a guide, which stays as it was underneath. */
    sealed interface Window : Overlay
    data class Favourites(val channels: List<Channel>, /** Highlighted in the guide. */ val programme: Programme? = null) : Window
    data class NewGroup(val channels: List<Channel>) : Window
    data class ManageGroups(val from: Favourites) : Window
    data class GroupChannels(val groupId: Int, val from: ManageGroups) : Window
    data class RenameGroup(val group: FavGroup, val from: ManageGroups) : Window
}

@Composable
fun MainScreen(vm: AppViewModel) {
    val index by vm.index.collectAsStateWithLifecycle()
    val current by vm.current.collectAsStateWithLifecycle()
    val listKey by vm.listKey.collectAsStateWithLifecycle()
    val playback by vm.player.state.collectAsStateWithLifecycle()
    val captionsOn by vm.captionsOn.collectAsStateWithLifecycle()
    val tuneError by vm.tuneError.collectAsStateWithLifecycle()
    val serverUnreachable by vm.serverUnreachable.collectAsStateWithLifecycle()
    // The server can't be reached: Right offers the server list (apps that find their own server).
    val canFindServer = serverUnreachable && io.github.kyle95wm.housetuner.data.Servers.findsItsOwn
    val takeover by vm.takeover.collectAsStateWithLifecycle()
    val stopped by vm.stopped.collectAsStateWithLifecycle()
    val idleWarning by vm.idleWarning.collectAsStateWithLifecycle()
    val dueReminder by vm.dueReminder.collectAsStateWithLifecycle()
    val update by vm.update.collectAsStateWithLifecycle()
    val updateDialog by vm.updateDialog.collectAsStateWithLifecycle()
    val recentIds by vm.recent.collectAsStateWithLifecycle()
    val catchup by vm.catchup.collectAsStateWithLifecycle()
    val shifted by vm.shifted.collectAsStateWithLifecycle() // playing the recording of a pause
    val rec by vm.recPlaying.collectAsStateWithLifecycle() // one of the server's recordings
    val ask by vm.ask.collectAsStateWithLifecycle()
    val recordingsOn by vm.recordingsOn.collectAsStateWithLifecycle()
    val playingBack = catchup != null || shifted || rec != null
    val second by vm.second.collectAsStateWithLifecycle() // multi view: the right-hand picture
    val soundRight by vm.soundRight.collectAsStateWithLifecycle()
    val secondOffered by vm.secondOffered.collectAsStateWithLifecycle()
    val secondBig by vm.secondBig.collectAsStateWithLifecycle() // two pictures, large and small
    var okInMulti by remember { mutableStateOf(false) } // OK went down with two pictures up
    val handover by vm.handover.collectAsStateWithLifecycle() // the second picture covers the main one while it starts
    var pickingSecond by remember { mutableStateOf(false) } // the channel list is picking for it
    var seekShownAt by remember { mutableLongStateOf(0L) }

    var overlay by remember { mutableStateOf<Overlay>(Overlay.None) }
    // Under a favourites window: the guide (or OK menu) it was opened from, which Back returns to.
    var under by remember { mutableStateOf<Overlay>(Overlay.None) }
    val shown = if (overlay is Overlay.Window) under else overlay
    var picked by remember { mutableStateOf<Set<Int>?>(null) } // channels being picked in a guide
    val windowFocus = remember { FocusRequester() }
    LaunchedEffect(shown) { if (shown != Overlay.Drawer && shown != Overlay.Grid) picked = null }
    var okOpenedHud by remember { mutableStateOf(false) }
    var okPressedOn by remember { mutableStateOf<Overlay?>(null) } // what was open when OK went down
    var okHoldDone by remember { mutableStateOf(false) } // this OK press was held: went to live
    var backHoldDone by remember { mutableStateOf(false) } // this Back press was held: went full screen
    var backPresses by remember { mutableIntStateOf(0) } // counts Back presses, to time a hold
    var backDown by remember { mutableStateOf(false) }
    var bannerVisible by remember { mutableStateOf(false) }
    var recentOpen by remember { mutableStateOf(false) } // HUD collapsed to recent channels
    var transportOpen by remember { mutableStateOf(false) }
    var searchByVoice by remember { mutableStateOf(false) } // open search listening // HUD showing playback controls (Up)
    // Bumped on every key press: the HUD hides after 8 s without one.
    var keyTick by remember { mutableIntStateOf(0) }
    LaunchedEffect(overlay, keyTick) {
        if (overlay == Overlay.Hud) {
            delay(8_000)
            if (overlay == Overlay.Hud) overlay = Overlay.None
        }
    }
    var message by remember { mutableStateOf<String?>(null) }
    var backPressedAt by remember { mutableLongStateOf(0L) }
    val rootFocus = remember { FocusRequester() }
    var rootSelfFocused by remember { mutableStateOf(false) }
    val focusManager = androidx.compose.ui.platform.LocalFocusManager.current
    val activity = LocalContext.current as? Activity

    LaunchedEffect(Unit) { vm.messages.collect { message = it } }
    LaunchedEffect(Unit) { vm.launch.collect { runCatching { activity?.startActivity(it) } } }
    LaunchedEffect(message) { if (message != null) { delay(3_000); message = null } }
    LaunchedEffect(current?.id, rec?.id) { if (current != null) { bannerVisible = true; delay(4_000); bannerVisible = false } }
    LaunchedEffect(overlay) {
        if (overlay == Overlay.None) runCatching { rootFocus.requestFocus() }
    }

    fun close() { overlay = Overlay.None; recentOpen = false; transportOpen = false; pickingSecond = false }
    fun openLists(channels: List<Channel>, p: Programme? = null) { under = overlay; overlay = Overlay.Favourites(channels, p) }
    LaunchedEffect(Unit) { vm.showVideo.collect { close() } }
    LaunchedEffect(overlay) {
        if (overlay != Overlay.Hud) { recentOpen = false; transportOpen = false }
    }

    // Back twice within 2 seconds leaves the app.
    fun backToExit() {
        val now = SystemClock.elapsedRealtime()
        if (now - backPressedAt < 2_000) activity?.finish()
        else { backPressedAt = now; message = "Press Back again to exit" }
    }

    // Full screen: Back opens the guide (catch-up and the recording of a pause go back to
    // live first); in the guide, Back twice exits.
    BackHandler(enabled = overlay == Overlay.None) {
        when {
            // Two pictures: back to one, the one with the sound.
            second != null -> vm.closeSecond(keepRight = soundRight)
            rec != null -> { vm.backToLive(); overlay = Overlay.Recordings }
            catchup != null || shifted -> vm.backToLive()
            current != null && index != null -> { bannerVisible = false; overlay = Overlay.Grid }
            else -> backToExit()
        }
    }

    // Back held with the guide or anything else open: straight to full screen.
    fun backHeld() {
        if (backHoldDone || overlay == Overlay.None || takeover != null || updateDialog || ask != null) return
        backHoldDone = true
        close()
    }
    // Timed here as well as from the key's repeats: not everything that holds Back sends
    // repeats (scrcpy doesn't), and its release can claim it was never held.
    LaunchedEffect(backPresses) {
        if (backPresses == 0) return@LaunchedEffect
        delay(OK_HOLD_MS)
        if (backDown) backHeld()
    }

    Box(
        Modifier
            .fillMaxSize()
            .background(Color.Black)
            // If focus ever drops out of the app's screens (a focused row disappeared), take
            // it back, so the remote never ends up talking to the system instead. Not while this
            // screen is going away (the server list or the intro replacing it): focus would stay
            // on a node that's gone, and the next key would crash the app.
            .onFocusChanged { rootSelfFocused = it.isFocused; if (!it.hasFocus && vm.screen.value == Screen.Main && IntroState.shown) runCatching { rootFocus.requestFocus() } }
            .focusRequester(rootFocus)
            .focusable()
            .onPreviewKeyEvent { ev ->
                if (ev.type == KeyEventType.KeyDown) keyTick++
                // The OK press that opened the HUD ends here: its key-up (and repeats, if held)
                // would otherwise reach the HUD's first button, Guide, once it has focus.
                if (okOpenedHud && ev.nativeKeyEvent.keyCode in OK_KEYS) {
                    if (ev.type == KeyEventType.KeyUp) { okOpenedHud = false; okHoldDone = false }
                    // Held for a moment: back to live (from a pause, its recording or catch-up).
                    else if (!okHoldDone && ev.nativeKeyEvent.repeatCount > 0 &&
                        ev.nativeKeyEvent.eventTime - ev.nativeKeyEvent.downTime >= OK_HOLD_MS
                    ) {
                        okHoldDone = true
                        close()
                        if (playingBack || vm.livePaused.value) vm.backToLive()
                        else vm.showMessage("You're watching live")
                    }
                    return@onPreviewKeyEvent true
                }
                if (okOpenedHud && ev.type == KeyEventType.KeyDown) okOpenedHud = false // something else pressed
                // Holding OK can open something (the star's groups, the captions' style): the rest
                // of that press, letting go included, mustn't choose the first thing in it.
                if (ev.nativeKeyEvent.keyCode in OK_KEYS) {
                    if (ev.type == KeyEventType.KeyDown && ev.nativeKeyEvent.repeatCount == 0) okPressedOn = overlay
                    val elsewhere = okPressedOn != null && okPressedOn != overlay
                    if (ev.type == KeyEventType.KeyUp) okPressedOn = null
                    if (elsewhere) return@onPreviewKeyEvent true
                }
                // Compose would spend the first Back press moving focus out of the focused item;
                // send Back straight to the open screen's Back handler instead.
                if (ev.nativeKeyEvent.keyCode == KeyEvent.KEYCODE_BACK) {
                    val e = ev.nativeKeyEvent
                    if (ev.type == KeyEventType.KeyUp) {
                        // Letting go after a hold does nothing more.
                        backDown = false
                        if (!backHoldDone) (activity as? ComponentActivity)?.onBackPressedDispatcher?.onBackPressed()
                        backHoldDone = false
                    } else if (e.repeatCount == 0) {
                        backHoldDone = false
                        backDown = true
                        backPresses++ // starts timing it (below)
                    } else if (e.isLongPress || e.eventTime - e.downTime >= OK_HOLD_MS) {
                        backHeld()
                    }
                    return@onPreviewKeyEvent true
                }
                if (overlay != Overlay.None && ev.type == KeyEventType.KeyDown) {
                    when (ev.nativeKeyEvent.keyCode) {
                        KeyEvent.KEYCODE_SEARCH -> return@onPreviewKeyEvent true // never the system's search over ours
                        KeyEvent.KEYCODE_DPAD_UP, KeyEvent.KEYCODE_DPAD_DOWN, KeyEvent.KEYCODE_DPAD_LEFT, KeyEvent.KEYCODE_DPAD_RIGHT ->
                            if (rootSelfFocused) {
                                if (overlay is Overlay.Window) runCatching { windowFocus.requestFocus() } // not the guide under it
                                else focusManager.moveFocus(FocusDirection.Enter)
                                return@onPreviewKeyEvent true }
                    }
                }
                // Media keys (the Shield remote's ⏪ ⏯ ⏩) on live TV and catch-up, also with the
                // OK menu open. The guide grid uses ⏪ ⏩ for days, so it keeps them.
                if (ev.type == KeyEventType.KeyDown && current != null && takeover == null && !updateDialog && ask == null &&
                    (overlay == Overlay.None || overlay == Overlay.Hud)
                ) {
                    val held = ev.nativeKeyEvent.repeatCount > 3
                    val paused = if (playingBack) vm.player.paused else vm.livePaused.value
                    val handled = when (ev.nativeKeyEvent.keyCode) {
                        KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE -> { vm.togglePause(); true }
                        KeyEvent.KEYCODE_MEDIA_PLAY -> { if (paused) vm.togglePause(); true }
                        KeyEvent.KEYCODE_MEDIA_PAUSE -> { if (!paused) vm.togglePause(); true }
                        KeyEvent.KEYCODE_MEDIA_REWIND -> { vm.skip(if (held) -60_000 else -10_000); true }
                        KeyEvent.KEYCODE_MEDIA_FAST_FORWARD -> {
                            if (!playingBack) { if (!held) vm.showMessage("You're watching live") }
                            else vm.skip(if (held) 120_000 else 30_000)
                            true
                        }
                        KeyEvent.KEYCODE_MEDIA_RECORD -> {
                            if (recordingsOn && !held && rec == null) current?.let { close(); vm.askToRecord(it) }
                            true
                        }
                        else -> false
                    }
                    if (handled) { if (playingBack) seekShownAt = SystemClock.elapsedRealtime(); return@onPreviewKeyEvent true }
                }
                // Two pictures: OK makes the one with the sound large and the other small (or
                // back to side by side); held, it opens the OK menu instead.
                if (second != null && overlay == Overlay.None && takeover == null && !updateDialog && ask == null &&
                    ev.nativeKeyEvent.keyCode in OK_KEYS
                ) {
                    val e = ev.nativeKeyEvent
                    when {
                        ev.type == KeyEventType.KeyDown && e.repeatCount == 0 -> okInMulti = true
                        ev.type == KeyEventType.KeyDown && okInMulti && (e.isLongPress || e.eventTime - e.downTime >= OK_HOLD_MS) -> {
                            okInMulti = false
                            overlay = Overlay.Hud; okOpenedHud = true; okHoldDone = true
                        }
                        ev.type == KeyEventType.KeyUp && okInMulti -> { okInMulti = false; vm.toggleSecondBig() }
                    }
                    return@onPreviewKeyEvent true
                }
                if (overlay != Overlay.None || takeover != null || updateDialog || ask != null || ev.type != KeyEventType.KeyDown) return@onPreviewKeyEvent false
                if (playingBack) {
                    // Catch-up, and the recording of a pause: Left/Right skip back 10 s / ahead 30 s (held: faster). OK opens the HUD with
                    // its playback controls showing (OK there pauses; Down reaches the other buttons),
                    // so remotes without Menu or Info keys still reach captions, audio and the rest.
                    val repeat = ev.nativeKeyEvent.repeatCount
                    val handled = when (ev.nativeKeyEvent.keyCode) {
                        KeyEvent.KEYCODE_DPAD_LEFT -> { vm.skip(if (repeat > 3) -60_000 else -10_000); true }
                        KeyEvent.KEYCODE_DPAD_RIGHT -> { vm.skip(if (repeat > 3) 120_000 else 30_000); true }
                        KeyEvent.KEYCODE_DPAD_CENTER, KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER -> {
                            // The error screen is up: OK tries again (from where catch-up or the recording was).
                            if (stopped == null && (tuneError ?: playback.error) != null) { vm.retryNow(); return@onPreviewKeyEvent true }
                            transportOpen = true; overlay = Overlay.Hud; okOpenedHud = true; return@onPreviewKeyEvent true
                        }
                        else -> false
                    }
                    if (handled) { seekShownAt = SystemClock.elapsedRealtime(); return@onPreviewKeyEvent true }
                }
                if (second != null) {
                    // Two pictures: Left/Right move the sound, Up/Down change that picture's channel.
                    val handled = when (ev.nativeKeyEvent.keyCode) {
                        KeyEvent.KEYCODE_DPAD_LEFT -> { vm.setSoundRight(false); true }
                        KeyEvent.KEYCODE_DPAD_RIGHT -> { vm.setSoundRight(true); true }
                        KeyEvent.KEYCODE_DPAD_UP, KeyEvent.KEYCODE_CHANNEL_UP -> { if (soundRight) vm.zapSecond(+1) else vm.zap(+1); true }
                        KeyEvent.KEYCODE_DPAD_DOWN, KeyEvent.KEYCODE_CHANNEL_DOWN -> { if (soundRight) vm.zapSecond(-1) else vm.zap(-1); true }
                        else -> false
                    }
                    if (handled) return@onPreviewKeyEvent true
                }
                when (ev.nativeKeyEvent.keyCode) {
                    KeyEvent.KEYCODE_DPAD_UP, KeyEvent.KEYCODE_CHANNEL_UP -> { vm.zap(+1); true }
                    KeyEvent.KEYCODE_DPAD_DOWN, KeyEvent.KEYCODE_CHANNEL_DOWN -> { vm.zap(-1); true }
                    KeyEvent.KEYCODE_DPAD_CENTER, KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER -> {
                        if (stopped != null) vm.resume()
                        // The error screen is up: OK tries again now (it also retries by itself).
                        else if (current != null && (tuneError ?: playback.error) != null) vm.retryNow()
                        else if (current != null) { overlay = Overlay.Hud; okOpenedHud = true }
                        true
                    }
                    KeyEvent.KEYCODE_MENU, KeyEvent.KEYCODE_INFO -> { if (current != null) overlay = Overlay.Hud; true }
                    KeyEvent.KEYCODE_DPAD_RIGHT -> {
                        if (canFindServer && stopped == null && tuneError != null) vm.findServerAgain()
                        else if (current != null) overlay = Overlay.Info
                        true
                    }
                    KeyEvent.KEYCODE_GUIDE -> { overlay = Overlay.Grid; true }
                    KeyEvent.KEYCODE_DPAD_LEFT -> { overlay = Overlay.Drawer; true }
                    KeyEvent.KEYCODE_LAST_CHANNEL -> { vm.previousChannel(); true }
                    KeyEvent.KEYCODE_SEARCH -> { searchByVoice = false; overlay = Overlay.Search; true }
                    // The remote's mic, where the TV passes it to the app (Google TV keeps it for the Assistant).
                    KeyEvent.KEYCODE_VOICE_ASSIST, KeyEvent.KEYCODE_ASSIST -> { searchByVoice = true; overlay = Overlay.Search; true }
                    KeyEvent.KEYCODE_CAPTIONS -> { vm.toggleCaptions(); true }
                    else -> false
                }
            },
    ) {
        Pictures(vm, current, second, soundRight, secondBig, handover, inGuide = shown == Overlay.Grid)
        // The banner (and with it the clock) is up.
        val bannerUp = current != null && (bannerVisible || overlay == Overlay.Hud) &&
            shown !in listOf(Overlay.Drawer, Overlay.Grid, Overlay.Search, Overlay.Sports, Overlay.Recordings, Overlay.Info)

        val err = tuneError ?: playback.error
        if (stopped != null) {
            // Dim the last frame, so a stopped stream doesn't look like a frozen picture.
            Box(Modifier.fillMaxSize().background(Color(0xB3000000)))
        }
        if (stopped != null && overlay == Overlay.None) {
            Box(Modifier.align(Alignment.Center).background(Tuner.PanelSolid, RoundedCornerShape(12.dp)).padding(32.dp)) {
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    Text(stopped!!.title, color = Tuner.Text, fontSize = 24.sp)
                    stopped!!.note?.let {
                        Text("“$it”", color = Tuner.Head, fontSize = 22.sp, fontWeight = FontWeight.SemiBold,
                            modifier = Modifier.padding(vertical = 8.dp))
                    }
                    Text("OK to watch again · Up/Down or Left to pick another channel", color = Tuner.Muted, fontSize = 16.sp)
                }
            }
        } else if (current == null && overlay == Overlay.None) {
            Box(Modifier.align(Alignment.Center).background(Tuner.Panel, RoundedCornerShape(12.dp)).padding(28.dp)) {
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    Text(if (index == null) "Loading channels…" else "No channels yet", color = Tuner.Text, fontSize = 24.sp)
                    if (index != null) Text(
                        "Ask whoever runs House Tuner to add a TV provider. Channels appear here by themselves.",
                        color = Tuner.Muted,
                        fontSize = 16.sp,
                    )
                }
            }
        } else if (err != null && overlay == Overlay.None) {
            Box(Modifier.align(Alignment.Center).background(Tuner.Panel, RoundedCornerShape(12.dp)).padding(28.dp)) {
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    Text(err, color = Tuner.Error, fontSize = 22.sp)
                    Text("OK to try again · Up/Down to change channel · Left for channels · Back for the guide", color = Tuner.Muted, fontSize = 15.sp)
                    if (canFindServer && tuneError != null) Text(
                        "▶ Find the server, if it moved to another address",
                        color = Tuner.Head, fontSize = 17.sp, modifier = Modifier.padding(top = 10.dp),
                    )
                }
            }
        } else if (playback.buffering && current != null && !handover) {
            Text(
                "Loading…",
                color = Tuner.Text,
                fontSize = 18.sp,
                // Below the clock while the banner's up.
                modifier = Modifier.align(Alignment.TopEnd).padding(start = 32.dp, end = 32.dp, bottom = 32.dp, top = if (bannerUp) 100.dp else 32.dp)
                    .background(Tuner.Panel, RoundedCornerShape(8.dp)).padding(horizontal = 14.dp, vertical = 8.dp),
            )
        }


        val cu = catchup
        if (cu != null && overlay == Overlay.None) {
            CatchupBar(vm, cu, seekShownAt, Modifier.align(Alignment.BottomCenter))
        }
        if (shifted && cu == null && overlay == Overlay.None) {
            current?.let { ShiftBar(vm, it, seekShownAt, Modifier.align(Alignment.BottomCenter)) }
        }

        rec?.let { if (overlay == Overlay.None) RecordingBar(vm, it, seekShownAt, Modifier.align(Alignment.BottomCenter)) }

        val cur = current
        // (A recording starting shows its bar instead.)
        if (cur != null && bannerUp && (rec == null || overlay == Overlay.Hud)) {
            HudClock(Modifier.align(Alignment.TopEnd))
            Banner(
                vm, cur, listKey, captionsOn, playback.hasCaptions, playback.audioChannels,
                Modifier.align(Alignment.BottomStart),
                recording = rec,
                collapsed = overlay == Overlay.Hud && recentOpen,
                buttons = if (overlay == Overlay.Hud) {
                    {
                        HudButtons(
                            vm = vm,
                            updateAvailable = update !is UpdateState.None,
                            onUpdate = { close(); vm.showUpdateDialog() },
                            recent = recentIds.filter { it != cur.id }.mapNotNull { index?.channelsById?.get(it) }.take(10),
                            onPickRecent = { ch -> vm.tune(ch, null); close() },
                            captionsOn = captionsOn,
                            hasCaptions = playback.hasCaptions,
                            audioTrackCount = playback.audioTracks.size,
                            favouriteIn = index?.favGroupsFor(cur)?.filter { cur.id in it.channelIds }.orEmpty(),
                            onChannels = { overlay = Overlay.Grid },
                            onSearch = { overlay = Overlay.Search },
                            onSports = { overlay = Overlay.Sports },
                            onCaptions = vm::toggleCaptions,
                            onCaptionStyle = { overlay = Overlay.CaptionStyle },
                            onAudio = { overlay = Overlay.Audio },
                            onFavourite = { vm.toggleFavourite(cur) },
                            onFavouriteGroups = { openLists(listOf(cur)) },
                            onPrevious = { vm.previousChannel(); close() },
                            onInfo = { overlay = Overlay.Info },
                            onClose = ::close,
                            showRecent = recentOpen,
                            onShowRecent = { recentOpen = it },
                            showTransport = transportOpen,
                            onShowTransport = { transportOpen = it },
                            onRecord = { close(); vm.askToRecord(cur) },
                            onRecordings = { vm.openRecordings(); overlay = Overlay.Recordings },
                            // Not during catch-up or a pause's recording: Left/Right skip there.
                            secondOpen = if (secondOffered && !playingBack) second != null else null,
                            onSecond = {
                                if (second != null) { vm.closeSecond(); close() }
                                else { overlay = Overlay.Drawer; pickingSecond = true }
                            },
                        )
                    }
                } else null,
            )
        }

        if (pickingSecond && overlay == Overlay.Drawer) Text(
            "Pick a channel for the second picture",
            color = Tuner.Text, fontSize = 20.sp, fontWeight = FontWeight.SemiBold,
            // Bottom right: the channel list's own heading is along the top.
            // Narrow enough to stay clear of the list, which takes the left ~60%.
            modifier = Modifier.align(Alignment.BottomEnd).padding(32.dp).widthIn(max = 300.dp)
                .background(Tuner.Panel, RoundedCornerShape(10.dp)).padding(horizontal = 18.dp, vertical = 10.dp),
        )
        // The group list opens with "On other TVs" up to date (it's also polled every 15 s).
        LaunchedEffect(overlay) {
            if (overlay == Overlay.Drawer) vm.refreshWatching()
        }
        when (shown) {
            Overlay.None -> Unit
            Overlay.Drawer -> index?.let { idx ->
                ChannelDrawer(
                    vm = vm, index = idx, current = current, listKey = listKey,
                    onPick = { ch, key -> if (pickingSecond) vm.tuneSecond(ch, key) else vm.tune(ch, key); close() },
                    onLists = { openLists(it) },
                    onSports = { overlay = Overlay.Sports },
                    onRecordings = if (recordingsOn && !pickingSecond) ({ vm.openRecordings(); overlay = Overlay.Recordings }) else null,
                    onClose = ::close,
                    picked = picked, onPicked = { picked = it },
                    covered = overlay is Overlay.Window,
                )
            }
            Overlay.Grid -> index?.let { idx ->
                GridOverlay(
                    vm = vm, index = idx, current = current, playingId = current?.id.takeIf { rec == null }, listKey = listKey,
                    // OK on what's on now goes full screen on it (tuning it first if it isn't playing).
                    onTune = { ch, key -> if (ch.id != current?.id || rec != null) vm.tune(ch, key); close() },
                    onCatchup = { ch, p, key -> vm.playCatchup(ch, p, key); close() },
                    onMessage = vm::showMessage,
                    onClose = ::close,
                    onBack = ::backToExit,
                    onLists = { chs, p -> openLists(chs, p) },
                    picked = picked, onPicked = { picked = it },
                    covered = overlay is Overlay.Window || ask != null,
                )
            }
            Overlay.Hud -> Unit // drawn inside the banner above
            Overlay.Search -> index?.let { idx ->
                SearchOverlay(
                    vm, idx,
                    startWithVoice = searchByVoice,
                    // Into the channel's own category, so the banner shows it and Up/Down
                    // go through it (null: none, and the usual list is kept).
                    onPick = { ch -> vm.tune(ch, idx.categoryFor(ch)?.key, why = "search"); close() },
                    onPickProgramme = { ch, hit ->
                        val p = hit.programme
                        val now = System.currentTimeMillis() / 1000
                        when {
                            p.isOn(now) -> { vm.tune(ch, idx.categoryFor(ch)?.key, why = "search"); close() }
                            hit.catchup -> { vm.playCatchup(ch, p, listKey = idx.categoryFor(ch)?.key); close() }
                            else -> vm.askAboutProgramme(ch, p)
                        }
                    },
                    onClose = ::close,
                )
            }
            Overlay.Sports -> index?.let { idx ->
                SportsOverlay(
                    vm, idx,
                    // Into the channel's own category, as from search, so Up/Down go through it.
                    // If it doesn't play, the next channel showing the game is tried.
                    onWatch = { g, ch -> vm.watchGame(g, ch) { c -> idx.categoryFor(c)?.key }; close() },
                    onClose = ::close,
                )
            }
            Overlay.Recordings -> RecordingsOverlay(vm, onClose = ::close, covered = ask != null || takeover != null)
            Overlay.CaptionStyle -> CaptionStyleOverlay(vm, onClose = ::close)
            Overlay.Audio -> AudioOverlay(playback.audioTracks, onPick = { vm.selectAudio(it); close() }, onClose = ::close)
            Overlay.Info -> InfoOverlay(vm, current, onClose = ::close, modifier = Modifier.align(Alignment.BottomStart))
            is Overlay.Window -> Unit // below
        }

        val window = overlay as? Overlay.Window
        val overGuide = shown == Overlay.Drawer || shown == Overlay.Grid
        if (window != null) Box(Modifier.fillMaxSize().then(if (overGuide) Modifier.background(Color(0x99000000)) else Modifier)) {
            Box(
                // The arrows stay in the window: the guide under it is still there to move to.
                Modifier.focusRequester(windowFocus).focusProperties { onExit = { cancelFocusChange() } }.focusGroup()
                    .then(if (overGuide) Modifier.background(Tuner.PanelSolid) else Modifier),
            ) {
                index?.let { idx ->
                    FavouritesWindow(
                        vm, idx, window,
                        // Picking several starts from a guide, with the channel held already ticked.
                        onPickMore = if (overGuide && picked == null) {
                            { picked = (window as? Overlay.Favourites)?.channels.orEmpty().map { it.id }.toSet(); overlay = under }
                        } else null,
                        onOpen = { overlay = it },
                        onBack = { overlay = under },
                        onDone = { picked = null; overlay = under },
                    )
                }
            }
        }

        takeover?.let { TakeoverDialog(it, onTakeOver = vm::takeOver, onCancel = vm::cancelTakeover) }
        ask?.let { if (takeover == null) AskDialog(it, onAnswer = vm::answer, onDismiss = vm::dismissAsk) }
        val due = dueReminder
        if (due != null && takeover == null && ask == null) {
            ReminderDialog(
                due,
                onWatch = {
                    vm.dismissReminder()
                    index?.channelsById?.get(due.channelId)?.let { vm.tune(it, null, why = "reminder") }
                        ?: vm.showMessage("${due.channelName} isn't in the lineup any more")
                    overlay = Overlay.None
                },
                onDismiss = vm::dismissReminder,
            )
        }
        if (updateDialog && takeover == null && ask == null) {
            UpdateDialog(update, onInstall = vm::installUpdate, onLater = vm::dismissUpdate)
        }
        idleWarning?.let { IdleWarning(it) } // over everything: any button answers it (MainActivity)

        message?.let {
            Text(
                it,
                color = Tuner.Text,
                fontSize = 18.sp,
                modifier = Modifier.align(Alignment.TopCenter).padding(top = 32.dp)
                    .background(Tuner.Panel, RoundedCornerShape(10.dp)).padding(horizontal = 20.dp, vertical = 10.dp),
            )
        }
    }
}

@androidx.annotation.OptIn(UnstableApi::class)
@Composable
private fun VideoSurface(vm: AppViewModel, modifier: Modifier) {
    val look by vm.captionLook.collectAsStateWithLifecycle()
    val captions = remember { mutableStateOf<CaptionRenderer?>(null) }
    DisposableEffect(Unit) {
        onDispose { captions.value?.detach(vm.player.player) }
    }
    AndroidView(
        factory = { ctx ->
            PlayerView(ctx).apply {
                useController = false
                isFocusable = false
                resizeMode = AspectRatioFrameLayout.RESIZE_MODE_FIT
                setShutterBackgroundColor(android.graphics.Color.BLACK)
                setKeepContentOnPlayerReset(true)
                player = vm.player.player
                captions.value = CaptionRenderer(this).also { it.attach(vm.player.player) }
            }
        },
        update = { captions.value?.setLook(look) },
        modifier = modifier,
    )
}

/** The pictures: the main one, and the second picture when there is one. Each video view
 *  stays where it is in the layout and only changes size (full screen, the guide's preview,
 *  half the screen), so going between one and two pictures never restarts either of them.
 *  Side by side, the one playing its sound has a gold frame; Left/Right move the sound. [big]:
 *  large and small instead, the large one being the one with the sound. With
 *  [handover] the second picture is full size, covering the main one while that starts. */
@Composable
private fun Pictures(
    vm: AppViewModel, main: Channel?, second: Channel?, soundRight: Boolean, big: Boolean, handover: Boolean,
    inGuide: Boolean,
) {
    val split = second != null && !inGuide
    val secondShown = split || (handover && !inGuide)
    BoxWithConstraints(Modifier.fillMaxSize()) {
        val side = 24.dp
        val gap = 16.dp
        val nameRow = 44.dp
        val room = maxWidth - side * 2 - gap
        // Where each picture goes: x, y, width (16:9).
        fun place(right: Boolean): Triple<Dp, Dp, Dp> {
            if (!big) {
                val w = room / 2
                return Triple(side + if (right) w + gap else 0.dp, (maxHeight - w * 9f / 16f - nameRow) / 2, w)
            }
            // Large on the left, small on its right lined up with its bottom edge.
            val bigW = room * 0.74f
            val smallW = room - bigW
            val bigTop = (maxHeight - bigW * 9f / 16f - nameRow) / 2
            return if (right == soundRight) Triple(side, bigTop, bigW)
            else Triple(side + bigW + gap, bigTop + (bigW - smallW) * 9f / 16f, smallW)
        }
        fun tile(right: Boolean) = place(right).let { (x, y, w) -> Modifier.offset(x = x, y = y).size(w, w * 9f / 16f) }

        // In the guide the main view shrinks into the preview window, so playback never restarts.
        VideoSurface(vm, when {
            inGuide -> Modifier.padding(start = GuideLayout.previewX, top = GuideLayout.previewY)
                .size(GuideLayout.previewW, GuideLayout.previewH)
            split -> tile(false).padding(3.dp)
            else -> Modifier.fillMaxSize()
        })
        if (secondShown) SecondSurface(vm, if (split) tile(true).padding(3.dp) else Modifier.fillMaxSize())

        if (split && second != null) {
            val state2 by vm.player2.state.collectAsStateWithLifecycle()
            val playback by vm.player.state.collectAsStateWithLifecycle()
            // How to use it, for a few seconds after it opens.
            var hint by remember { mutableStateOf(true) }
            LaunchedEffect(Unit) { delay(8_000); hint = false }
            for (right in listOf(false, true)) {
                val ch = if (right) second else main
                val withSound = right == soundRight
                Box(tile(right).border(3.dp, if (withSound) Tuner.Head else Color.Transparent, RoundedCornerShape(6.dp))) {
                    val loading = if (right) state2.buffering else playback.buffering
                    if (loading) Text(
                        "Loading…", color = Tuner.Text, fontSize = 16.sp,
                        modifier = Modifier.align(Alignment.Center).background(Tuner.Panel, RoundedCornerShape(8.dp))
                            .padding(horizontal = 12.dp, vertical = 6.dp),
                    )
                }
                Row(
                    place(right).let { (x, y, w) -> Modifier.offset(x = x, y = y + w * 9f / 16f + 10.dp).width(w) },
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    Text(if (withSound) "🔈" else "", color = Tuner.Head, fontSize = 18.sp)
                    OneLine(ch?.name.orEmpty(), scroll = false, color = if (withSound) Tuner.Text else Tuner.Muted, fontSize = 20.sp,
                        fontWeight = if (withSound) FontWeight.SemiBold else FontWeight.Normal)
                }
            }
            if (hint) Text(
                "◀ ▶ move the sound  ·  ▲ ▼ change its channel  ·  OK larger  ·  Back for one picture",
                color = Tuner.Muted, fontSize = 16.sp,
                modifier = Modifier.align(Alignment.BottomCenter).padding(bottom = 40.dp)
                    .background(Tuner.Panel, RoundedCornerShape(8.dp)).padding(horizontal = 16.dp, vertical = 8.dp),
            )
        }
    }
}

/** The second picture's video. It's drawn in the app's own window (a TextureView), not on a
 *  video layer of its own like the main picture: some TVs (the Google TV Streamer) stop
 *  showing the main picture's layer when a second one above it goes away, so the picture
 *  froze when the second picture was made full size and then handed over. */
@androidx.annotation.OptIn(UnstableApi::class)
@Composable
private fun SecondSurface(vm: AppViewModel, modifier: Modifier) {
    val player = vm.player2.player
    AndroidView(
        factory = { ctx ->
            val texture = android.view.TextureView(ctx)
            AspectRatioFrameLayout(ctx).apply {
                resizeMode = AspectRatioFrameLayout.RESIZE_MODE_FIT
                setBackgroundColor(android.graphics.Color.BLACK)
                isFocusable = false
                addView(texture, android.widget.FrameLayout.LayoutParams(
                    android.view.ViewGroup.LayoutParams.MATCH_PARENT, android.view.ViewGroup.LayoutParams.MATCH_PARENT,
                    android.view.Gravity.CENTER,
                ))
                fun fit(v: androidx.media3.common.VideoSize) {
                    if (v.width > 0 && v.height > 0) setAspectRatio(v.width * v.pixelWidthHeightRatio / v.height)
                }
                val sizes = object : androidx.media3.common.Player.Listener {
                    override fun onVideoSizeChanged(videoSize: androidx.media3.common.VideoSize) = fit(videoSize)
                }
                fit(player.videoSize)
                player.addListener(sizes)
                player.setVideoTextureView(texture)
                tag = texture to sizes
            }
        },
        onRelease = { view ->
            @Suppress("UNCHECKED_CAST")
            val parts = view.tag as Pair<android.view.TextureView, androidx.media3.common.Player.Listener>
            val (texture, sizes) = parts
            player.removeListener(sizes)
            player.clearVideoTextureView(texture)
        },
        modifier = modifier,
    )
}

@Composable
private fun Banner(
    vm: AppViewModel,
    ch: Channel,
    listKey: String?,
    captionsOn: Boolean,
    hasCaptions: Boolean,
    audioChannels: Int?,
    modifier: Modifier,
    recording: io.github.kyle95wm.housetuner.data.Recording? = null, // playing instead of the channel
    collapsed: Boolean = false, // only the buttons' own content (recent channels) shows
    buttons: (@Composable () -> Unit)? = null,
) {
    val index by vm.index.collectAsStateWithLifecycle()
    val list = listKey?.let { index?.listsByKey?.get(it) }
    Column(
        modifier.padding(32.dp).then(if (buttons != null) Modifier.fillMaxWidth() else Modifier.widthIn(max = 900.dp))
            .background(Tuner.Panel, RoundedCornerShape(14.dp))
            .padding(horizontal = 22.dp, vertical = 12.dp),
    ) {
    if (!collapsed) Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(18.dp),
    ) {
        if (recording != null) {
            Column(Modifier.weight(1f, fill = false)) {
                OneLine(recording.title, scroll = true, color = Tuner.Text, fontSize = 26.sp, fontWeight = FontWeight.SemiBold)
                Text("Recorded from ${recording.channel} · ${dayAndTime(recording.programmeStart ?: recording.start)}",
                    color = Tuner.Muted, fontSize = 15.sp, maxLines = 1)
            }
        } else {
        if (ch.logo.isNotBlank()) {
            AsyncImage(model = ch.logo, imageLoader = vm.imageLoader, contentDescription = null, modifier = Modifier.size(72.dp, 48.dp))
        }
        // A long name gives up its room first (it scrolls), so the programme and badges keep theirs.
        Column(Modifier.weight(1f, fill = false)) {
            OneLine(ch.name, scroll = true, color = Tuner.Text, fontSize = 26.sp, fontWeight = FontWeight.SemiBold)
            val where = listOfNotNull(index?.providerName(ch)?.takeIf { it.isNotBlank() }, list?.title).distinct()
            Text(where.joinToString(" · "), color = Tuner.Muted, fontSize = 15.sp, maxLines = 1)
        }
        val nowS = rememberNowS()
        val (on, next) = nowNextOf(vm, ch, nowS)
        if (on != null || next != null) {
            Spacer(Modifier.width(8.dp))
            Column(Modifier.widthIn(min = 200.dp, max = 420.dp)) {
                if (on != null) {
                    OneLine(on.title, scroll = true, color = Tuner.Text, fontSize = 19.sp, fontWeight = FontWeight.SemiBold)
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text(timeRange(on), color = Tuner.Muted, fontSize = 13.sp)
                        Spacer(Modifier.width(10.dp))
                        ProgressBar(on.progress(nowS), Modifier.width(120.dp))
                        val minuteS = rememberMinuteS()
                        minutesLeft(on.stop, minuteS)?.let {
                            Spacer(Modifier.width(10.dp))
                            Text(it, color = Tuner.Muted, fontSize = 13.sp, maxLines = 1)
                        }
                    }
                }
                if (next != null) OneLine("Next ${clock(next.start)} · ${next.title}", scroll = true, color = Tuner.Muted, fontSize = 14.sp)
            }
        }
        }
        Spacer(Modifier.width(8.dp))
        val night by vm.player.nightStatus.collectAsStateWithLifecycle()
        if (night != NightStatus.Off) NightBadge(applies = night == NightStatus.On)
        audioBadge(audioChannels)?.let { Badge(it) }
        if (captionsOn) Badge(if (hasCaptions) "CC" else "CC –")
    }
    if (buttons != null) {
        if (!collapsed) Spacer(Modifier.height(10.dp))
        buttons()
    }
    }
}

/** The time, top right, while the banner is up. */
@Composable
private fun HudClock(modifier: Modifier) {
    val nowS = rememberMinuteS()
    Text(
        clock(nowS),
        color = Tuner.Text, fontSize = 26.sp, fontWeight = FontWeight.SemiBold,
        modifier = modifier.padding(32.dp).background(Tuner.Panel, RoundedCornerShape(14.dp))
            .padding(horizontal = 20.dp, vertical = 10.dp),
    )
}

/** The playing sound's layout, for the banner: "5.1", "2.0" and so on. */
fun audioBadge(channels: Int?): String? = when (channels) {
    null, 0 -> null
    1 -> "Mono"
    2 -> "2.0"
    6 -> "5.1"
    8 -> "7.1"
    else -> "$channels ch"
}

@Composable
fun Badge(text: String) {
    Text(
        text,
        color = Tuner.Text,
        fontSize = 13.sp,
        fontWeight = FontWeight.Bold,
        modifier = Modifier.background(Tuner.Row, RoundedCornerShape(6.dp)).padding(horizontal = 8.dp, vertical = 3.dp),
    )
}


/**
 * Night Mode is on for this channel: a gold moon, or a grey "Night –" when this TV can't
 * apply it (its sound goes out undecoded), as "CC –" does for captions.
 */
@Composable
private fun NightBadge(applies: Boolean) {
    val color = if (applies) Tuner.Head else Tuner.Muted
    Row(
        Modifier.background(Tuner.Row, RoundedCornerShape(6.dp)).padding(horizontal = 8.dp, vertical = 3.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        // A crescent: a disc with an offset disc of the badge's colour over it.
        Canvas(Modifier.size(12.dp)) {
            val r = size.minDimension / 2
            drawCircle(color, r, center)
            drawCircle(Tuner.Row, r * 0.82f, center + Offset(r * 0.55f, -r * 0.35f))
        }
        Spacer(Modifier.width(5.dp))
        Text(if (applies) "Night" else "Night –", color = color, fontSize = 13.sp, fontWeight = FontWeight.Bold)
    }
}


/**
 * Catch-up: what's playing back, where in it, and paused or not. Shows for a few seconds
 * after a skip, and stays up while paused.
 */
@Composable
private fun CatchupBar(vm: AppViewModel, cu: io.github.kyle95wm.housetuner.data.Catchup, shownAt: Long, modifier: Modifier) {
    var tick by remember { mutableLongStateOf(SystemClock.elapsedRealtime()) }
    LaunchedEffect(Unit) { while (true) { delay(500); tick = SystemClock.elapsedRealtime() } }
    val paused = vm.player.paused
    val pos = vm.player.positionMs
    // Against the whole programme: the provider's file may start part-way or cover only part of it.
    val into = (cu.start - cu.programmeStart) * 1000 + pos
    val dur = (cu.stop - cu.programmeStart).coerceAtLeast(1) * 1000
    val recent = tick - shownAt < 4_000
    val startup = tick - shownAt < 0 || shownAt == 0L && pos < 6_000
    if (!(paused || recent || startup)) return
    Column(
        modifier.padding(horizontal = 48.dp, vertical = 28.dp).fillMaxWidth()
            .background(Tuner.Panel, RoundedCornerShape(12.dp)).padding(horizontal = 24.dp, vertical = 14.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Badge("⟲ Catch-up")
            Spacer(Modifier.width(12.dp))
            OneLine(cu.title, scroll = true, color = Tuner.Text, fontSize = 20.sp, fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f))
            Text(if (paused) "❚❚ Paused" else "", color = Tuner.Head, fontSize = 18.sp, fontWeight = FontWeight.Bold)
        }
        Spacer(Modifier.height(10.dp))
        ProgressBar((into.toFloat() / dur).coerceIn(0f, 1f), Modifier.fillMaxWidth())
        Spacer(Modifier.height(6.dp))
        Row {
            Text("${clock(cu.start + pos / 1000)}  ·  ${mmss(into)} of ${mmss(dur)}", color = Tuner.Muted, fontSize = 14.sp, modifier = Modifier.weight(1f))
            Text("◀ 10 s   OK controls   30 s ▶   Back: live", color = Tuner.Muted, fontSize = 14.sp)
        }
    }
}

/**
 * Resumed from a pause: the recording playing, how far behind live, and paused or not. Shows
 * for a few seconds after resuming or a skip, and stays up while paused.
 */
@Composable
private fun ShiftBar(vm: AppViewModel, ch: Channel, shownAt: Long, modifier: Modifier) {
    var tick by remember { mutableLongStateOf(SystemClock.elapsedRealtime()) }
    LaunchedEffect(Unit) { while (true) { delay(500); tick = SystemClock.elapsedRealtime() } }
    val since = remember { SystemClock.elapsedRealtime() } // just resumed (or back from a menu)
    val sp = vm.player.shiftPosition() ?: return
    val paused = vm.player.paused
    val recent = tick - shownAt < 4_000
    val startup = tick - since < 5_000
    if (!(paused || recent || startup)) return
    val atS = sp.atMs?.let { it / 1000 }
    val title = atS?.let { vm.programmeTitleAt(ch, it) } ?: ch.name
    Column(
        modifier.padding(horizontal = 48.dp, vertical = 28.dp).fillMaxWidth()
            .background(Tuner.Panel, RoundedCornerShape(12.dp)).padding(horizontal = 24.dp, vertical = 14.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Badge(behindLive(sp.behindMs))
            Spacer(Modifier.width(12.dp))
            OneLine(title, scroll = true, color = Tuner.Text, fontSize = 20.sp, fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f))
            Text(if (paused) "❚❚ Paused" else "", color = Tuner.Head, fontSize = 18.sp, fontWeight = FontWeight.Bold)
        }
        Spacer(Modifier.height(10.dp))
        ProgressBar((sp.positionMs.toFloat() / sp.durationMs.coerceAtLeast(1)).coerceIn(0f, 1f), Modifier.fillMaxWidth())
        Spacer(Modifier.height(6.dp))
        Row {
            Text(
                (atS?.let { "${clock(it)}  ·  " } ?: "") + "${mmss(sp.positionMs)} of ${mmss(sp.durationMs)} recorded",
                color = Tuner.Muted, fontSize = 14.sp, modifier = Modifier.weight(1f),
            )
            Text("◀ 10 s   OK controls   30 s ▶   Back: live", color = Tuner.Muted, fontSize = 14.sp)
        }
    }
}

/** How long OK is held, in full screen, to go back to live. */
internal const val OK_HOLD_MS = 800L
internal val OK_KEYS = setOf(KeyEvent.KEYCODE_DPAD_CENTER, KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER)

/** The Record row over the lists: for the programme highlighted in the guide, or what's on. */
@Composable
private fun recordRow(vm: AppViewModel, window: Overlay.Favourites, onDone: () -> Unit): Pair<String, () -> Unit>? {
    val on by vm.recordingsOn.collectAsStateWithLifecycle()
    val recordings by vm.recordings.collectAsStateWithLifecycle()
    val ch = window.channels.singleOrNull()
    val nowS = rememberNowS()
    val p = window.programme ?: nowNextOf(vm, ch, nowS).first
    if (!on || ch == null || p == null || p.stop <= nowS || recordings?.of(ch.id, p) != null) return null
    return "Record ${p.title}, ${if (p.isOn(nowS)) "until ${clock(p.stop)}" else dayAndTime(p.start)}" to { onDone(); vm.record(ch, p) }
}

/** The favourites windows: choose lists, name a new one, and manage them. Back goes one step back. */
@Composable
private fun FavouritesWindow(
    vm: AppViewModel,
    index: LineupIndex,
    window: Overlay.Window,
    onPickMore: (() -> Unit)?,
    onOpen: (Overlay.Window) -> Unit,
    /** Closes the window, back to what's under it. */
    onBack: () -> Unit,
    /** The same, finished with the channels being picked. */
    onDone: () -> Unit,
) {
    when (window) {
        is Overlay.Favourites -> FavouritesOverlay(
            index = index,
            channels = window.channels,
            onSet = { g, chs, on -> vm.setFavourites(g, chs, on) },
            onPickMore = onPickMore,
            record = recordRow(vm, window, onDone),
            onNewGroup = { onOpen(Overlay.NewGroup(window.channels)) },
            onManage = { onOpen(Overlay.ManageGroups(window)) },
            onBack = onBack,
            onDone = onDone,
        )
        is Overlay.NewGroup -> NewGroupOverlay(
            providerName = window.channels.firstOrNull()?.let { index.providerName(it) }.orEmpty(),
            onCreate = { name -> vm.createGroupAndAdd(name, window.channels); onDone() },
            onClose = { onOpen(Overlay.Favourites(window.channels)) },
        )
        is Overlay.ManageGroups -> ManageGroupsOverlay(
            index = index,
            onOpen = { g -> onOpen(Overlay.GroupChannels(g.id, window)) },
            onMove = vm::moveGroup,
            onRename = { g -> onOpen(Overlay.RenameGroup(g, window)) },
            onDelete = vm::deleteGroup,
            onClose = { onOpen(window.from) },
        )
        is Overlay.GroupChannels -> GroupChannelsOverlay(
            index = index,
            groupId = window.groupId,
            onMove = vm::moveChannelInGroup,
            onRemove = vm::removeFromGroup,
            onClose = { onOpen(window.from) },
        )
        is Overlay.RenameGroup -> NewGroupOverlay(
            providerName = window.group.sourceId?.let { index.providersById[it]?.name }.orEmpty(),
            initialName = window.group.name,
            title = "Rename group",
            confirmLabel = "Rename",
            onCreate = { name -> vm.renameGroup(window.group, name); onOpen(window.from) },
            onClose = { onOpen(window.from) },
        )
    }
}
