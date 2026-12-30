package io.github.kyle95wm.housetuner.ui

import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.mutableStateMapOf
import android.os.Build
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.tv.material3.LocalContentColor
import io.github.kyle95wm.housetuner.data.EventLog
import io.github.kyle95wm.housetuner.data.nowAndNext
import androidx.compose.ui.input.key.type
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusDirection
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.platform.LocalSoftwareKeyboardController
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.Surface
import androidx.tv.material3.Text
import coil.compose.AsyncImage
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import io.github.kyle95wm.housetuner.BuildConfig
import io.github.kyle95wm.housetuner.data.Channel
import io.github.kyle95wm.housetuner.data.Programme
import io.github.kyle95wm.housetuner.data.SearchHit
import io.github.kyle95wm.housetuner.data.deviceModel
import io.github.kyle95wm.housetuner.data.ChannelList
import io.github.kyle95wm.housetuner.data.FavGroup
import io.github.kyle95wm.housetuner.data.LineupIndex
import io.github.kyle95wm.housetuner.player.AudioTrack

private val RowShape = RoundedCornerShape(8.dp)

@Composable
internal fun SidePanel(width: Int, content: @Composable () -> Unit) {
    Box(
        Modifier.fillMaxHeight().width(width.dp)
            .background(Brush.horizontalGradient(listOf(Tuner.PanelSolid, Tuner.Panel, Tuner.PanelSolid.copy(alpha = 0.8f))))
    ) { content() }
}

@Composable
private fun Title(text: String, modifier: Modifier = Modifier) {
    Text(text, color = Tuner.Head, fontSize = 22.sp, fontWeight = FontWeight.Bold, modifier = modifier)
}

@Composable
fun TunerButton(text: String, onClick: () -> Unit, modifier: Modifier = Modifier) {
    Surface(
        onClick = onClick,
        modifier = modifier,
        shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(10.dp)),
        colors = buttonColors(),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1.05f),
    ) {
        Text(
            text,
            fontSize = 16.sp,
            fontWeight = FontWeight.SemiBold,
            maxLines = 1,
            softWrap = false,
            modifier = Modifier.padding(horizontal = 14.dp, vertical = 7.dp),
        )
    }
}

@Composable
internal fun ListRow(
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    height: Int = 54,
    onLongClick: (() -> Unit)? = null,
    highlighted: Boolean = false,
    content: @Composable RowScope.() -> Unit,
) {
    Surface(
        onClick = onClick,
        onLongClick = onLongClick,
        modifier = modifier.fillMaxWidth().height(height.dp),
        shape = ClickableSurfaceDefaults.shape(RowShape),
        colors = if (highlighted) {
            ClickableSurfaceDefaults.colors(
                containerColor = Tuner.Row, contentColor = Tuner.Text,
                focusedContainerColor = Tuner.Gold, focusedContentColor = Tuner.Navy,
            )
        } else rowColors(),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1f),
    ) {
        Row(Modifier.fillMaxSize().padding(horizontal = 14.dp), verticalAlignment = Alignment.CenterVertically) { content() }
    }
}

// ---- HUD ---------------------------------------------------------------------

@Composable
fun HudButtons(
    vm: AppViewModel,
    updateAvailable: Boolean,
    onUpdate: () -> Unit,
    recent: List<Channel>,
    onPickRecent: (Channel) -> Unit,
    captionsOn: Boolean,
    hasCaptions: Boolean,
    audioTrackCount: Int,
    /** The groups the channel is in: the main Favourites list, others, or none. */
    favouriteIn: List<FavGroup>,
    onChannels: () -> Unit,
    onSearch: () -> Unit,
    onSports: () -> Unit,
    onCaptions: () -> Unit,
    onCaptionStyle: () -> Unit,
    onAudio: () -> Unit,
    onFavourite: () -> Unit,
    onFavouriteGroups: () -> Unit,
    onPrevious: () -> Unit,
    onInfo: () -> Unit,
    onClose: () -> Unit,
    showRecent: Boolean,
    /** Multi view: open a second picture, or close it (null: not offered here). */
    secondOpen: Boolean? = null,
    onSecond: () -> Unit = {},
    onShowRecent: (Boolean) -> Unit,
    /** The server records: record this channel (or stop), and the list of recordings. */
    onRecord: () -> Unit = {},
    onRecordings: () -> Unit = {},
    showTransport: Boolean = false,
    onShowTransport: (Boolean) -> Unit = {},
) {
    BackHandler(onBack = onClose)
    val current by vm.current.collectAsStateWithLifecycle()
    // While a recording plays, the buttons about the channel would be about something not on screen.
    val playingRecording = vm.recPlaying.collectAsStateWithLifecycle().value != null
    val canRecord by vm.recordingsOn.collectAsStateWithLifecycle()
    val catchup by vm.catchup.collectAsStateWithLifecycle()
    val recordings by vm.recordings.collectAsStateWithLifecycle()
    val first = remember { FocusRequester() }
    val firstRecent = remember { FocusRequester() }
    // Recent channels stay hidden until Down; then they're all the HUD shows (the banner
    // collapses), and Up brings the buttons back.
    val nowS = rememberNowS()
    val guide by vm.nowNext.data.collectAsStateWithLifecycle()
    LaunchedEffect(recent) { vm.nowNext.want(recent) }
    LaunchedEffect(showRecent, showTransport) {
        delay(30)
        if (showTransport) return@LaunchedEffect // the controls focus their seek bar
        runCatching { if (showRecent) firstRecent.requestFocus() else first.requestFocus() }
    }
    fun down(ev: androidx.compose.ui.input.key.KeyEvent, key: androidx.compose.ui.input.key.Key) =
        ev.type == androidx.compose.ui.input.key.KeyEventType.KeyDown && ev.key == key
    Column {
        // Up from the buttons: playback controls (seek bar, rewind, pause, fast forward, live).
        val ch = current
        if (showTransport && ch != null) {
            TransportControls(vm, ch, onExit = { onShowTransport(false) })
        }
        if (!showRecent && !showTransport) Row(
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.padding(top = 8.dp).onPreviewKeyEvent { ev ->
                when {
                    recent.isNotEmpty() && down(ev, androidx.compose.ui.input.key.Key.DirectionDown) -> { onShowRecent(true); true }
                    down(ev, androidx.compose.ui.input.key.Key.DirectionUp) -> { onShowTransport(true); true }
                    else -> false
                }
            },
        ) {
            Text("▲", color = Tuner.Muted, fontSize = 14.sp, modifier = Modifier.padding(end = 2.dp))
            // Icons; each shows its name above it while focused.
            HudIconButton(HudIcon.Guide, "Guide", onChannels, Modifier.focusRequester(first))
            HudIconButton(HudIcon.Search, "Search", onSearch)
            HudIconButton(HudIcon.Sports, "Sports", onSports)
            HudIconButton(
                HudIcon.Captions,
                when {
                    !captionsOn -> "Captions off · hold OK for style"
                    hasCaptions -> "Captions on · hold OK for style"
                    else -> "Captions on (none on this channel)"
                },
                onCaptions,
                active = captionsOn,
                onLongClick = onCaptionStyle,
            )
            // Only when this channel actually carries more than one audio track.
            if (audioTrackCount > 1) HudIconButton(HudIcon.Audio, "Audio ($audioTrackCount tracks)", onAudio)
            // In catch-up, only while that programme is still on: a finished one can't be recorded.
            if (canRecord && !playingRecording && catchup?.let { it.stop <= nowS } != true) {
                val rec = current?.let { recordings?.now(it.id, nowS) }
                HudIconButton(HudIcon.Record, if (rec != null) "Recording until ${clock(rec.end)} · OK to stop" else "Record", onRecord, active = rec != null)
            }
            if (canRecord) HudIconButton(HudIcon.Recordings, "Recordings", onRecordings)
            if (!playingRecording) HudIconButton(
                HudIcon.Favourite,
                when {
                    favouriteIn.isEmpty() -> "Add to favourites · hold OK for groups"
                    favouriteIn.any { it.builtin != null } -> "In favourites · hold OK for groups"
                    else -> "In ${favouriteIn.first().name} · hold OK for groups"
                },
                onFavourite,
                active = favouriteIn.isNotEmpty(),
                onLongClick = onFavouriteGroups,
            )
            if (!playingRecording) HudIconButton(HudIcon.Previous, "Previous channel", onPrevious)
            if (secondOpen != null) HudIconButton(
                HudIcon.TwoPictures,
                if (secondOpen) "Close the second picture" else "Second picture: two channels at once",
                onSecond,
                active = secondOpen,
            )
            if (!playingRecording) HudIconButton(HudIcon.Info, "Info", onInfo)
            if (updateAvailable) HudIconButton(HudIcon.Update, "Update available", onUpdate, badge = true)
            if (recent.isNotEmpty()) Text("▼ Recent", color = Tuner.Muted, fontSize = 14.sp, modifier = Modifier.padding(start = 6.dp))
        }
        // Down from the buttons: the last channels this TV watched, from any provider. Up hides them.
        if (recent.isNotEmpty() && showRecent) {
            LazyRow(
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                modifier = Modifier.onPreviewKeyEvent { ev ->
                    if (down(ev, androidx.compose.ui.input.key.Key.DirectionUp)) { onShowRecent(false); true } else false
                },
            ) {
                itemsIndexed(recent, key = { _, ch -> ch.id }) { i, ch ->
                    RecentTile(vm, ch, guide, nowS, onClick = { onPickRecent(ch) },
                        modifier = if (i == 0) Modifier.focusRequester(firstRecent) else Modifier)
                }
            }
        }
    }
}

// ---- search ------------------------------------------------------------------

@Composable
fun SearchOverlay(
    vm: AppViewModel,
    index: LineupIndex,
    onPick: (Channel) -> Unit,
    onPickProgramme: (Channel, SearchHit) -> Unit,
    onClose: () -> Unit,
    startWithVoice: Boolean = false,
) {
    BackHandler(onBack = onClose)
    var query by remember { mutableStateOf("") }
    val micFocus = remember { FocusRequester() }
    // Voice: the TV's own speech recognizer (Google on Google TV and the Shield).
    val ctx = androidx.compose.ui.platform.LocalContext.current
    val voiceIntent = remember {
        android.content.Intent(android.speech.RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
            .putExtra(android.speech.RecognizerIntent.EXTRA_LANGUAGE_MODEL, android.speech.RecognizerIntent.LANGUAGE_MODEL_WEB_SEARCH)
            .putExtra(android.speech.RecognizerIntent.EXTRA_PROMPT, "Say a programme or channel")
    }
    // Every app that can listen, the TV's own (Google's) first, so there's no "Complete action
    // using". One that closes straight away hands over to the next.
    val recognizers = remember {
        ctx.packageManager.queryIntentActivities(voiceIntent, 0).map { it.activityInfo.packageName }.distinct()
            .sortedBy { if (it == KATNISS) 0 else 1 }
    }
    val canVoice = recognizers.isNotEmpty()
    var attempt by remember { mutableStateOf(0) }
    var listenedAt by remember { mutableStateOf(0L) }
    var tryNext by remember { mutableStateOf<Int?>(null) }
    // The Shield's Google TV app (katniss) won't listen for an app without the microphone
    // permission; Google TV's speech app doesn't ask.
    fun hasMic() = ctx.checkSelfPermission(android.Manifest.permission.RECORD_AUDIO) ==
        android.content.pm.PackageManager.PERMISSION_GRANTED
    var micAnswer by remember { mutableStateOf<Boolean?>(null) }
    val askMic = androidx.activity.compose.rememberLauncherForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.RequestPermission(),
    ) { micAnswer = it }

    val channels = remember(query, index) { index.search(query).take(50) }
    // Results come in two tabs; Channels first. A search no channel matches opens on
    // Programmes once they're in.
    var tab by remember { mutableStateOf(SearchTab.Channels) }
    // Moving onto a tab picks it, so focus is steered to the picked one from above and below.
    val channelsTab = remember { FocusRequester() }
    val programmesTab = remember { FocusRequester() }
    fun focusTab() = runCatching { (if (tab == SearchTab.Channels) channelsTab else programmesTab).requestFocus() }.isSuccess
    fun isKeyDown(ev: androidx.compose.ui.input.key.KeyEvent, key: androidx.compose.ui.input.key.Key) =
        ev.type == androidx.compose.ui.input.key.KeyEventType.KeyDown && ev.key == key
    var hits by remember { mutableStateOf<List<SearchHit>?>(emptyList()) }
    var searching by remember { mutableStateOf(false) }
    val recentSearches by vm.recentSearches.collectAsStateWithLifecycle()
    val fieldFocus = remember { FocusRequester() }
    val keyboard = LocalSoftwareKeyboardController.current
    val focusManager = LocalFocusManager.current
    val nowS = rememberNowS()
    val scope = androidx.compose.runtime.rememberCoroutineScope()
    // Focus back on the box without the keyboard (Down goes to the results).
    fun refocusQuietly() = scope.launch { runCatching { fieldFocus.requestFocus() }; delay(150); keyboard?.hide() }
    // After a recent search (or the keyboard's Search key): focus the first result once it's in.
    val firstResult = remember { FocusRequester() }
    var focusFirstResult by remember { mutableStateOf(false) }
    fun heard(said: String) {
        focusFirstResult = true
        query = said.take(60)
        vm.rememberSearch(said)
    }
    val voice = androidx.activity.compose.rememberLauncherForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.StartActivityForResult(),
    ) { r ->
        val said = r.data?.getStringArrayListExtra(android.speech.RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()?.trim()
        val tookMs = android.os.SystemClock.elapsedRealtime() - listenedAt
        val quick = said.isNullOrBlank() && tookMs < 1_500 // closed before anyone could speak
        if (said.isNullOrBlank()) {
            val how = if (r.resultCode == android.app.Activity.RESULT_OK) "nothing heard" else "cancelled (${r.resultCode})"
            EventLog.add("Voice search: ${recognizers.getOrNull(attempt)} closed after ${tookMs} ms, $how")
        }
        if (quick && attempt + 1 < recognizers.size) {
            tryNext = attempt + 1
        } else if (quick) {
            vm.showMessage("Voice search didn't start on this TV. Type your search instead.")
            scope.launch { delay(100); runCatching { micFocus.requestFocus() } }
        } else if (!said.isNullOrBlank()) {
            heard(said)
        } else {
            // Nothing said (or cancelled): back on the mic.
            scope.launch { delay(100); runCatching { micFocus.requestFocus() } }
        }
    }
    var listening by remember { mutableStateOf(false) }
    val speech = remember {
        if (android.speech.SpeechRecognizer.isRecognitionAvailable(ctx)) android.speech.SpeechRecognizer.createSpeechRecognizer(ctx) else null
    }
    DisposableEffect(speech) { onDispose { speech?.destroy() } }
    fun listenHere() {
        val sr = speech ?: run { vm.showMessage("Voice search isn't available on this TV"); return }
        if (listening) { sr.stopListening(); return }
        fun words(b: android.os.Bundle?) =
            b?.getStringArrayList(android.speech.SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull()?.trim()
        sr.setRecognitionListener(object : android.speech.RecognitionListener {
            override fun onReadyForSpeech(params: android.os.Bundle?) {}
            override fun onBeginningOfSpeech() {}
            override fun onRmsChanged(rmsdB: Float) {}
            override fun onBufferReceived(buffer: ByteArray?) {}
            override fun onEndOfSpeech() {}
            override fun onEvent(eventType: Int, params: android.os.Bundle?) {}
            override fun onPartialResults(partialResults: android.os.Bundle?) {
                words(partialResults)?.takeIf { it.isNotBlank() }?.let { query = it.take(60) }
            }
            override fun onResults(results: android.os.Bundle?) {
                listening = false
                val said = words(results)
                if (!said.isNullOrBlank()) heard(said)
                else { vm.showMessage("Didn't catch that. Press the mic and try again."); runCatching { micFocus.requestFocus() } }
            }
            override fun onError(error: Int) {
                listening = false
                EventLog.add("Voice search: listening on the TV stopped (error $error)")
                val quiet = error == android.speech.SpeechRecognizer.ERROR_NO_MATCH ||
                    error == android.speech.SpeechRecognizer.ERROR_SPEECH_TIMEOUT
                vm.showMessage(if (quiet) "Didn't catch that. Press the mic and try again." else "Voice search didn't work just now. Try again, or type.")
                runCatching { micFocus.requestFocus() }
            }
        })
        query = ""
        listening = true
        sr.startListening(
            android.content.Intent(android.speech.RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
                .putExtra(android.speech.RecognizerIntent.EXTRA_LANGUAGE_MODEL, android.speech.RecognizerIntent.LANGUAGE_MODEL_WEB_SEARCH)
                .putExtra(android.speech.RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
                .putExtra(android.speech.RecognizerIntent.EXTRA_CALLING_PACKAGE, ctx.packageName),
        )
    }
    fun listen(at: Int = 0) {
        keyboard?.hide()
        if (recognizers.getOrNull(at) == KATNISS) {
            // The Shield's Google TV app opens its voice bar for other apps but never listens,
            // so listen here, with its speech service, as the app the microphone belongs to.
            if (!hasMic()) askMic.launch(android.Manifest.permission.RECORD_AUDIO) else listenHere()
            return
        }
        attempt = at
        listenedAt = android.os.SystemClock.elapsedRealtime()
        val pkg = recognizers.getOrNull(at)
        val intent = android.content.Intent(voiceIntent).apply { pkg?.let { setPackage(it) } }
        runCatching { voice.launch(intent) }.onFailure {
            EventLog.add("Voice search: $pkg wouldn't open: ${it.javaClass.simpleName}")
            if (at + 1 < recognizers.size) listen(at + 1)
            else vm.showMessage("Voice search isn't available on this TV")
        }
    }
    LaunchedEffect(tryNext) { tryNext?.let { tryNext = null; listen(it) } }
    LaunchedEffect(micAnswer) {
        when (micAnswer) {
            true -> { micAnswer = null; listen() }
            false -> {
                micAnswer = null
                EventLog.add("Voice search: microphone not allowed")
                vm.showMessage("To search by voice, allow House Tuner to use the microphone (it never records)")
                runCatching { micFocus.requestFocus() }
            }
            null -> {}
        }
    }
    LaunchedEffect(Unit) {
        delay(50)
        if (startWithVoice && canVoice) { listen(); return@LaunchedEffect }
        // The mic goes first: focusing the box would open the keyboard, which takes every key.
        if (canVoice) runCatching { micFocus.requestFocus() }
        else { runCatching { fieldFocus.requestFocus() }; keyboard?.show() }
    }
    LaunchedEffect(query) {
        if (channels.isNotEmpty()) tab = SearchTab.Channels
        val q = query.trim()
        if (q.length < 2) { hits = emptyList(); searching = false; return@LaunchedEffect }
        searching = true
        delay(350) // typing
        hits = vm.searchProgrammes(q)?.filter { index.channelsById.containsKey(it.channelId) }
            ?.distinctBy { it.channelId to it.start }
        searching = false
        if (channels.isEmpty() && !hits.isNullOrEmpty()) tab = SearchTab.Programmes
        if (focusFirstResult) {
            delay(80)
            if (runCatching { firstResult.requestFocus() }.isFailure) refocusQuietly()
            focusFirstResult = false
        }
    }

    SidePanel(960) {
        Column(Modifier.fillMaxSize().padding(start = 40.dp, top = 28.dp, end = 24.dp, bottom = 28.dp)) {
            Title("Search")
            Spacer(Modifier.height(14.dp))
            Row(verticalAlignment = Alignment.CenterVertically) {
                if (canVoice) {
                    MicButton(onClick = { listen() }, modifier = Modifier.focusRequester(micFocus))
                    Spacer(Modifier.width(12.dp))
                }
                BasicTextField(
                    value = query,
                    onValueChange = { query = it.take(60) },
                    singleLine = true,
                    textStyle = TextStyle(color = Tuner.Text, fontSize = 22.sp),
                    cursorBrush = SolidColor(Tuner.Head),
                    keyboardOptions = KeyboardOptions(imeAction = ImeAction.Search),
                    keyboardActions = KeyboardActions(onSearch = {
                        vm.rememberSearch(query)
                        keyboard?.hide()
                        if (searching) focusFirstResult = true
                        else if (runCatching { firstResult.requestFocus() }.isFailure) focusManager.moveFocus(FocusDirection.Down)
                    }),
                    modifier = Modifier.weight(1f).focusRequester(fieldFocus)
                        // Down leaves the box for the list (a text box would keep it for its cursor).
                        .onPreviewKeyEvent { ev ->
                            if (ev.type == androidx.compose.ui.input.key.KeyEventType.KeyDown &&
                                ev.key == androidx.compose.ui.input.key.Key.DirectionDown) {
                                keyboard?.hide()
                                if (query.isBlank() || !focusTab()) focusManager.moveFocus(FocusDirection.Down)
                                true
                            } else if (ev.key == androidx.compose.ui.input.key.Key.DirectionCenter) {
                                // OK opens the keyboard when it's let go. Compose opens it on the
                                // press, and the release then reaches the keyboard and types its
                                // first key ("q").
                                if (ev.type == androidx.compose.ui.input.key.KeyEventType.KeyUp) keyboard?.show()
                                true
                            } else if (canVoice && query.isEmpty() && ev.type == androidx.compose.ui.input.key.KeyEventType.KeyDown &&
                                ev.key == androidx.compose.ui.input.key.Key.DirectionLeft) {
                                keyboard?.hide()
                                runCatching { micFocus.requestFocus() }
                                true
                            } else false
                        }
                        .background(Tuner.Row, RoundedCornerShape(10.dp)).padding(horizontal = 16.dp, vertical = 14.dp),
                    decorationBox = { inner ->
                        if (query.isEmpty()) Text(
                            if (listening) "Listening… say a programme or channel" else "Programme or channel",
                            color = if (listening) Tuner.Head else Tuner.Muted, fontSize = 22.sp,
                        )
                        inner()
                    },
                )
            }
            Spacer(Modifier.height(10.dp))
            val resultsState = rememberLazyListState()
            val firstRecent = remember { FocusRequester() }
            val scope = rememberCoroutineScope()
            // Down on the last result goes round to the first.
            val lastResult = Modifier.wrapDown {
                scope.launch { resultsState.scrollToItem(0); delay(40); runCatching { firstResult.requestFocus() } }
            }
            LazyColumn(state = resultsState, verticalArrangement = Arrangement.spacedBy(4.dp), contentPadding = PaddingValues(bottom = 16.dp)) {
                if (query.isBlank()) {
                    if (recentSearches.isEmpty()) {
                        item { Text("Search channels, or programmes on now, coming up, or from the last few days (catch-up).", color = Tuner.Muted, fontSize = 16.sp, modifier = Modifier.padding(8.dp)) }
                    } else {
                        item { SectionLabel("Recent searches") }
                        itemsIndexed(recentSearches, key = { _, it -> "r:$it" }) { i, r ->
                            // This row goes away with the query set: keep focus in the panel.
                            ListRow(onClick = { focusFirstResult = true; query = r; vm.rememberSearch(r) }, height = 48,
                                modifier = if (i == 0) Modifier.focusRequester(firstRecent) else Modifier) {
                                Text("⟲", fontSize = 16.sp, modifier = Modifier.width(32.dp))
                                Text(r, fontSize = 18.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                            }
                        }
                        item(key = "clear") {
                            ListRow(onClick = { vm.clearSearches(); refocusQuietly() }, height = 44, modifier = Modifier.wrapDown {
                                scope.launch { resultsState.scrollToItem(0); delay(40); runCatching { firstRecent.requestFocus() } }
                            }) {
                                Text("Clear all", fontSize = 16.sp, color = inRow(Tuner.Muted))
                            }
                        }
                    }
                    return@LazyColumn
                }
                val h = hits
                item(key = "tabs") {
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                        modifier = Modifier.padding(bottom = 6.dp).onPreviewKeyEvent { ev ->
                            // Down: into this tab's results (or stay, with none).
                            if (isKeyDown(ev, androidx.compose.ui.input.key.Key.DirectionDown)) { runCatching { firstResult.requestFocus() }; true }
                            else if (isKeyDown(ev, androidx.compose.ui.input.key.Key.DirectionUp)) { runCatching { fieldFocus.requestFocus() }; true }
                            else false
                        },
                    ) {
                        SearchTabButton("Channels", channels.size.toString(), tab == SearchTab.Channels,
                            Modifier.focusRequester(channelsTab)) { tab = SearchTab.Channels }
                        SearchTabButton(
                            "Programmes",
                            when { searching -> "…"; h == null -> "–"; else -> h.size.toString() },
                            tab == SearchTab.Programmes,
                            Modifier.focusRequester(programmesTab),
                        ) { tab = SearchTab.Programmes }
                    }
                }
                if (tab == SearchTab.Channels) {
                    itemsIndexed(channels, key = { _, it -> "c:${it.id}" }) { i, ch ->
                        ListRow(onClick = { vm.rememberSearch(query); onPick(ch) },
                            modifier = (if (i == 0) Modifier.focusRequester(firstResult).onPreviewKeyEvent { ev ->
                                    isKeyDown(ev, androidx.compose.ui.input.key.Key.DirectionUp) && focusTab()
                                } else Modifier).then(if (i == channels.size - 1) lastResult else Modifier)) {
                            Box(Modifier.size(48.dp, 30.dp), contentAlignment = Alignment.Center) {
                                if (ch.logo.isNotBlank()) AsyncImage(model = ch.logo, imageLoader = vm.imageLoader, contentDescription = null, modifier = Modifier.fillMaxSize())
                            }
                            Spacer(Modifier.width(12.dp))
                            Text(ch.name, fontSize = 18.sp, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                            // On the gold focused row grey vanishes: go navy there, like ProgrammeResult does.
                            val focused = LocalContentColor.current == Tuner.Navy
                            val where = listOfNotNull(index.categoryFor(ch)?.title, index.providerName(ch).takeIf { it.isNotBlank() })
                            Text(where.joinToString("  ·  "), fontSize = 16.sp, fontWeight = FontWeight.Medium, maxLines = 1,
                                overflow = TextOverflow.Ellipsis, color = if (focused) Tuner.Navy else Tuner.Muted,
                                modifier = Modifier.padding(start = 12.dp).widthIn(max = 420.dp))
                        }
                    }
                    if (channels.isEmpty() && query.trim().isNotEmpty()) {
                        item { Text("No channels match \"$query\".", color = Tuner.Muted, fontSize = 17.sp, modifier = Modifier.padding(14.dp)) }
                    }
                } else {
                    if (!h.isNullOrEmpty()) {
                        itemsIndexed(h, key = { _, it -> "p:${it.channelId}:${it.start}" }) { i, hit ->
                            val ch = index.channelsById[hit.channelId] ?: return@itemsIndexed
                            ProgrammeResult(vm, ch, hit, nowS, onClick = { vm.rememberSearch(query); onPickProgramme(ch, hit) },
                                modifier = (if (i == 0) Modifier.focusRequester(firstResult).onPreviewKeyEvent { ev ->
                                    isKeyDown(ev, androidx.compose.ui.input.key.Key.DirectionUp) && focusTab()
                                } else Modifier).then(if (i == h.size - 1) lastResult else Modifier))
                        }
                    }
                    when {
                        query.trim().length < 2 -> item { Text("Type a little more to search programmes.", color = Tuner.Muted, fontSize = 16.sp, modifier = Modifier.padding(12.dp)) }
                        searching && h.isNullOrEmpty() -> item { Text("Searching the guide…", color = Tuner.Muted, fontSize = 16.sp, modifier = Modifier.padding(12.dp)) }
                        h == null -> item { Text("Couldn't search the guide right now.", color = Tuner.Muted, fontSize = 16.sp, modifier = Modifier.padding(12.dp)) }
                        h.isEmpty() -> item { Text("No programmes match \"$query\".", color = Tuner.Muted, fontSize = 17.sp, modifier = Modifier.padding(14.dp)) }
                    }
                }
            }
        }
    }
}

private enum class SearchTab { Channels, Programmes }

/** A results tab: picked by moving onto it (Left/Right), so Down goes straight into its list. */
@Composable
private fun SearchTabButton(label: String, count: String, selected: Boolean, modifier: Modifier, onSelect: () -> Unit) {
    Surface(
        onClick = onSelect,
        modifier = modifier.onFocusChanged { if (it.isFocused) onSelect() },
        shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(22.dp)),
        colors = ClickableSurfaceDefaults.colors(
            containerColor = if (selected) Tuner.Row else androidx.compose.ui.graphics.Color.Transparent,
            contentColor = if (selected) Tuner.Head else Tuner.Muted,
            focusedContainerColor = Tuner.Gold, focusedContentColor = Tuner.Navy,
        ),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1f),
    ) {
        Row(Modifier.padding(horizontal = 18.dp, vertical = 9.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(label, fontSize = 17.sp, fontWeight = FontWeight.SemiBold)
            Spacer(Modifier.width(8.dp))
            Text(count, fontSize = 15.sp)
        }
    }
}

@Composable
private fun SectionLabel(text: String) {
    Text(text, color = Tuner.Head, fontSize = 14.sp, fontWeight = FontWeight.Bold, modifier = Modifier.padding(start = 6.dp, top = 10.dp, bottom = 4.dp))
}

/** A programme found by search: channel logo, title and episode, channel and when. */
@Composable
private fun ProgrammeResult(vm: AppViewModel, ch: Channel, hit: SearchHit, nowS: Long, onClick: () -> Unit, modifier: Modifier = Modifier) {
    val p = hit.programme
    ListRow(onClick = onClick, height = 70, modifier = modifier) {
        val focused = LocalContentColor.current == Tuner.Navy
        val muted = if (focused) Tuner.Navy else Tuner.Muted
        Box(Modifier.size(48.dp, 30.dp), contentAlignment = Alignment.Center) {
            if (ch.logo.isNotBlank()) AsyncImage(model = ch.logo, imageLoader = vm.imageLoader, contentDescription = null, modifier = Modifier.fillMaxSize())
        }
        Spacer(Modifier.width(12.dp))
        Column(Modifier.weight(1f)) {
            Text(
                p.title + if (p.detail.isNotBlank()) "  ·  ${p.detail}" else "",
                fontSize = 17.sp, fontWeight = FontWeight.SemiBold, maxLines = 1, overflow = TextOverflow.Ellipsis,
            )
            Text("${ch.name}  ·  ${whenText(p, nowS)}", fontSize = 14.sp, color = muted, maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
        Spacer(Modifier.width(12.dp))
        when {
            p.isOn(nowS) -> Column(horizontalAlignment = Alignment.End, modifier = Modifier.width(120.dp)) {
                Text("On now", fontSize = 14.sp, fontWeight = FontWeight.Bold)
                Spacer(Modifier.height(4.dp))
                ProgressBar(p.progress(nowS), Modifier.fillMaxWidth(), color = if (focused) Tuner.Navy else Tuner.Head)
            }
            hit.catchup -> Text("⟲ Watch", fontSize = 14.sp, fontWeight = FontWeight.Bold)
            else -> Text("in ${untilText(p.start - nowS)}", fontSize = 14.sp, color = muted)
        }
    }
}

private fun whenText(p: Programme, nowS: Long): String {
    val day = { t: Long -> java.text.SimpleDateFormat("yyyyDDD", java.util.Locale.US).format(java.util.Date(t * 1000)) }
    val label = when (day(p.start)) {
        day(nowS) -> "Today"
        day(nowS + 86_400) -> "Tomorrow"
        day(nowS - 86_400) -> "Yesterday"
        else -> java.text.SimpleDateFormat("EEE d MMM", java.util.Locale.getDefault()).format(java.util.Date(p.start * 1000))
    }
    return "$label ${timeRange(p)}"
}

private fun untilText(s: Long): String {
    val m = (s / 60).coerceAtLeast(1)
    return when {
        m < 60 -> "$m min"
        m < 24 * 60 -> "${m / 60} h${if (m % 60 != 0L) " ${m % 60} min" else ""}"
        else -> "${m / 1440} d"
    }
}

// ---- audio, info -------------------------------------------------------------

@Composable
fun AudioOverlay(tracks: List<AudioTrack>, onPick: (String) -> Unit, onClose: () -> Unit) {
    BackHandler(onBack = onClose)
    val first = remember { FocusRequester() }
    val last = remember { FocusRequester() }
    LaunchedEffect(Unit) { delay(30); runCatching { first.requestFocus() } }
    SidePanel(560) {
        Column(Modifier.fillMaxSize().padding(40.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Title("Audio")
            Spacer(Modifier.height(8.dp))
            tracks.forEachIndexed { i, t ->
                ListRow(
                    onClick = { onPick(t.id) },
                    modifier = Modifier
                        .then(if (i == 0) Modifier.focusRequester(first).wrapUp { runCatching { last.requestFocus() } } else Modifier)
                        .then(if (i == tracks.size - 1) Modifier.focusRequester(last).wrapDown { runCatching { first.requestFocus() } } else Modifier),
                ) {
                    Text(if (t.selected) "✓" else "", fontSize = 18.sp, modifier = Modifier.width(32.dp))
                    Text(t.label, fontSize = 18.sp)
                }
            }
        }
    }
}

@Composable
fun InfoOverlay(vm: AppViewModel, channel: Channel?, onClose: () -> Unit, modifier: Modifier = Modifier) {
    BackHandler(onBack = onClose)
    val first = remember { FocusRequester() }
    LaunchedEffect(Unit) { delay(30); runCatching { first.requestFocus() } }
    Column(
        modifier.padding(32.dp).fillMaxWidth()
            .background(Tuner.Panel, RoundedCornerShape(14.dp)).padding(horizontal = 28.dp, vertical = 22.dp),
        verticalArrangement = Arrangement.spacedBy(14.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(18.dp)) {
            if (channel != null && channel.logo.isNotBlank()) {
                AsyncImage(model = channel.logo, imageLoader = vm.imageLoader, contentDescription = null, modifier = Modifier.size(96.dp, 60.dp))
            }
            Text(channel?.name ?: "", color = Tuner.Text, fontSize = 28.sp, fontWeight = FontWeight.SemiBold,
                maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
        val nowS = rememberNowS()
        val (on, next) = nowNextOf(vm, channel, nowS)
        NowNextDetails(on, next, nowS, descriptionLines = 8)
        TunerButton("Close", onClose, Modifier.focusRequester(first))
    }
}

// ---- favourites --------------------------------------------------------------

/** Choose the lists for one channel, or for several picked in a guide. */
@Composable
fun FavouritesOverlay(
    index: LineupIndex,
    channels: List<Channel>,
    onSet: (FavGroup, List<Channel>, Boolean) -> Unit,
    /** Back to the guide to tick more channels (null: not opened from one, or already picking). */
    onPickMore: (() -> Unit)?,
    onNewGroup: () -> Unit,
    onManage: () -> Unit,
    onBack: () -> Unit,
    onDone: () -> Unit,
    /** Record the programme highlighted in the guide: what the row says, and doing it. */
    record: Pair<String, () -> Unit>? = null,
) {
    BackHandler(onBack = onBack)
    val groups = index.favGroupsFor(channels)
    val providers = channels.map { it.sourceId }.toSet()
    // What this window added to each group, so OK again undoes just that.
    val added = remember { mutableStateMapOf<Int, Set<Int>>() }
    val first = remember { FocusRequester() }
    val done = remember { FocusRequester() }
    val state = rememberLazyListState()
    val scope = rememberCoroutineScope()
    LaunchedEffect(Unit) { delay(30); runCatching { first.requestFocus() } }
    // Up from the first row goes round to Done, and Down from Done to the first row.
    // (Up from it goes to the Record row instead, when there is one, and round from there.)
    val goRound = Modifier.wrapUp { runCatching { done.requestFocus() } }
    val firstRow = if (record == null) Modifier.focusRequester(first).then(goRound) else Modifier.focusRequester(first)
    SidePanel(640) {
        Column(Modifier.fillMaxSize().padding(40.dp)) {
            if (record != null) {
                ListRow(onClick = record.second, modifier = goRound) {
                    RecordDot(if (LocalContentColor.current == Tuner.Navy) Tuner.Navy else Tuner.LiveBar, 14)
                    Spacer(Modifier.width(22.dp))
                    OneLine(record.first, scroll = LocalContentColor.current == Tuner.Navy, fontSize = 18.sp)
                }
                Spacer(Modifier.height(14.dp))
            }
            Title("Favourites")
            Spacer(Modifier.height(6.dp))
            Text(channels.singleOrNull()?.name ?: "${channelCount(channels.size)}: ${channels.joinToString(", ") { it.name }}",
                color = Tuner.Text, fontSize = 18.sp, maxLines = 2, overflow = TextOverflow.Ellipsis)
            Spacer(Modifier.height(6.dp))
            Text(
                if (providers.size > 1) "These are from different providers, so only lists that can hold them all are here."
                else "Shows on every TV that uses these favourites.",
                color = Tuner.Muted, fontSize = 14.sp,
            )
            Spacer(Modifier.height(16.dp))
            LazyColumn(state = state, verticalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.weight(1f, fill = false)) {
                itemsIndexed(groups, key = { _, g -> g.id }) { i, g ->
                    val missing = channels.filter { it.id !in g.channelIds }
                    ListRow(
                        onClick = {
                            if (missing.isNotEmpty()) {
                                added[g.id] = missing.map { it.id }.toSet()
                                onSet(g, missing, true)
                            } else {
                                val ours = added.remove(g.id)
                                onSet(g, channels.filter { ours == null || it.id in ours }, false)
                            }
                        },
                        modifier = if (i == 0) firstRow else Modifier,
                    ) {
                        Text(if (missing.isEmpty()) "★" else "☆", fontSize = 20.sp, modifier = Modifier.width(36.dp))
                        Text(g.label, fontSize = 18.sp, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                        if (missing.isNotEmpty() && missing.size < channels.size) {
                            Text("${channels.size - missing.size} of ${channels.size} in it", fontSize = 14.sp, color = inRow(Tuner.Muted))
                        }
                    }
                }
                if (onPickMore != null) item(key = "more") {
                    ListRow(onClick = onPickMore) {
                        Text("✓", fontSize = 20.sp, modifier = Modifier.width(36.dp))
                        Text("Pick more channels…", fontSize = 18.sp)
                    }
                }
                // A new group holds one provider's channels.
                if (providers.size == 1) item(key = "new") {
                    ListRow(onClick = onNewGroup) {
                        Text("+", fontSize = 20.sp, modifier = Modifier.width(36.dp))
                        Text("New group for ${index.providerName(channels.first())}…", fontSize = 18.sp)
                    }
                }
                item(key = "manage") {
                    ListRow(onClick = onManage, modifier = if (groups.isEmpty()) firstRow else Modifier) {
                        Text("⚙", fontSize = 18.sp, modifier = Modifier.width(36.dp))
                        Text("Manage groups…", fontSize = 18.sp)
                    }
                }
            }
            Spacer(Modifier.height(16.dp))
            TunerButton("Done", onDone, Modifier.focusRequester(done).wrapDown {
                scope.launch { state.scrollToItem(0); delay(40); runCatching { first.requestFocus() } }
            })
        }
    }
}

@Composable
fun NewGroupOverlay(
    providerName: String,
    onCreate: (String) -> Unit,
    onClose: () -> Unit,
    initialName: String = "",
    title: String = "New favourite group",
    confirmLabel: String = "Create and add",
) {
    BackHandler(onBack = onClose)
    var name by remember { mutableStateOf(initialName) }
    val fieldFocus = remember { FocusRequester() }
    val keyboard = LocalSoftwareKeyboardController.current
    LaunchedEffect(Unit) { delay(50); runCatching { fieldFocus.requestFocus() }; keyboard?.show() }
    SidePanel(640) {
        Column(Modifier.fillMaxSize().padding(40.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Title(title)
            Text("For $providerName channels. It will show as \"$providerName · ${name.ifBlank { "…" }}\".", color = Tuner.Muted, fontSize = 15.sp)
            BasicTextField(
                value = name,
                onValueChange = { name = it.take(60) },
                singleLine = true,
                textStyle = TextStyle(color = Tuner.Text, fontSize = 22.sp),
                cursorBrush = SolidColor(Tuner.Head),
                keyboardOptions = KeyboardOptions(imeAction = ImeAction.Done),
                keyboardActions = KeyboardActions(onDone = { if (name.isNotBlank()) onCreate(name) }),
                modifier = Modifier.fillMaxWidth().focusRequester(fieldFocus)
                    // OK opens the keyboard when it's let go (see the search box).
                    .onPreviewKeyEvent { ev ->
                        if (ev.key != androidx.compose.ui.input.key.Key.DirectionCenter) false
                        else { if (ev.type == androidx.compose.ui.input.key.KeyEventType.KeyUp) keyboard?.show(); true }
                    }
                    .background(Tuner.Row, RoundedCornerShape(10.dp)).padding(horizontal = 16.dp, vertical = 14.dp),
                decorationBox = { inner ->
                    if (name.isEmpty()) Text("e.g. Sports", color = Tuner.Muted, fontSize = 22.sp)
                    inner()
                },
            )
            Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                TunerButton(confirmLabel, { if (name.isNotBlank()) onCreate(name) })
                TunerButton("Cancel", onClose)
            }
        }
    }
}


/** A recent channel: logo and name, what's on now and how far through it is. */
@Composable
private fun RecentTile(
    vm: AppViewModel,
    ch: Channel,
    guide: Map<Int, List<io.github.kyle95wm.housetuner.data.Programme>>,
    nowS: Long,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val on = guide[ch.id].nowAndNext(nowS).first
    Surface(
        onClick = onClick,
        modifier = modifier.width(270.dp).height(76.dp),
        shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(10.dp)),
        colors = buttonColors(),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1.04f),
    ) {
        Row(Modifier.fillMaxSize().padding(horizontal = 12.dp), verticalAlignment = Alignment.CenterVertically) {
            Box(Modifier.size(56.dp, 36.dp), contentAlignment = Alignment.Center) {
                if (ch.logo.isNotBlank()) {
                    AsyncImage(model = ch.logo, imageLoader = vm.imageLoader, contentDescription = null, modifier = Modifier.fillMaxSize())
                }
            }
            Spacer(Modifier.width(10.dp))
            Column(Modifier.weight(1f)) {
                val focused = LocalContentColor.current == Tuner.Navy
                OneLine(ch.name, scroll = focused, fontSize = 14.sp, fontWeight = FontWeight.Bold)
                OneLine(on?.title ?: "", scroll = focused, fontSize = 13.sp, color = if (focused) Tuner.Navy else Tuner.Muted)
                if (on != null) {
                    Spacer(Modifier.height(4.dp))
                    ProgressBar(on.progress(nowS), Modifier.fillMaxWidth(), color = if (focused) Tuner.Navy else Tuner.Head)
                }
            }
        }
    }
}


/** The voice search button: a microphone. */
@Composable
private fun MicButton(onClick: () -> Unit, modifier: Modifier = Modifier) {
    Surface(
        onClick = onClick,
        modifier = modifier.size(56.dp),
        shape = ClickableSurfaceDefaults.shape(RoundedCornerShape(28.dp)),
        colors = buttonColors(),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1.1f),
    ) {
        Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
            val c = LocalContentColor.current
            androidx.compose.foundation.Canvas(Modifier.size(26.dp)) {
                val w = size.width
                val h = size.height
                val stroke = androidx.compose.ui.graphics.drawscope.Stroke(width = w * 0.09f)
                drawRoundRect(c, topLeft = androidx.compose.ui.geometry.Offset(w * 0.33f, 0f),
                    size = androidx.compose.ui.geometry.Size(w * 0.34f, h * 0.6f),
                    cornerRadius = androidx.compose.ui.geometry.CornerRadius(w * 0.17f))
                drawArc(c, 0f, 180f, false, topLeft = androidx.compose.ui.geometry.Offset(w * 0.18f, h * 0.22f),
                    size = androidx.compose.ui.geometry.Size(w * 0.64f, h * 0.55f), style = stroke)
                drawLine(c, androidx.compose.ui.geometry.Offset(w / 2, h * 0.77f), androidx.compose.ui.geometry.Offset(w / 2, h * 0.95f), w * 0.09f)
                drawLine(c, androidx.compose.ui.geometry.Offset(w * 0.32f, h * 0.95f), androidx.compose.ui.geometry.Offset(w * 0.68f, h * 0.95f), w * 0.09f)
            }
        }
    }
}

private const val KATNISS = "com.google.android.katniss"
