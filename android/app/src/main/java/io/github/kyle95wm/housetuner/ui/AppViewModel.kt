package io.github.kyle95wm.housetuner.ui

import android.app.Application
import android.content.Intent
import android.os.SystemClock
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import coil.ImageLoader
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.jsonPrimitive
import io.github.kyle95wm.housetuner.data.CaptionLook
import io.github.kyle95wm.housetuner.data.EventLog
import io.github.kyle95wm.housetuner.data.NowNextCache
import io.github.kyle95wm.housetuner.data.Catchup
import io.github.kyle95wm.housetuner.data.GridCache
import io.github.kyle95wm.housetuner.data.Api
import io.github.kyle95wm.housetuner.data.FoundServer
import io.github.kyle95wm.housetuner.data.ServerFinder
import io.github.kyle95wm.housetuner.data.Servers
import io.github.kyle95wm.housetuner.data.AppRelease
import io.github.kyle95wm.housetuner.data.ApiException
import io.github.kyle95wm.housetuner.data.Channel
import io.github.kyle95wm.housetuner.data.RemoteCommand
import io.github.kyle95wm.housetuner.data.FavGroup
import io.github.kyle95wm.housetuner.data.LineupCache
import io.github.kyle95wm.housetuner.data.LineupIndex
import io.github.kyle95wm.housetuner.data.WATCHING_KEY
import io.github.kyle95wm.housetuner.data.Net
import io.github.kyle95wm.housetuner.data.Prefs
import io.github.kyle95wm.housetuner.data.Programme
import io.github.kyle95wm.housetuner.data.RecordRequest
import io.github.kyle95wm.housetuner.data.TimesRequest
import io.github.kyle95wm.housetuner.data.Recording
import io.github.kyle95wm.housetuner.data.Recordings
import io.github.kyle95wm.housetuner.data.Reminder
import io.github.kyle95wm.housetuner.data.ServerClock
import io.github.kyle95wm.housetuner.data.json
import kotlinx.serialization.encodeToString
import kotlinx.serialization.decodeFromString
import io.github.kyle95wm.housetuner.data.SourceFull
import io.github.kyle95wm.housetuner.player.AudioPref
import io.github.kyle95wm.housetuner.player.PlayerController
import io.github.kyle95wm.housetuner.player.SecondPlayer
import io.github.kyle95wm.housetuner.player.TvOff
import io.github.kyle95wm.housetuner.update.ShizukuInstaller
import io.github.kyle95wm.housetuner.update.UpdateAbility
import io.github.kyle95wm.housetuner.update.Updater

/** Every stream of a provider is in use: who has them, and who this TV may take over. */
/** Why playback stopped, and an optional note sent from the admin page. */
data class Stopped(val title: String, val note: String? = null)

/** A question on screen with its answers; the first has the highlight. Back is "none of these".
 *  [times]: also how early a recording starts and how late it ends, above the answers. */
data class Ask(val title: String, val text: String? = null, val options: List<Option>, val times: Times? = null) {
    class Option(val label: String, val run: () -> Unit = {})
}

/** How many minutes early a recording starts (null: it has begun) and how many late it ends. */
class Times(before: Int?, after: Int) {
    var before by mutableStateOf(before)
        private set
    var after by mutableIntStateOf(after)
        private set

    fun moveBefore(by: Int) { before = before?.let { step(BEFORE, it, by) } }
    fun moveAfter(by: Int) { after = step(AFTER, after, by) }

    /** The next choice up or down from [at], staying at the ends. */
    private fun step(choices: List<Int>, at: Int, by: Int): Int =
        (if (by > 0) choices.firstOrNull { it > at } else choices.lastOrNull { it < at }) ?: at

    companion object {
        const val USUAL_BEFORE = 0
        const val USUAL_AFTER = 2
        private val BEFORE = listOf(0, 2, 5, 10, 15, 30, 60)
        private val AFTER = listOf(0, 2, 5, 10, 15, 30, 60, 90, 120, 180, 240)
    }
}

data class TakeoverPrompt(val channel: Channel, val listKey: String?, val full: SourceFull)

sealed interface UpdateState {
    data object None : UpdateState
    data class Available(val release: AppRelease) : UpdateState
    data class Downloading(val release: AppRelease, val percent: Int) : UpdateState
    data class Installing(val release: AppRelease) : UpdateState
    data class Failed(val release: AppRelease, val message: String) : UpdateState
}

sealed interface Screen {
    data object Loading : Screen
    data class Pairing(val code: String?, val message: String?) : Screen
    /** Choosing the server (apps built without a server address; see [Servers]). */
    /** [fromMain]: opened from the error screen by a TV that's already paired, so Back returns to it. */
    data class Setup(val searching: Boolean, val found: List<FoundServer>, val message: String?, val fromMain: Boolean = false) : Screen
    data object Main : Screen
}

/** How long a game's channel has to show a picture before the next one is tried. */
private const val GAME_START_MS = 15_000L

/** Playback stops after this long without a button press... */
const val IDLE_STOP_MS = 4 * 3_600_000L
/** ...and the warning is up for this long before it does. */
const val IDLE_WARNING_MS = 2 * 60_000L

class AppViewModel(app: Application) : AndroidViewModel(app) {
    val prefs = Prefs(app)
    private val net = Net(app)
    private val api = Api(net.server, prefs)
    // Declared before init {}, which uses them (choosing the server and pairing).
    private val finder by lazy { ServerFinder(net) }
    private var findJob: Job? = null
    private var pairJob: Job? = null
    private val cache = LineupCache(app)
    val player = PlayerController(app, net.public, net.server) { prefs.token }
    /** The second picture (multi view), beside the main one. */
    val player2 = SecondPlayer(app, net.public, net.server) { prefs.token }
    /** Something is playing, so the TV mustn't go to sleep. At any other time it may. */
    val keepScreenOn: Flow<Boolean> =
        combine(player.running, player2.running) { main, second -> main || second }.distinctUntilChanged()
    /** What's on now and next (TV guide), fetched as screens need it. */
    val nowNext = NowNextCache(api, viewModelScope)
    /** Guide grid programmes, loaded as the grid scrolls. */
    val gridCache = GridCache(api, viewModelScope)
    val imageLoader: ImageLoader = ImageLoader.Builder(app).okHttpClient(net.public).build()
    /** Team badges, which come from the server, not the internet. */
    val badgeLoader: ImageLoader by lazy {
        imageLoader.newBuilder().okHttpClient(
            net.server.newBuilder().addInterceptor { chain ->
                val r = chain.request().newBuilder()
                prefs.token?.let { r.header("Authorization", "Bearer $it") }
                chain.proceed(r.build())
            }.build(),
        ).build()
    }

    init {
        // The audio track picked on this TV, picked again on every channel that has it.
        player.audioPreference = AudioPref.decode(prefs.audioPreference)
        player.onAudioPicked = { pref ->
            prefs.audioPreference = pref.encode()
            player.audioPreference = pref
        }
    }

    private val _screen = MutableStateFlow<Screen>(Screen.Loading)
    val screen: StateFlow<Screen> = _screen.asStateFlow()

    private val _index = MutableStateFlow<LineupIndex?>(null)
    val index: StateFlow<LineupIndex?> = _index.asStateFlow()

    private val _current = MutableStateFlow<Channel?>(null)
    val current: StateFlow<Channel?> = _current.asStateFlow()

    /** The list picker's provider filter: a source id, or 0 for every provider. Only what
     *  the picker shows; zapping still moves through the list in use. */
    private val _providerFilter = MutableStateFlow(prefs.providerFilter)
    val providerFilter: StateFlow<Int> = _providerFilter.asStateFlow()

    /** OK on the filter row: every provider → the first → the next … → every provider. */
    fun nextProviderFilter() {
        val ids = _index.value?.lineup?.providers?.map { it.id }.orEmpty()
        val at = ids.indexOf(_providerFilter.value)
        val next = if (at < 0) ids.firstOrNull() ?: 0 else ids.getOrNull(at + 1) ?: 0
        _providerFilter.value = next
        prefs.providerFilter = next
    }

    /** The list Up/Down zaps through. */
    private val _listKey = MutableStateFlow(prefs.lastListKey)
    val listKey: StateFlow<String?> = _listKey.asStateFlow()

    /** Recently watched channels, newest first (includes the one playing). */
    private val _recent = MutableStateFlow(prefs.recentChannels)
    val recent: StateFlow<List<Int>> = _recent.asStateFlow()

    private val _captionsOn = MutableStateFlow(prefs.captionsOn)
    val captionsOn: StateFlow<Boolean> = _captionsOn.asStateFlow()

    private val _captionLook = MutableStateFlow(prefs.captionLook)
    val captionLook: StateFlow<CaptionLook?> = _captionLook.asStateFlow()

    private val _takeover = MutableStateFlow<TakeoverPrompt?>(null)
    val takeover: StateFlow<TakeoverPrompt?> = _takeover.asStateFlow()

    /** Playback was stopped (taken over, stopped from the admin page, nobody watching). OK resumes. */
    private val _stopped = MutableStateFlow<Stopped?>(null)
    val stopped: StateFlow<Stopped?> = _stopped.asStateFlow()

    private val updater = Updater(app, net.server, prefs) { api.base }
    private val shizuku = ShizukuInstaller(app.packageName)
    private val _update = MutableStateFlow<UpdateState>(UpdateState.None)
    val update: StateFlow<UpdateState> = _update.asStateFlow()

    /** The centred "Update available" dialog, shown once per launch. */
    private val _updateDialog = MutableStateFlow(false)
    val updateDialog: StateFlow<Boolean> = _updateDialog.asStateFlow()
    private var offeredThisLaunch = false
    private var installAfterPermission = false
    private var lastUpdateCheck = 0L
    private val _catchup = MutableStateFlow<Catchup?>(null)
    /** The past programme playing, or null when live. */
    val catchup: StateFlow<Catchup?> = _catchup.asStateFlow()
    // ---- recordings (declared here, before init {} uses them; the rest is further down)
    private val _recordingsOn = MutableStateFlow(false)
    /** The server records. */
    val recordingsOn: StateFlow<Boolean> = _recordingsOn.asStateFlow()
    private val _recordings = MutableStateFlow<Recordings?>(null)
    val recordings: StateFlow<Recordings?> = _recordings.asStateFlow()
    private val _recPlaying = MutableStateFlow<Recording?>(null)
    /** The recording playing, or null. The channel ([current]) is then the one to go back to. */
    val recPlaying: StateFlow<Recording?> = _recPlaying.asStateFlow()
    private val _ask = MutableStateFlow<Ask?>(null)
    val ask: StateFlow<Ask?> = _ask.asStateFlow()
    private var placeJob: Job? = null
    /** The tab last open in the recordings list. */
    var recordingsTab = 0
    /** The recording played last: the list opens on it. */
    var lastRecording: Int? = null
        private set
    private var stoppedRecording: Recording? = null // stopped (nobody watching): OK carries on with it
    private val places: MutableMap<Int, Long> =
        runCatching { json.decodeFromString<Map<Int, Long>>(prefs.recordingPlaces) }.getOrDefault(emptyMap()).toMutableMap()

    private var catchupResumeMs = 0L
    private var foregroundAt = SystemClock.elapsedRealtime()
    private var autoInstallWaiting = false // an automatic update waits for playback to stop

    /** Screens the activity must open for us (Android's "install unknown apps" switch). */
    private val _launch = MutableSharedFlow<Intent>(extraBufferCapacity = 1)
    val launch: SharedFlow<Intent> = _launch

    private val _tuneError = MutableStateFlow<String?>(null)
    /** The error showing is that the server can't be reached (apps that find their own server
     *  then offer to look for it). */
    private val _secondOffered = MutableStateFlow(false)
    /** The server can play a second picture (older servers would stop the main one). */
    val secondOffered: StateFlow<Boolean> = _secondOffered
    private val _handover = MutableStateFlow(false)
    /** The second picture is full size, covering the main one while it starts. */
    val handover: StateFlow<Boolean> = _handover
    private val _serverUnreachable = MutableStateFlow(false)
    val serverUnreachable: StateFlow<Boolean> = _serverUnreachable.asStateFlow()
    val tuneError: StateFlow<String?> = _tuneError.asStateFlow()

    // ---- programme reminders (set from the guide; this TV only)
    private val _reminders = MutableStateFlow(
        runCatching { json.decodeFromString<List<Reminder>>(prefs.remindersJson) }.getOrDefault(emptyList())
    )
    val reminders: StateFlow<List<Reminder>> = _reminders.asStateFlow()
    /** A reminded programme that's starting: the "Starting now" dialog shows it. */
    private val _dueReminder = MutableStateFlow<Reminder?>(null)
    val dueReminder: StateFlow<Reminder?> = _dueReminder.asStateFlow()

    private fun saveReminders(list: List<Reminder>) {
        _reminders.value = list.sortedBy { it.start }
        prefs.remindersJson = json.encodeToString(_reminders.value)
    }

    fun hasReminder(channelId: Int, start: Long) = _reminders.value.any { it.channelId == channelId && it.start == start }

    /** OK on a future programme in the guide: set a reminder, or cancel the one set. */
    fun toggleReminder(ch: Channel, p: Programme) {
        if (hasReminder(ch.id, p.start)) {
            saveReminders(_reminders.value.filterNot { it.channelId == ch.id && it.start == p.start })
            showMessage("Reminder cancelled: ${p.title}")
        } else {
            saveReminders(_reminders.value + Reminder(ch.id, ch.name, p.title, p.start, p.stop))
            showMessage("Reminder set: ${p.title} at ${clock(p.start)} on ${ch.name}")
            EventLog.add("Reminder set: ${p.title} at ${p.start} on ${ch.name}")
        }
    }

    fun dismissReminder() { _dueReminder.value = null }

    /** Every 15 s: a reminder due within a minute is shown (once), unless that channel is
     *  already on. One that started up to 30 min ago still shows (the TV was off); older
     *  ones are dropped. */
    private fun checkReminders() {
        val now = ServerClock.nowS()
        // A "Starting now" dialog nobody answered goes once the programme is over.
        _dueReminder.value?.let { if (it.stop <= now) _dueReminder.value = null }
        // Only while the app is on screen: in the background (the TV in standby) a reminder
        // would be used up unseen, or shown hours later. Back on screen, one that started
        // less than 30 minutes ago still shows.
        if (!foreground) return
        val list = _reminders.value
        val keep = list.filter { it.start > now - 30 * 60 && it.stop > now }
        val due = keep.firstOrNull { it.start <= now + 60 }
        if (due != null && _dueReminder.value == null) {
            if (_current.value?.id == due.channelId && _recPlaying.value == null) {
                showMessage("${due.title} is starting")
            } else {
                _dueReminder.value = due
                EventLog.add("Reminder: ${due.title} on ${due.channelName}")
            }
            saveReminders(keep - due)
        } else if (keep.size != list.size) {
            saveReminders(keep)
        }
    }

    private val _messages = MutableSharedFlow<String>(extraBufferCapacity = 4)
    val messages: SharedFlow<String> = _messages
    /** Send to TV: something was sent here, so the screen closes menus and shows the video. */
    private val _showVideo = MutableSharedFlow<Unit>(extraBufferCapacity = 1)
    val showVideo: SharedFlow<Unit> = _showVideo
    fun showMessage(text: String) { _messages.tryEmit(text) }

    init {
        viewModelScope.launch {
            while (true) { checkReminders(); delay(15_000) }
        }
    }

    /** Recent zap times (key press to first frame), newest first, for the Info screen. */
    private val _zapTimes = MutableStateFlow<List<Long>>(emptyList())
    val zapTimes: StateFlow<List<Long>> = _zapTimes.asStateFlow()

    private var previousChannelId: Int? = null
    private var leaseId: String? = null
    private var tuneJob: Job? = null
    private var pollJob: Job? = null
    private var relocateJob: Job? = null
    private var lastRelocateAt = 0L
    private var watchingJob: Job? = null
    private var listenJob: Job? = null
    private var retryJob: Job? = null
    private var retries = 0
    private var foreground = false
    private var heartbeatJob: Job? = null

    init {
        player.setCaptions(prefs.captionsOn)
        player.onCatchupEnded = { catchupEnded() }
        player.onRecordingEnded = { recordingEnded() }
        player.onShiftEnded = { shiftGone("The recording stopped: back to live", "the recording's playlist ended") }
        player.onShiftTrimmed = { _messages.tryEmit("Paused too long: the oldest part of the recording is gone (it keeps ${maxShiftText()})") }
        player.onFatalError = { e ->
            // Time-shift: the server no longer has the recording (it ended, or restarted).
            if (_recPlaying.value != null) {
                if (player.playlistRefused(e) == 404) recordingGone() else scheduleRetry("a player error")
            } else if (_shifted.value && player.playlistRefused(e) == 404) shiftGone("The recording is gone: back to live", "the server didn't have the recording")
            else if (gameTry?.started != true || !nextGameChannel("a player error"))
                scheduleRetry(if (e.message == "stream ended") "the stream kept ending" else "a player error")
        }
        viewModelScope.launch {
            player.state.collect { st ->
                if (st.playing) retries = 0
                st.lastZapMs?.let { ms ->
                    if (_zapTimes.value.firstOrNull() != ms) _zapTimes.value = (listOf(ms) + _zapTimes.value).take(10)
                }
            }
        }
        player.onFirstFrame = {
            gameTry?.takeIf { it.started }?.let { gamePlayed(it) }
            mainShowsPicture()
        }
        api.onServerChanged = { backup -> viewModelScope.launch { serverChanged(backup) } }
        api.onCertificateChanged = { viewModelScope.launch { certificateChanged() } }
        when {
            Servers.findsItsOwn && prefs.serverUrl == null -> showSetup(null)
            prefs.token == null -> startPairing()
            else -> viewModelScope.launch { enterMain() }
        }
    }

    // ---- lifecycle -----------------------------------------------------------

    /** The app was opened by its own update, not by a person: wait for OK before playing. */
    var openedByUpdate = false

    /** Play [ch] because the app opened, unless it was an update that opened it: nobody may be
     *  there (the TV may even be off), so then only say so and wait for a button. */
    private fun playOnOpening(ch: Channel, listKey: String?, why: String) {
        if (!openedByUpdate) {
            tune(ch, listKey, countZap = false, why = why)
            return
        }
        openedByUpdate = false
        EventLog.add("Opened after an update: waiting for a button before playing")
        _current.value = ch
        _listKey.value = listKey ?: _index.value?.defaultListFor(ch)?.key
        _stopped.value = Stopped("House Tuner was updated")
    }

    fun onForeground() {
        foreground = true
        startIdleWatch()
        refreshUpdateAbility()
        foregroundAt = SystemClock.elapsedRealtime()
        if (_screen.value == Screen.Main) {
            (_current.value ?: startupChannel())?.let { playOnOpening(it, _listKey.value, why = "app opened") }
            startPolling()
        }
        if (_screen.value == Screen.Main) checkForUpdate()
        // Back from the "install unknown apps" switch: carry on if it's now allowed.
        if (installAfterPermission && updater.canInstall()) {
            installAfterPermission = false
            installUpdate()
        }
    }

    fun onBackground() {
        EventLog.add("App left the screen")
        foreground = false
        openedByUpdate = false // whoever opens it next wants to watch
        idleJob?.cancel()
        tvOff.stop()
        _idleWarning.value = null
        pollJob?.cancel()
        relocateJob?.cancel()
        watchingJob?.cancel()
        listenJob?.cancel()
        heartbeatJob?.cancel()
        retryJob?.cancel()
        tuneJob?.cancel()
        pauseJob?.cancel()
        leaveRecording()
        _ask.value = null
        player.stop()
        releaseLease()
        closeSecond()
        _shifted.value = false
        shiftLeaseId = null
    }

    override fun onCleared() {
        runCatching { connectivity?.unregisterNetworkCallback(networkCallback) }
        tvOff.stop()
        player.release()
        player2.release()
    }

    // ---- pairing and lineup ----------------------------------------------------

    // ---- choosing the server (apps built without a server address) -------------------


    /** The server in use, for the pairing screen. */
    val serverAddress: String get() = api.base

    /** The chosen server's certificate check code, for the pairing screen; null when the
     *  certificate is built into the app. */
    val checkCode: String? get() = if (Servers.findsItsOwn) Servers.checkCode(prefs) else null

    private fun startPairing() {
        pairJob?.cancel()
        pairJob = viewModelScope.launch { pairLoop() }
    }

    private fun showSetup(message: String?) {
        pairJob?.cancel()
        _screen.value = Screen.Setup(searching = false, found = emptyList(), message = message)
        findServers()
    }

    /** Look for servers on this TV's network. */
    fun findServers() {
        findJob?.cancel()
        val cur = _screen.value as? Screen.Setup ?: return
        _screen.value = cur.copy(searching = true)
        findJob = viewModelScope.launch {
            val found = finder.scan(Servers.portsToTry(prefs))
            val now = _screen.value as? Screen.Setup ?: return@launch
            _screen.value = now.copy(
                searching = false, found = found,
                message = if (found.isEmpty()) "No server found on this network. Type its address below." else now.message,
            )
        }
    }

    /** Someone typed the server's address. */
    fun connectTo(address: String) {
        val cur = _screen.value as? Screen.Setup ?: return
        val url = Servers.normalise(address)
        if (url == null) {
            _screen.value = cur.copy(message = "Type the server's address, for example 192.168.1.20")
            return
        }
        findJob?.cancel()
        _screen.value = cur.copy(searching = true, message = null)
        findJob = viewModelScope.launch {
            val found = finder.hello(url)
            if (found != null) chooseServer(found)
            else (_screen.value as? Screen.Setup)?.let {
                _screen.value = it.copy(searching = false, message = "No House Tuner server answered at ${url.removePrefix("https://")}. Check the address, and that the server is on." +
                    (finder.lastProblem?.let { " ($it)" } ?: ""))
            }
        }
    }

    /** Use [server] from now on, trusting the certificate it gave, and pair with it. */
    fun chooseServer(server: FoundServer) {
        findJob?.cancel()
        if (prefs.token != null && isThisTvsServer(server)) {
            moveTo(server, "chosen on the server list")
            return
        }
        if (prefs.token != null) clearPairedState()
        prefs.forgetServer()
        prefs.serverUrl = server.url
        prefs.serverCert = android.util.Base64.encodeToString(server.certDer, android.util.Base64.NO_WRAP)
        api.useMainServer()
        EventLog.add("Chose the server at ${server.url} (check code ${server.check})")
        startPairing()
    }

    /** True when [server] gives the certificate this TV trusts: its own server, perhaps at a
     *  new address. */
    fun isThisTvsServer(server: FoundServer): Boolean =
        Servers.pinnedCert(prefs)?.contentEquals(server.certDer) == true

    /** This TV's server answers at [server]'s address now: use it there, still paired. */
    private fun moveTo(server: FoundServer, why: String) {
        val old = prefs.serverUrl
        prefs.serverUrl = server.url
        api.useMainServer()
        EventLog.add("The server moved from $old to ${server.url} ($why)")
        _messages.tryEmit("Found the server at its new address")
        if (_screen.value != Screen.Main) _screen.value = Screen.Main
        retries = 0
        if (foreground) {
            startPolling()
            if (_current.value != null) retuneCurrent("the server moved")
        }
        viewModelScope.launch { refreshLineup() }
    }

    /** The server hasn't answered for a while: look for it on the network, by its certificate.
     *  Quietly; nothing changes if it isn't found. */
    private suspend fun findMovedServer() {
        val cert = Servers.pinnedCert(prefs) ?: return
        val current = prefs.serverUrl ?: return
        EventLog.add("The server hasn't answered for a minute: looking for it on the network")
        val found = finder.findMoved(cert, current, Servers.portsToTry(prefs))
        if (found == null) { EventLog.add("Didn't find the server at another address"); return }
        if (_screen.value == Screen.Main && api.unreachableForMs() > 0) moveTo(found, "found on the network")
    }

    /** From the "can't reach the server" message: the server list, to pick it (or another). */
    fun findServerAgain() {
        if (!Servers.findsItsOwn || prefs.token == null) return
        EventLog.add("Looking for the server (from the error screen)")
        retryJob?.cancel()
        // After the key that asked for it has been handled, not in the middle of it.
        viewModelScope.launch {
            delay(50)
            if (_screen.value != Screen.Main) return@launch
            _screen.value = Screen.Setup(searching = false, found = emptyList(), fromMain = true, message = null)
            findServers()
        }
    }

    /** Back from the server list opened by [findServerAgain]: carry on as before. */
    fun leaveSetup() {
        val cur = _screen.value as? Screen.Setup ?: return
        if (!cur.fromMain || prefs.token == null || prefs.serverUrl == null) return
        findJob?.cancel()
        _screen.value = Screen.Main
        retries = 0
        if (foreground && _current.value != null) retuneCurrent("back from the server list")
    }

    /** From the pairing screen: choose another server. */
    fun changeServer() {
        if (!Servers.findsItsOwn) return
        prefs.forgetServer()
        showSetup(null)
    }

    private fun certificateChanged() {
        if (!Servers.findsItsOwn || _screen.value is Screen.Setup) return
        EventLog.add("The server's certificate changed: choosing the server again")
        clearPairedState()
        prefs.forgetServer()
        showSetup("The server's certificate has changed, so this TV stopped using it. If the server was set up again, choose it again here.")
    }

    private suspend fun pairLoop() {
        _screen.value = Screen.Pairing(null, null)
        while (true) {
            try {
                val r = api.register()
                when (r.status) {
                    "approved" -> if (r.token != null) {
                        prefs.token = r.token
                        prefs.deviceName = r.name.orEmpty()
                        enterMain()
                        return
                    }
                    "pending" -> _screen.value = Screen.Pairing(r.pairingCode, null)
                    "revoked" -> _screen.value = Screen.Pairing(
                        null,
                        "This TV was revoked in the House Tuner admin page. Remove it from the Devices page there to pair it again.",
                    )
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                val code = (_screen.value as? Screen.Pairing)?.code
                _screen.value = Screen.Pairing(code, "Can't reach the House Tuner server. Retrying… (${e.message})")
            }
            delay(3_000)
        }
    }

    private suspend fun enterMain() {
        // Reading thousands of channels takes a second or so on a TV: in the background, so the
        // opening isn't held up (nor stutters, below).
        withContext(Dispatchers.Default) { cache.load()?.let { LineupIndex(it) } }?.let { _index.value = it }
        _screen.value = Screen.Main
        if (foreground && _index.value != null) startupChannel()?.let { playOnOpening(it, null, why = "start-up") }
        refreshLineup()
        if (foreground && _current.value == null) startupChannel()?.let { playOnOpening(it, null, why = "start-up") }
        if (foreground) startPolling()
        checkForUpdate()
    }

    private fun startupChannel(): Channel? {
        val idx = _index.value ?: return null
        return idx.channelsById[prefs.lastChannelId] ?: idx.lowestNumbered()
    }

    /** Night Mode's values if it's on for [channelId] (as the latest lineup says), else null. */
    private fun nightModeFor(channelId: Int) = _index.value?.let { idx ->
        idx.lineup.nightMode.takeIf { idx.channelsById[channelId]?.nightMode == true }
    }

    /** Fetching the lineup and sending a favourites change take turns, so a lineup from
     *  before a change never replaces one from after it. */
    private val lineupLock = Mutex()

    private suspend fun refreshLineup() = lineupLock.withLock { fetchLineup() }

    private suspend fun fetchLineup() {
        try {
            val (lineup, raw) = api.lineup()
            val fresh = withContext(Dispatchers.Default) {
                cache.save(raw)
                LineupIndex(lineup)
            }
            // With any favourites changed here that the server hasn't been told about yet.
            _index.value = unsentFavourites.fold(fresh.withWatching(_index.value?.watching.orEmpty())) { idx, c ->
                idx.withFavourite(c.groupId, c.channelId, c.on)
            }
            // Night Mode turned on or off (or retuned) for the channel playing: at once.
            _current.value?.let { cur ->
                if (leaseId == null) return@let
                val night = nightModeFor(cur.id)
                val wasOn = player.nightModeOn
                player.setNightMode(night)
                // Turned on or off from the admin page while this plays: the sound may drop
                // for a moment, so say why.
                if ((night != null) != wasOn) _messages.tryEmit(if (night != null) "Night Mode on" else "Night Mode off")
            }
            _second.value?.let { player2.setNightMode(nightModeFor(it.id)) }
            // Channels can appear after start-up (e.g. the first source was just added).
            if (foreground && _current.value == null && _recPlaying.value == null) startupChannel()?.let { playOnOpening(it, null, why = "first channels arrived") }
        } catch (e: ApiException) {
            if (e.code == 401) unpair() else _messages.tryEmit("Couldn't update the channel list (${e.message})")
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            if (_index.value == null) _messages.tryEmit("Can't reach the House Tuner server")
        }
    }

    /**
     * Send to TV: while the app is open, keep a request waiting on the server, so /watch can
     * send this TV a channel (with the phone's stream, whatever this TV's priority).
     */
    private fun startListening() {
        listenJob?.cancel()
        listenJob = viewModelScope.launch {
            while (true) {
                val cmd = try {
                    api.listen()
                } catch (e: CancellationException) {
                    throw e
                } catch (e: ApiException) {
                    delay(if (e.code == 404) 300_000 else 10_000) // 404: a server without Send to TV
                    null
                } catch (e: Exception) {
                    delay(3_000) // not answering: the other polls switch servers
                    null
                }
                if (cmd != null) playSent(cmd)
            }
        }
    }

    private fun playSent(cmd: RemoteCommand) {
        if (cmd.type != "play" || !foreground) return
        val ch = _index.value?.lineup?.channels?.firstOrNull { it.id == cmd.channelId }
        if (ch == null) {
            _messages.tryEmit("${cmd.from} sent a channel this TV doesn't have")
            return
        }
        EventLog.add("Sent here from ${cmd.from}: ${ch.name}")
        userActivity() // somebody is choosing what this TV plays
        _showVideo.tryEmit(Unit)
        tune(ch, null, takeoverLeaseId = cmd.takeoverLeaseId, why = "sent from ${cmd.from}")
        _messages.tryEmit("From ${cmd.from}")
    }

    /** Fetch what other devices are watching now, for the "On other TVs" group. */
    fun refreshWatching() {
        if (!foreground || _index.value == null) return
        viewModelScope.launch { updateWatching() }
    }

    private suspend fun updateWatching() {
        try {
            val w = api.watching()
            _index.value?.let { idx -> _index.value = idx.withWatching(w) }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            // Keep what we had; the next poll tries again.
        }
    }

    private fun startPolling() {
        startListening()
        relocateJob?.cancel()
        if (Servers.findsItsOwn) relocateJob = viewModelScope.launch {
            // The server moved to another address (a new computer, say): find it by its
            // certificate once it hasn't answered for a minute, then every 5 minutes.
            while (true) {
                delay(20_000)
                val now = SystemClock.elapsedRealtime()
                if (_screen.value == Screen.Main && api.unreachableForMs() >= 60_000 && now - lastRelocateAt >= 5 * 60_000) {
                    lastRelocateAt = now
                    findMovedServer()
                }
            }
        }
        watchingJob?.cancel()
        watchingJob = viewModelScope.launch {
            while (true) { updateWatching(); delay(15_000) }
        }
        pollJob?.cancel()
        pollJob = viewModelScope.launch {
            var first = true
            while (true) {
                // Check often while there's nothing to watch, so a new source shows up quickly.
                // The first check straight away: it says whether a second picture is offered.
                if (!first) delay(if (_index.value?.lineup?.channels.isNullOrEmpty()) 10_000 else 60_000)
                first = false
                runCatching { api.lineupVersion() }.onSuccess { v ->
                    _secondOffered.value = v.secondPicture
                    _recordingsOn.value = v.recordings
                    if (v.recordings) loadRecordings() else _recordings.value = null
                    if (v.version != _index.value?.lineup?.version) refreshLineup()
                    if (v.offerUpdate) checkForUpdate(offered = true)
                }
                if (SystemClock.elapsedRealtime() - lastUpdateCheck > 6 * 3_600_000L) checkForUpdate()
                // Nothing playing, so no heartbeat carries this TV's events.
                if (leaseId == null) runCatching { api.sendEvents() }
            }
        }
    }

    private fun unpair() {
        clearPairedState()
        startPairing()
    }

    private fun clearPairedState() {
        listenJob?.cancel()
        watchingJob?.cancel()
        prefs.token = null
        nowNext.clear()
        gridCache.clear()
        cache.clear()
        closeSecond()
        leaveRecording()
        _ask.value = null
        _recordings.value = null
        _recordingsOn.value = false
        player.stop()
        _current.value = null
        _index.value = null
    }

    // ---- tuning ----------------------------------------------------------------

    /**
     * Play [ch]. [listKey] is the list it was picked from (Up/Down then moves through that
     * list); null keeps the current list if it contains the channel.
     */
    // ---- search ----------------------------------------------------------------
    private val _recentSearches = MutableStateFlow(prefs.recentSearches)
    val recentSearches: StateFlow<List<String>> = _recentSearches.asStateFlow()

    fun rememberSearch(q: String) {
        val t = q.trim()
        if (t.length < 2) return
        _recentSearches.value = (listOf(t) + _recentSearches.value.filter { !it.equals(t, ignoreCase = true) }).take(10)
        prefs.recentSearches = _recentSearches.value
    }

    fun clearSearches() {
        _recentSearches.value = emptyList()
        prefs.recentSearches = emptyList()
    }

    /** Programmes matching [q], or null if the server couldn't be asked. */
    // ---- sports hub ----
    /** The games (null: the server couldn't be asked, or has no sports hub). */
    suspend fun sports(): io.github.kyle95wm.housetuner.data.SportsResponse? =
        runCatching { api.sports() }.onFailure { EventLog.add("Sports: couldn't load (${it.message})") }.getOrNull()

    suspend fun sportsGame(id: String): io.github.kyle95wm.housetuner.data.SportsGame? = runCatching { api.sportsGame(id) }.getOrNull()

    /** Live scores (null: the server couldn't be asked). */
    suspend fun sportsScores(): io.github.kyle95wm.housetuner.data.SportsScores? = runCatching { api.sportsScores() }.getOrNull()

    var scoresOn: Boolean
        get() = prefs.sportsScores
        set(v) { prefs.sportsScores = v }

    fun badgeUrl(name: String): String = api.badgeUrl(name)

    /** Follow or unfollow a team; false if the server couldn't be told. */
    suspend fun setFollowing(name: String, sport: String, team: io.github.kyle95wm.housetuner.data.SportsTeam?, on: Boolean): Boolean =
        runCatching {
            if (on) api.followTeam(name, sport) else team?.let { api.unfollowTeam(it.id) }
            showMessage(if (on) "Following $name: their games come first in Sports" else "No longer following ${team?.name ?: name}")
        }.isSuccess

    // A game started from Sports: if its channel doesn't play, the next one showing it now is
    // tried, and the server told, so the other TVs try that channel last for a while.
    private class GameTry(val game: io.github.kyle95wm.housetuner.data.SportsGame, val listKey: (Channel) -> String?) {
        val tried = mutableSetOf<Int>()
        var started = false // the player has the stream (not just asked the server)
    }
    private var gameTry: GameTry? = null
    private var gameTimer: Job? = null

    /** Watch [game] on [ch]; [listKey] gives the list for whichever channel ends up playing. */
    fun watchGame(game: io.github.kyle95wm.housetuner.data.SportsGame, ch: Channel, listKey: (Channel) -> String?) {
        endGameTry()
        gameTry = GameTry(game, listKey)
        tuneForGame(ch, "sports: ${game.title}")
    }

    private fun tuneForGame(ch: Channel, why: String) {
        val t = gameTry ?: return
        t.tried += ch.id
        t.started = false
        retries = 0
        tune(ch, t.listKey(ch), why = why, forGame = true)
        gameTimer?.cancel()
        gameTimer = viewModelScope.launch {
            delay(GAME_START_MS)
            if (gameTry === t && _current.value?.id == ch.id && !_serverUnreachable.value) nextGameChannel("no picture after ${GAME_START_MS / 1000} s")
        }
    }

    private fun endGameTry() {
        gameTimer?.cancel()
        gameTry = null
    }

    private fun gamePlayed(t: GameTry) {
        val id = _current.value?.id
        // It had been marked as not working: it is again.
        if (id != null && t.game.airings.any { it.channelId == id && it.down }) report(id, true)
        endGameTry()
    }

    private fun report(id: Int, working: Boolean) {
        viewModelScope.launch { runCatching { api.reportChannel(id, working) } }
    }

    /** The game's channel didn't start: on to the next one showing it now. False when
     *  there's none left to try (the caller then does what it always does). */
    private fun nextGameChannel(why: String): Boolean {
        val t = gameTry ?: return false
        val failed = _current.value ?: return false
        gameTimer?.cancel()
        report(failed.id, false)
        EventLog.add("Sports: ${failed.name} didn't start ($why)")
        val idx = _index.value
        val now = System.currentTimeMillis() / 1000
        val next = t.game.airings.firstNotNullOfOrNull { a ->
            idx?.channelsById?.get(a.channelId)?.takeIf { a.isOn(now) && a.channelId !in t.tried }
        }
        if (next == null) {
            // The ones the list left out (the TVs get the best 3): ask for the rest.
            if (t.game.more > 0 && t.tried.size >= t.game.airings.size) {
                viewModelScope.launch {
                    val full = sportsGame(t.game.id)
                    if (gameTry !== t) return@launch
                    if (full != null && full.airings.size > t.game.airings.size) {
                        gameTry = GameTry(full, t.listKey).also { it.tried += t.tried }
                        if (!nextGameChannel(why)) gaveUp(failed)
                    } else gaveUp(failed)
                }
                return true
            }
            if (t.tried.size <= 1) { endGameTry(); return false }
            gaveUp(failed)
            return true
        }
        _messages.tryEmit("${failed.name} isn't working: trying ${next.name}")
        viewModelScope.launch { tuneForGame(next, "sports: ${failed.name} didn't start") }
        return true
    }

    private fun gaveUp(failed: Channel) {
        endGameTry()
        stopPlayback("None of the channels showing this game are working right now", release = true)
        EventLog.add("Sports: none of the game's channels started (last: ${failed.name})")
    }

    /** "Remind me" on a game later on: the same reminders as the guide's. */
    fun toggleGameReminder(ch: Channel, a: io.github.kyle95wm.housetuner.data.SportsAiring, title: String) =
        toggleReminder(ch, Programme(a.start, a.stop, title))

    suspend fun searchProgrammes(q: String): List<io.github.kyle95wm.housetuner.data.SearchHit>? =
        runCatching { api.searchProgrammes(q).results }.getOrNull()

    /** Play a past programme on [ch] (catch-up), from [fromMs] into it. */
    fun playCatchup(ch: Channel, p: io.github.kyle95wm.housetuner.data.Programme, listKey: String? = null, fromMs: Long = 0) {
        catchupResumeMs = fromMs
        tune(ch, listKey, why = "catch-up of ${p.title}", catchup = Catchup(ch.id, p.start, p.stop, p.title))
    }

    // ---- playback controls (HUD) -------------------------------------------------
    private val _livePaused = MutableStateFlow(false)
    /** A live channel paused from the HUD (resumes through catch-up where it can). */
    val livePaused: StateFlow<Boolean> = _livePaused.asStateFlow()
    private var livePausedAtS = 0L
    private val LIVE_LAG_S = 8L // live plays a few seconds behind the provider's clock

    private fun programmeAt(ch: Channel, atS: Long): io.github.kyle95wm.housetuner.data.Programme? =
        nowNext.data.value[ch.id]?.lastOrNull { it.start <= atS } ?: nowNext.data.value[ch.id]?.firstOrNull()

    /** The guide's title for what was on [ch] at [atS], if the guide still has it. */
    fun programmeTitleAt(ch: Channel, atS: Long): String? =
        nowNext.data.value[ch.id]?.lastOrNull { it.start <= atS }?.takeIf { it.stop > atS }?.title

    /** Skip by [deltaMs]: within catch-up or the recording of a pause; on live, back means catch-up from that moment. */
    fun skip(deltaMs: Long) {
        if (_recPlaying.value != null) { skipInRecording(deltaMs); return }
        if (_shifted.value) { skipInShift(deltaMs); return }
        val cu = _catchup.value
        if (cu != null) {
            val ch = _current.value
            val to = player.positionMs + deltaMs
            // Before what was asked for (a rewind from live starts mid-programme): ask for earlier.
            if (to < 0 && ch != null && cu.start > cu.programmeStart) {
                rewindLiveTo(ch, maxOf(cu.programmeStart, cu.start + to / 1000))
            } else {
                player.seekBy(deltaMs)
            }
            return
        }
        if (deltaMs >= 0) return // already live
        val ch = _current.value ?: return
        rewindLiveTo(ch, ServerClock.nowS() - LIVE_LAG_S + deltaMs / 1000)
    }

    private fun rewindLiveTo(ch: Channel, atS: Long) {
        if (ch.catchupDays <= 0) { _messages.tryEmit("${ch.name} doesn't keep past programmes, so it can't rewind"); return }
        val p = programmeAt(ch, atS) ?: run { _messages.tryEmit("No guide for ${ch.name}, so it can't rewind"); return }
        // Ask the provider for that very minute: seeking deep into a file over the VPN is slow.
        val from = maxOf(p.start, atS - Math.floorMod(atS, 60L))
        catchupResumeMs = ((atS - from) * 1000).coerceAtLeast(0)
        tune(ch, _listKey.value, why = "rewind to ${clock(atS)}", catchup = Catchup(ch.id, from, p.stop, p.title, programmeStart = p.start))
    }

    fun togglePause() {
        // Catch-up and the recording of a pause are files: they just pause (the server keeps
        // recording meanwhile).
        if (_catchup.value != null || _shifted.value || _recPlaying.value != null) { player.togglePause(); return }
        val ch = _current.value ?: return
        val now = ServerClock.nowS()
        if (!_livePaused.value) {
            player.setPaused(true)
            livePausedAtS = now
            _livePaused.value = true
            startRecording()
            return
        }
        _livePaused.value = false
        // The server is still being asked to record: give it a moment, so a quick pause
        // resumes from the recording too.
        val asking = pauseJob?.takeIf { it.isActive }
        if (asking != null) {
            val id = leaseId
            viewModelScope.launch {
                withTimeoutOrNull(3_000) { asking.join() }
                if (leaseId == id && _current.value?.id == ch.id && !_livePaused.value && !_shifted.value && _catchup.value == null) resumeFromPause(ch)
            }
            return
        }
        resumeFromPause(ch)
    }

    private fun resumeFromPause(ch: Channel) {
        val now = ServerClock.nowS()
        val canCatchup = ch.catchupDays > 0 && programmeAt(ch, livePausedAtS) != null
        val id = leaseId
        val url = shiftUrl
        if (id != null && id == shiftLeaseId && url != null) {
            // The stream was restarted while paused (a retry, a server restart): the recording
            // began then, not at the pause. Catch-up has the moment it paused, so use that.
            val lateS = recordingFromMs / 1000 - livePausedAtS
            if (lateS > 10 && canCatchup) {
                rewindLiveTo(ch, livePausedAtS - LIVE_LAG_S)
                return
            }
            // From the start of the recording. The server's start time is only used to tell
            // whether that start has since been dropped (paused longer than it keeps).
            startShift(ch, url, recordingStartedAtMs, fromStart = true)
            if (lateS > 10) _messages.tryEmit("Playing from ${clock(recordingFromMs / 1000)}: the stream restarted while paused")
            return
        }
        // Not recorded (an older server, direct mode, or it couldn't): a live stream can't
        // wait, so pick up where it paused through catch-up, else rejoin live.
        if (now - livePausedAtS > 5 && canCatchup) {
            rewindLiveTo(ch, livePausedAtS - LIVE_LAG_S)
        } else {
            tune(ch, _listKey.value, countZap = false, why = "resumed after a pause")
        }
    }

    // ---- time-shift: resume a paused live channel from the server's recording of it -----

    private val _shifted = MutableStateFlow(false)
    /** Playing the server's recording of this channel, from where it was paused: behind live. */
    val shifted: StateFlow<Boolean> = _shifted.asStateFlow()
    /** The lease the server is recording a pause for (null: none). Same lease, same recording. */
    private var shiftLeaseId: String? = null
    /** When that recording began (server clock, ms): the pause moment, unless restarted since. */
    private var recordingFromMs = 0L
    /** The same, as the server said (null: an estimate from this TV's clock, not to seek by). */
    private var recordingStartedAtMs: Long? = null
    private var recordingMaxS = 0
    /** The current lease's recording playlist, if it's a stream the server could record. */
    private var shiftUrl: String? = null
    private var pauseJob: Job? = null

    /** Paused live: ask the server to record the channel from now, so play carries on from here. */
    private fun startRecording() {
        val id = leaseId ?: return
        if (shiftUrl == null || shiftLeaseId == id) return
        pauseJob?.cancel()
        pauseJob = viewModelScope.launch {
            val r = try {
                api.pause(id)
            } catch (e: CancellationException) {
                throw e
            } catch (e: ApiException) {
                if (e.code == 401) unpair()
                EventLog.add("Pause: couldn't ask the server to record (${e.message})")
                return@launch
            } catch (e: Exception) {
                EventLog.add("Pause: couldn't ask the server to record (${e.javaClass.simpleName})")
                return@launch
            }
            if (leaseId != id) return@launch // the stream changed meanwhile
            if (r.recording) {
                shiftLeaseId = id
                recordingStartedAtMs = r.startedAtMs
                recordingFromMs = r.startedAtMs ?: (ServerClock.nowS() * 1000)
                recordingMaxS = r.maxS
                EventLog.add("Pause: the server is recording ${_current.value?.name} (keeps up to ${r.maxS / 60} min)")
            } else {
                EventLog.add("Pause: the server can't record it (${r.why}): resuming the old way")
            }
        }
    }

    private fun startShift(ch: Channel, url: String, atMs: Long?, fromPositionMs: Long = 0, paused: Boolean = false, fromStart: Boolean = false) {
        _shifted.value = true
        EventLog.add("Time-shift: ${ch.name} from ${if (fromStart) "the pause" else atMs?.let { clock(it / 1000) } ?: "${fromPositionMs / 1000} s in"}")
        player.playShift(url, atMs, fromPositionMs, night = nightModeFor(ch.id), fromStart = fromStart)
        if (paused) player.setPaused(true)
    }

    /** Left/Right in the recording: within what's recorded; ahead past the end is live. */
    private fun skipInShift(deltaMs: Long) {
        val pos = player.shiftPosition() ?: return
        val to = pos.positionMs + deltaMs
        when {
            deltaMs > 0 && to >= pos.durationMs - 3_000 -> { _messages.tryEmit("Caught up: back to live"); backToLive() }
            to < 0 && pos.positionMs < 1_000 -> _messages.tryEmit(
                pos.startMs?.let { "The recording starts at ${clock(it / 1000)}" } ?: "That's the start of the recording"
            )
            else -> player.seekBy(deltaMs)
        }
    }

    /** The recording can't carry on (ended, gone from the server): back to live, saying why. */
    private fun shiftGone(message: String, why: String) {
        if (!_shifted.value) return
        val ch = _current.value ?: return
        _messages.tryEmit(message)
        tune(ch, _listKey.value, countZap = false, why = "time-shift over: $why")
    }

    /** Reopen the recording where it was playing (after a player error or a network drop). */
    private fun reopenShift(why: String): Boolean {
        val ch = _current.value ?: return false
        val url = shiftUrl ?: return false
        if (leaseId == null || leaseId != shiftLeaseId) return false
        val at = player.shiftPosition()
        EventLog.add("Reopening the recording: $why")
        startShift(ch, url, at?.atMs, at?.positionMs ?: 0, paused = player.paused)
        return true
    }

    private fun maxShiftText(): String = when {
        recordingMaxS <= 0 -> "a few hours"
        recordingMaxS % 3600 == 0 -> "${recordingMaxS / 3600} h"
        else -> "${recordingMaxS / 60} min"
    }

    /** The recording playlist of the lease in [r], or null if the server can't record it. */
    private fun shiftUrlFor(r: io.github.kyle95wm.housetuner.data.TuneResponse, catchup: Catchup?): String? {
        val id = r.leaseId ?: return null
        // Only live through our server: catch-up and direct mode aren't recorded.
        if (!r.proxied || r.catchup || catchup != null) return null
        // Same server and address as the stream itself.
        val marker = "/api/v1/streams/$id/"
        val at = r.url.indexOf(marker)
        val base = if (at >= 0) r.url.substring(0, at + marker.length) else api.base + marker
        return base + "shift/index.m3u8"
    }

    /**
     * The catch-up file ran out. A finished programme: back to live. One still on air: the
     * provider's file only reached the moment it was asked for, so while this TV is well
     * behind live, ask for the next part from here; close to live, just go live.
     */
    private fun catchupEnded() {
        val cu = _catchup.value ?: return
        val ch = _current.value ?: return
        val now = ServerClock.nowS()
        val at = cu.start + player.positionMs / 1000
        when {
            at >= cu.stop - 5 -> { _messages.tryEmit("End of ${cu.title}: back to live"); backToLive() }
            now - at > 45 -> {
                val from = at - Math.floorMod(at, 60L)
                catchupResumeMs = (at - from) * 1000
                tune(ch, _listKey.value, countZap = false, why = "catch-up continues",
                    catchup = cu.copy(start = from))
            }
            else -> { _messages.tryEmit("Caught up: back to live"); backToLive() }
        }
    }

    /** Leave catch-up, a recording or the recording of a pause: back to the channel live. */
    fun backToLive() {
        val ch = _current.value ?: run { if (_recPlaying.value != null) { leaveRecording(); player.stop() }; return }
        tune(ch, _listKey.value, why = "back to live")
    }

    fun tune(
        ch: Channel,
        listKey: String?,
        countZap: Boolean = true,
        takeoverLeaseId: String? = null,
        why: String = "channel change",
        catchup: Catchup? = null,
        keepPause: Boolean = false,
        forGame: Boolean = false,
        handingOver: Boolean = false,
    ) {
        // Another channel picked while the second picture was covering this one.
        if (!handingOver) endHandover()
        if (countZap && !forGame) endGameTry() // picked something else
        // Catch-up is one picture: Left and Right skip through it.
        if (catchup != null) closeSecond()
        val idx = _index.value
        // "On other TVs" changes as people come and go: Up/Down use the channel's usual list.
        val key = listKey?.takeIf { it != WATCHING_KEY }
            ?: _listKey.value?.takeIf { it != WATCHING_KEY }?.takeIf { k -> idx?.listsByKey?.get(k)?.channels?.any { it.id == ch.id } == true }
            ?: idx?.defaultListFor(ch)?.key
        // Remember what was playing: if the provider is full, the TV stays on it.
        val before = _current.value
        val beforeKey = _listKey.value
        val beforePrevious = previousChannelId
        val beforeCatchup = _catchup.value
        val beforeLivePaused = _livePaused.value
        val beforeShifted = _shifted.value
        val beforeRecording = _recPlaying.value
        leaveRecording()
        stoppedRecording = null
        // Paused stays paused across a quiet re-tune (a retry, a lost slot): live or catch-up.
        val pause = keepPause && (_livePaused.value || (_catchup.value != null && player.paused))
        _listKey.value = key
        prefs.lastListKey = key
        before?.let { if (it.id != ch.id) previousChannelId = it.id }
        _current.value = ch
        _catchup.value = catchup
        _livePaused.value = pause && catchup == null
        // A new stream is live (or catch-up): the server ends the old lease and its recording.
        _shifted.value = false
        if (catchup == null) catchupResumeMs = 0
        _tuneError.value = null
        _serverUnreachable.value = false
        _stopped.value = null
        _takeover.value = null
        retryJob?.cancel()
        if (countZap) retries = 0
        if (!foreground) return
        EventLog.add("Tuning ${ch.name}: $why")

        // The old stream is still playing (the player wasn't touched), so put back everything
        // about it: its list, catch-up (resuming where it is now) and live pause.
        fun stayOnPrevious() {
            _current.value = before
            _listKey.value = beforeKey
            prefs.lastListKey = beforeKey
            previousChannelId = beforePrevious
            _catchup.value = beforeCatchup
            catchupResumeMs = if (beforeCatchup != null) player.positionMs.coerceAtLeast(0) else 0
            _livePaused.value = beforeLivePaused
            // The recording still plays where it was, on the old lease (which the server kept).
            _shifted.value = beforeShifted
            _recPlaying.value = beforeRecording
            if (beforeRecording != null) keepPlaces()
            player.showPlayingAudio()
        }

        player.markZapStart()
        tuneJob?.cancel()
        tuneJob = viewModelScope.launch {
            try {
                val r = api.tune(ch.id, takeoverLeaseId, catchup)
                leaseId = r.leaseId
                // A new lease: the old one's recording is gone with it.
                if (r.leaseId == null || r.leaseId != shiftLeaseId) {
                    shiftLeaseId = null
                    pauseJob?.cancel()
                }
                shiftUrl = shiftUrlFor(r, catchup)
                prefs.lastChannelId = ch.id
                _recent.value = (listOf(ch.id) + _recent.value.filter { it != ch.id }).take(11)
                prefs.recentChannels = _recent.value
                if (forGame) gameTry?.started = true
                player.play(r.url, r.userAgent, r.proxied, catchup = catchup != null, night = nightModeFor(ch.id))
                if (catchup != null && catchupResumeMs > 0) player.seekTo(catchupResumeMs)
                if (pause) player.setPaused(true)
                r.leaseId?.let { startHeartbeat(it, r.heartbeatS) }
                // Still paused on a new stream (a retry, a lost slot): record from now, so
                // play doesn't jump to live.
                if (pause && catchup == null) startRecording()
                r.tookOver?.let { _messages.tryEmit("Took over $it's stream") }
                r.fallback?.let {
                    val why = if (it.why == "down") "isn't working" else "was full"
                    _messages.tryEmit("${it.fromSource} $why: playing from ${it.source}")
                    EventLog.add("Fallback: ${it.fromSource} ${it.why}, playing ${it.channel} from ${it.source}")
                }
            } catch (e: ApiException) {
                EventLog.add("Tune failed: ${e.message}")
                when {
                    e.code == 401 -> unpair()
                    e.code == 409 && e.reason == "full" -> {
                        stayOnPrevious()
                        val full = api.fullDetail(e)
                        if (full != null) _takeover.value = TakeoverPrompt(ch, key, full)
                        else _tuneError.value = "Every stream is in use"
                    }
                    e.code == 403 && e.reason == "lower_priority" -> {
                        stayOnPrevious()
                        val who = e.detail?.get("device")?.jsonPrimitive?.content ?: "That TV"
                        _messages.tryEmit("$who has priority over this TV")
                    }
                    e.code == 404 || e.code >= 500 && e.reason != "standby" && gameTry != null -> {
                        if (!nextGameChannel("the server said ${e.code}")) {
                            if (e.code == 404) _tuneError.value = "${ch.name} is no longer available"
                            else {
                                _tuneError.value = "Can't start ${ch.name}: ${e.message}"
                                scheduleRetry("the server said ${e.code}")
                            }
                        }
                    }
                    else -> {
                        _tuneError.value = "Can't start ${ch.name}: ${e.message}"
                        // A server-side hiccup (restarting, provider not answering): try again.
                        if (e.code >= 500) scheduleRetry("the server said ${e.code}")
                    }
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _tuneError.value = "Can't reach the House Tuner server"
                _serverUnreachable.value = true
                EventLog.add("Tune failed: can't reach the server (${e.javaClass.simpleName})")
                scheduleRetry("couldn't reach the server")
            }
        }
    }

    // ---- main and backup server ------------------------------------------------

    private var mainServerJob: Job? = null

    /** The app moved to the backup server (main one unreachable), or back to the main one. */
    private fun serverChanged(backup: Boolean) {
        if (backup) {
            _messages.tryEmit("The main server isn't answering: using the backup")
            // Move back as soon as the main server answers again.
            mainServerJob?.cancel()
            mainServerJob = viewModelScope.launch {
                while (api.onBackup) {
                    delay(20_000)
                    if (api.mainServerUp()) api.useMainServer()
                }
            }
        } else {
            mainServerJob?.cancel()
            _messages.tryEmit("Back on the main server")
            // Live TV moves back too, so the backup is free again (catch-up finishes where it is).
            val ch = _current.value
            // Not a paused or time-shifted channel either: its recording is on the backup.
            val recording = _shifted.value || (_livePaused.value && shiftLeaseId != null && shiftLeaseId == leaseId)
            if (ch != null && leaseId != null && _catchup.value == null && _stopped.value == null && !recording) {
                leaseId = null
                tune(ch, _listKey.value, countZap = false, why = "main server is back")
            }
        }
    }

    // ---- stream slots ----------------------------------------------------------

    private fun startHeartbeat(id: String, everyS: Int) {
        heartbeatJob?.cancel()
        if (everyS <= 0) return
        heartbeatJob = viewModelScope.launch {
            while (true) {
                delay(everyS * 1_000L)
                if (leaseId != id) return@launch
                try {
                    if (api.heartbeat(id).offerUpdate) checkForUpdate(offered = true)
                } catch (e: ApiException) {
                    // A tune finished while this was in flight: the answer is about a stream
                    // this TV already left.
                    if (leaseId != id) return@launch
                    if (e.code == 410 && e.reason == "replaced") {
                        // The server ended it because this TV got a new one: that tune may
                        // still be on its way, so leave it be. None on its way: the new one was
                        // a tune this TV gave up on (the server granted it anyway), so this
                        // stream plays with no slot. Get one again, quietly.
                        if (tuneJob?.isActive == true) return@launch
                        leaseId = null
                        retuneCurrent("stream replaced by an abandoned tune")
                        return@launch
                    }
                    when (e.code) {
                        401 -> { unpair(); return@launch }
                        // Ended on the server: taken over, stopped from the admin page, or expired.
                        410 -> { onLeaseEnded(e); return@launch }
                        // The server doesn't know the lease (it restarted): get a new one quietly.
                        404 -> { leaseId = null; retuneCurrent("server didn't know the stream (restarted?)"); return@launch }
                    }
                } catch (e: CancellationException) {
                    throw e
                } catch (_: Exception) {
                    // Server unreachable: the stream itself may be fine, so keep playing and retry.
                    EventLog.add("Heartbeat didn't reach the server")
                }
            }
        }
    }

    private fun onLeaseEnded(e: ApiException) {
        val by = e.detail?.get("by")?.jsonPrimitive?.content.orEmpty()
        val note = e.detail?.get("message")?.jsonPrimitive?.content?.takeIf { it.isNotBlank() }
        EventLog.add("Stream ended by the server: ${e.reason}${if (by.isNotBlank()) " by $by" else ""}")
        if (e.reason == "expired") {
            // We lost touch with the server for a while; ask again (the slot may still be free).
            leaseId = null
            retuneCurrent("stream expired (lost touch with the server)")
            return
        }
        stopPlayback(
            when (e.reason) {
                "taken_over" -> "${by.ifBlank { "Another TV" }} took over this stream"
                "stopped" -> "Stopped from ${by.ifBlank { "the admin page" }}"
                else -> "Playback stopped"
            },
            release = false,
            note = note,
        )
    }

    private fun stopPlayback(reason: String, release: Boolean, note: String? = null) {
        tuneJob?.cancel()
        retryJob?.cancel()
        heartbeatJob?.cancel()
        pauseJob?.cancel()
        stoppedRecording = _recPlaying.value
        leaveRecording()
        player.stop()
        if (release) releaseLease() else leaseId = null
        _shifted.value = false
        shiftLeaseId = null
        _stopped.value = Stopped(reason, note)
        if (autoInstallWaiting) checkForUpdate()
    }

    /** OK on the "stopped" screen: watch the same channel again. */
    fun resume() {
        stoppedRecording?.let { playRecording(it); return }
        _current.value?.let { tune(it, _listKey.value, why = "OK on the stopped screen") }
    }

    fun takeOver(holderLeaseId: String) {
        val p = _takeover.value ?: return
        _messages.tryEmit("Taking over the stream…")
        tune(p.channel, p.listKey, takeoverLeaseId = holderLeaseId, why = "taking over a stream")
    }


    fun cancelTakeover() {
        val p = _takeover.value ?: return
        _takeover.value = null
        if (leaseId == null && _recPlaying.value == null) _stopped.value = Stopped("Every ${p.full.source} stream is in use")
    }

    // ---- nobody watching? ------------------------------------------------------------
    // A box can stay awake after its TV is turned off, and would play to nobody for ever. With
    // no button pressed for IDLE_STOP_MS it stops, after a warning any button answers. Where the
    // TV lets the box know it went off (see TvOff), it stops a few minutes after that instead.

    /** Seconds until this TV stops by itself, while the warning is up; null otherwise. */
    private val _idleWarning = MutableStateFlow<Int?>(null)
    val idleWarning: StateFlow<Int?> = _idleWarning.asStateFlow()
    private var lastActivity = SystemClock.elapsedRealtime()
    private var idleJob: Job? = null
    val tvOff = TvOff(app, viewModelScope)

    /** How long without a button press before it stops. Shorter only to try it (MainActivity). */
    var idleStopMs = IDLE_STOP_MS

    /** Somebody pressed a button, or sent something here. Takes the warning away. */
    fun userActivity() {
        lastActivity = SystemClock.elapsedRealtime()
        tvOff.somebodyThere()
        if (_idleWarning.value != null) {
            _idleWarning.value = null
            EventLog.add("Still watching")
        }
    }

    private fun startIdleWatch() {
        idleJob?.cancel()
        lastActivity = SystemClock.elapsedRealtime()
        tvOff.start()
        idleJob = viewModelScope.launch {
            while (true) {
                val playing = _screen.value == Screen.Main && _current.value != null && _stopped.value == null
                val left = lastActivity + idleStopMs - SystemClock.elapsedRealtime()
                when {
                    !playing -> { _idleWarning.value = null; delay(5_000) }
                    tvOff.isOff() -> stopIdle("Stopped: the TV is off", "Stopped because the TV seemed to be off")
                    left <= 0 -> stopIdle(
                        "Stopped: nobody pressed a button",
                        "Stopped because no button was pressed for ${IDLE_STOP_MS / 3_600_000} hours",
                    )
                    left <= IDLE_WARNING_MS -> {
                        if (_idleWarning.value == null) EventLog.add("No button pressed for a long time: asking if anyone's watching")
                        _idleWarning.value = ((left + 999) / 1_000).toInt()
                        delay(250)
                    }
                    else -> delay(minOf(left - IDLE_WARNING_MS, 5_000))
                }
            }
        }
    }

    private fun stopIdle(event: String, reason: String) {
        _idleWarning.value = null
        EventLog.add(event)
        _takeover.value = null
        closeSecond()
        _showVideo.tryEmit(Unit) // close the guide or a menu left open, so the reason shows
        stopPlayback(reason, release = true)
    }

    // ---- the second picture (multi view) -------------------------------------------
    // A live channel beside the main one, on a stream of its own (a free one only: it never
    // takes over another TV's). One picture plays its sound; Left and Right move it, and
    // Up/Down change the channel of the picture with the sound.

    private val _second = MutableStateFlow<Channel?>(null)
    val second: StateFlow<Channel?> = _second
    private val _soundRight = MutableStateFlow(false)
    /** The second picture (on the right) has the sound. */
    val soundRight: StateFlow<Boolean> = _soundRight
    private var secondLeaseId: String? = null
    /** The channel list the second picture was picked from: its Up/Down go through it, and
     *  so does the main picture's once the second one is made full size. */
    private var secondListKey: String? = null
    private val _secondBig = MutableStateFlow(false)
    /** Large and small instead of side by side: the picture with the sound is the large one. */
    val secondBig: StateFlow<Boolean> = _secondBig

    fun toggleSecondBig() {
        if (_second.value != null) _secondBig.value = !_secondBig.value
    }
    private var secondJob: Job? = null
    private var secondBeatJob: Job? = null

    init {
        player2.onFatalError = { message ->
            _second.value?.let { EventLog.add("Second picture stopped: ${it.name}") }
            _messages.tryEmit("Second picture: $message")
            closeSecond()
        }
    }

    fun tuneSecond(ch: Channel, listKey: String? = secondListKey) {
        if (!foreground) return
        secondListKey = listKey
        val wasOpen = _second.value != null
        _second.value = ch
        if (!wasOpen) setSoundRight(false)
        EventLog.add("Second picture: tuning ${ch.name}")
        secondJob?.cancel()
        secondBeatJob?.cancel()
        secondJob = viewModelScope.launch {
            try {
                val r = api.tune(ch.id, second = true)
                if (_second.value != ch) { r.leaseId?.let { id -> launch { runCatching { api.release(id) } } }; return@launch }
                secondLeaseId = r.leaseId
                player2.play(r.url, r.userAgent, r.proxied, night = nightModeFor(ch.id))
                r.leaseId?.let { startSecondHeartbeat(it, r.heartbeatS) }
                r.fallback?.let {
                    val why = if (it.why == "down") "isn't working" else "was full"
                    _messages.tryEmit("Second picture: ${it.fromSource} $why, playing from ${it.source}")
                }
            } catch (e: ApiException) {
                EventLog.add("Second picture: tune failed: ${e.message}")
                _messages.tryEmit(
                    when {
                        e.code == 409 -> "Every ${api.fullDetail(e)?.source ?: "provider"} stream is in use, so there isn't one for a second picture"
                        e.code == 404 -> "${ch.name} is no longer available"
                        else -> "Can't start ${ch.name}: ${e.message}"
                    }
                )
                closeSecond()
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                _messages.tryEmit("Can't reach the House Tuner server")
                closeSecond()
            }
        }
    }

    private fun startSecondHeartbeat(id: String, everyS: Int) {
        secondBeatJob?.cancel()
        if (everyS <= 0) return
        secondBeatJob = viewModelScope.launch {
            while (true) {
                delay(everyS * 1_000L)
                if (secondLeaseId != id) return@launch
                try {
                    api.heartbeat(id)
                } catch (e: ApiException) {
                    if (secondLeaseId != id) return@launch
                    when (e.code) {
                        404 -> { secondLeaseId = null; _second.value?.let { tuneSecond(it) }; return@launch }
                        410 -> {
                            val by = e.detail?.get("by")?.jsonPrimitive?.content.orEmpty()
                            secondLeaseId = null
                            _messages.tryEmit(
                                when (e.reason) {
                                    "taken_over" -> "${by.ifBlank { "Another TV" }} took over the second picture's stream"
                                    "stopped" -> "The second picture was stopped from ${by.ifBlank { "the admin page" }}"
                                    "expired" -> { _second.value?.let { tuneSecond(it) }; return@launch }
                                    else -> "The second picture stopped"
                                }
                            )
                            closeSecond()
                            return@launch
                        }
                    }
                } catch (e: CancellationException) {
                    throw e
                } catch (_: Exception) {
                    // The server didn't answer: keep playing, and try again.
                }
            }
        }
    }

    /** Back to one picture. [keepRight]: the second picture's channel becomes the main one. */
    fun closeSecond(keepRight: Boolean = false) {
        val ch = _second.value
        _secondBig.value = false
        if (keepRight && ch != null && foreground) { handOver(ch); return }
        endHandover()
        secondJob?.cancel()
        secondBeatJob?.cancel()
        secondLeaseId?.let { id -> viewModelScope.launch { runCatching { api.release(id) } } }
        secondLeaseId = null
        player2.stop()
        _second.value = null
        setSoundRight(false)
        if (keepRight && ch != null) tune(ch, secondListKey ?: _listKey.value, why = "second picture made full size")
    }

    // Back with the sound on the right: that picture becomes the only one without starting
    // again. It stays on screen, full size and with its sound, while the main player starts
    // the same channel behind it; once that shows a picture, the second one goes.
    private var handoverJob: Job? = null
    private var handoverTuned = false

    private fun handOver(ch: Channel) {
        EventLog.add("Second picture: making ${ch.name} the only picture")
        _handover.value = true
        handoverTuned = false
        seenFirstFrame = false
        _second.value = null
        _soundRight.value = false
        player.setSound(false)
        player2.setSound(true)
        tune(ch, secondListKey ?: _listKey.value, why = "second picture made full size", handingOver = true)
        val job = tuneJob
        handoverJob?.cancel()
        handoverJob = viewModelScope.launch {
            job?.join()
            // It didn't start (an error, or another channel picked meanwhile): stop covering it.
            if (tuneJob !== job || _tuneError.value != null || leaseId == null) { endHandover(); return@launch }
            handoverTuned = true
            // Never cover the main picture for long, even if it never settles.
            withTimeoutOrNull(20_000) {
                // Its first frame isn't enough: it often stalls just after, as it jumps to
                // where live is. Wait until it has played smoothly for a moment.
                var smoothFor = 0
                while (smoothFor < 1_500) {
                    val st = player.state.value
                    smoothFor = if (seenFirstFrame && st.playing && !st.buffering) smoothFor + 100 else 0
                    delay(100)
                }
            }
            endHandover()
        }
    }

    /** The main picture showed its first frame. */
    private var seenFirstFrame = false

    private fun mainShowsPicture() {
        if (_handover.value && handoverTuned) seenFirstFrame = true
    }

    private fun endHandover() {
        if (!_handover.value) return
        _handover.value = false
        handoverJob?.cancel()
        secondJob?.cancel()
        secondBeatJob?.cancel()
        secondLeaseId?.let { id -> viewModelScope.launch { runCatching { api.release(id) } } }
        secondLeaseId = null
        player2.stop()
        player2.setSound(false)
        player.setSound(true)
    }

    fun setSoundRight(right: Boolean) {
        val r = right && _second.value != null
        _soundRight.value = r
        player.setSound(!r)
        player2.setSound(r)
    }

    /** Up/Down with two pictures: the channel of the one with the sound. */
    fun zapSecond(delta: Int) {
        val idx = _index.value ?: return
        val cur = _second.value ?: return
        val list = (secondListKey ?: _listKey.value)?.let { idx.listsByKey[it] }?.takeIf { it.channels.isNotEmpty() }
            ?: idx.defaultListFor(cur) ?: return
        if (list.channels.isEmpty()) return
        val i = list.channels.indexOfFirst { it.id == cur.id }
        val next = if (i < 0) list.channels.first() else list.channels[(i + delta).mod(list.channels.size)]
        if (next.id != cur.id) tuneSecond(next)
    }

    // ---- app updates -------------------------------------------------------------

    /** [offered]: the admin pushed it, so show the dialog even if "Later" was pressed. */
    /** What this TV can do about updates, for the server's Devices page (sent with every call). */
    private fun refreshUpdateAbility() {
        viewModelScope.launch(kotlinx.coroutines.Dispatchers.IO) {
            runCatching { UpdateAbility.check(getApplication(), shizuku, updater) }
        }
    }

    private fun checkForUpdate(offered: Boolean = false) {
        if (offered) offeredThisLaunch = false
        refreshUpdateAbility()
        lastUpdateCheck = SystemClock.elapsedRealtime()
        viewModelScope.launch {
            val r = runCatching { api.latestRelease() }.getOrNull() ?: return@launch
            if (!updater.isNewer(r)) return@launch
            if (_update.value !is UpdateState.Downloading && _update.value !is UpdateState.Installing) {
                _update.value = UpdateState.Available(r)
            }
            // Silent where possible: Shizuku (Android 11 Shield), or Android 12+ updating itself.
            if (r.autoInstall && (shizuku.granted() || updater.canUpdateSilently())) {
                // Hands-off TV: install by itself, but never in the middle of a show.
                if (quietMoment()) {
                    autoInstallWaiting = false
                    EventLog.add("Installing ${r.versionName} automatically")
                    installUpdate()
                } else if (!autoInstallWaiting) {
                    autoInstallWaiting = true
                    EventLog.add("Update ${r.versionName} will install when playback stops")
                }
                return@launch
            }
            if (!offeredThisLaunch) {
                offeredThisLaunch = true
                _updateDialog.value = true
            }
        }
    }

    /** Nothing is being watched: the stopped screen, or the first minute after the app opened. */
    private fun quietMoment(): Boolean =
        _stopped.value != null || _current.value == null || SystemClock.elapsedRealtime() - foregroundAt < 60_000

    fun showUpdateDialog() { _updateDialog.value = true }

    fun dismissUpdate() {
        if (_update.value is UpdateState.Downloading || _update.value is UpdateState.Installing) return
        _updateDialog.value = false
    }

    fun installUpdate() {
        val r = when (val u = _update.value) {
            is UpdateState.Available -> u.release
            is UpdateState.Failed -> u.release
            else -> return
        }
        _updateDialog.value = true
        Updater.installError.value = null
        prefs.reopenAfterUpdate = true // started here, so come back here afterwards
        viewModelScope.launch {
            // Shizuku (if the TV runs it) installs silently and needs no "install unknown apps".
            val viaShizuku = shizuku.ensurePermission()
            if (!viaShizuku && !updater.canInstall()) {
                // Android asks once: allow House Tuner to install apps. We continue when the TV comes back.
                installAfterPermission = true
                _launch.tryEmit(updater.permissionIntent())
                return@launch
            }
            try {
                _update.value = UpdateState.Downloading(r, 0)
                val apk = updater.download(r) { pct -> _update.value = UpdateState.Downloading(r, pct) }
                _update.value = UpdateState.Installing(r)
                if (viaShizuku) {
                    // Success replaces (and restarts) the app before this returns.
                    val problem = runCatching { shizuku.install(apk) }.getOrElse { it.message ?: "Shizuku failed" }
                    if (problem == null) return@launch
                    android.util.Log.w("HouseTuner", "Shizuku install failed ($problem); using the normal installer")
                    if (!updater.canInstall()) {
                        installAfterPermission = true
                        _launch.tryEmit(updater.permissionIntent())
                        return@launch
                    }
                }
                updater.install(apk)
                // Android now confirms (first time) or installs silently; the app restarts after.
                Updater.installError.first { it != null }?.let { _update.value = UpdateState.Failed(r, it) }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _update.value = UpdateState.Failed(r, e.message ?: "The update failed")
            }
        }
    }

    /**
     * Three quick retries (1, 2, 4 s), then one every 30 s for as long as the app is on screen
     * and the error shows: a TV left on the error screen (the server or the internet down
     * for a while) comes back by itself. The network coming back retries at once.
     */
    private fun scheduleRetry(after: String) {
        if ((_current.value == null && _recPlaying.value == null) || !foreground) return
        val wait = if (retries < 3) 1_000L shl retries else 30_000L
        if (retries == 3) EventLog.add("3 quick retries failed ($after): trying every 30 s")
        retries++
        retryJob?.cancel()
        retryJob = viewModelScope.launch {
            delay(wait)
            retuneCurrent("retry $retries after $after")
        }
    }

    /**
     * A new stream for what's on, quietly: catch-up resumes where it was, a pause stays.
     * For retries and a slot lost on the server, not for the viewer's own channel changes.
     */
    private fun retuneCurrent(why: String) {
        _recPlaying.value?.let { reopenRecording(it, why); return }
        val ch = _current.value ?: return
        if (_shifted.value) {
            // The same lease still holds the recording: reopen it where it was.
            if (reopenShift(why)) return
            // A new lease (server restarted, stream expired or replaced): the recording went
            // with the old one.
            _messages.tryEmit("The recording was lost: back to live")
            tune(ch, _listKey.value, countZap = false, why = "$why (recording lost)")
            return
        }
        val cu = _catchup.value
        if (cu != null) catchupResumeMs = player.positionMs.takeIf { it > 0 } ?: catchupResumeMs
        tune(ch, _listKey.value, countZap = false, why = why, catchup = cu, keepPause = true)
    }

    /** Something is wrong with playback (not stopped on purpose): the error screen shows. */
    private fun inError(): Boolean =
        _current.value != null && _stopped.value == null && (_tuneError.value != null || player.state.value.error != null)

    /** The TV's network came back: if the error screen is up, try again now. */
    private fun networkBack() {
        if (!foreground || !inError()) return
        EventLog.add("Network back: retrying")
        retries = 0
        retuneCurrent("network came back")
    }

    private val connectivity = app.getSystemService(android.net.ConnectivityManager::class.java)
    private val networkCallback = object : android.net.ConnectivityManager.NetworkCallback() {
        // Called on a system thread: the rest happens on the main one.
        override fun onAvailable(network: android.net.Network) {
            viewModelScope.launch { networkBack() }
        }
    }

    init {
        runCatching { connectivity?.registerDefaultNetworkCallback(networkCallback) }
    }

    private fun releaseLease() {
        val id = leaseId ?: return
        leaseId = null
        viewModelScope.launch { runCatching { api.release(id) } }
    }

    fun zap(delta: Int) {
        val idx = _index.value ?: return
        val cur = _current.value ?: return
        val list = _listKey.value?.let { idx.listsByKey[it] }?.takeIf { it.channels.isNotEmpty() }
            ?: idx.defaultListFor(cur) ?: return
        if (list.channels.isEmpty()) return
        val i = list.channels.indexOfFirst { it.id == cur.id }
        val next = if (i < 0) list.channels.first() else list.channels[(i + delta).mod(list.channels.size)]
        // A one-channel list: Up/Down would only restart what's playing. From catch-up it
        // still goes back to live, and from the error or stopped screen it tries again.
        if (next.id == cur.id && _catchup.value == null && !_shifted.value && _recPlaying.value == null && !inError() && _stopped.value == null) return
        tune(next, list.key)
    }

    fun previousChannel() {
        val id = previousChannelId ?: return
        _index.value?.channelsById?.get(id)?.let { tune(it, null) }
    }


    /** OK on the error screen: try again now (catch-up where it was). */
    fun retryNow() {
        retries = 0
        retuneCurrent("OK on the error screen")
    }

    // ---- captions and audio ----------------------------------------------------

    /** Saved on this TV; null goes back to Google TV's own caption settings. */
    fun setCaptionLook(look: CaptionLook?) {
        _captionLook.value = look
        prefs.captionLook = look
    }

    fun toggleCaptions() {
        val on = !_captionsOn.value
        _captionsOn.value = on
        prefs.captionsOn = on
        player.setCaptions(on)
        _messages.tryEmit(if (on) "Captions on for every channel" else "Captions off")
    }

    fun selectAudio(id: String) = player.selectAudio(id)

    // ---- recordings ------------------------------------------------------------
    // The server records, so nothing here has to stay on. Who may do what is up to the server:
    // each recording says what this TV may do with it.

    suspend fun loadRecordings() {
        try {
            _recordings.value = api.recordings()
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            // Keep what we had; the next look tries again.
        }
    }

    /** The list opened from a menu: on All, from the top. */
    fun openRecordings() {
        recordingsTab = 0
        lastRecording = null
    }

    fun dismissAsk() { _ask.value = null }

    fun answer(o: Ask.Option) {
        _ask.value = null
        o.run()
    }

    /** OK on a programme still to come: record it or be reminded (only reminded, where the
     *  server doesn't record). */
    fun askAboutProgramme(ch: Channel, p: Programme) {
        if (!_recordingsOn.value) { toggleReminder(ch, p); return }
        val rec = _recordings.value?.of(ch.id, p)
        _ask.value = Ask(
            p.title,
            listOfNotNull(
                "${dayAndTime(p.start)} on ${ch.name}",
                rec?.let { "It will be recorded" + if (it.askedBy.isNotBlank()) ", asked for by ${it.askedBy}." else "." },
            ).joinToString("\n"),
            buildList {
                if (rec == null) add(Ask.Option("● Record") { record(ch, p) })
                else {
                    if (rec.canChange) add(Ask.Option("Change times") { askToChangeTimes(rec) })
                    if (rec.canStop) add(Ask.Option("Cancel recording") { stopRecording(rec) })
                }
                add(Ask.Option(if (hasReminder(ch.id, p.start)) "Cancel the reminder" else "🔔 Remind me") { toggleReminder(ch, p) })
                add(Ask.Option("Close"))
            },
        )
    }

    /** Record from the OK menu: what's on, or for how long; or stop it. In catch-up, only the
     *  programme being watched, while it's still on. */
    fun askToRecord(ch: Channel) {
        viewModelScope.launch {
            withTimeoutOrNull(1_500) { loadRecordings() } // another TV may have asked for it
            val now = ServerClock.nowS()
            val rec = _recordings.value?.now(ch.id, now)
            val on = nowNext.data.value[ch.id]?.firstOrNull { it.isOn(now) }
            val cu = _catchup.value
            if (rec == null && cu != null) {
                if (on != null && on.start == cu.programmeStart) record(ch, on)
                else _messages.tryEmit(
                    if (cu.stop <= now) "${cu.title} has finished, so it can't be recorded"
                    else "${cu.title} isn't in the guide any more, so it can't be recorded"
                )
                return@launch
            }
            _ask.value = if (rec != null) Ask(
                "Recording ${rec.title}",
                "Until ${clock(rec.end)} on ${ch.name}" + if (rec.canStop) "" else "\n${askedFor(rec)}",
                buildList {
                    if (rec.canStop) add(Ask.Option("Stop recording") { stopRecording(rec) })
                    if (rec.canChange) add(Ask.Option("Change when it ends") { askToChangeTimes(rec) })
                    add(Ask.Option(if (rec.canStop) "Keep recording" else "Close"))
                },
            ) else Ask(
                "Record ${ch.name}",
                "You can change channel or turn the TV off: the server records it.",
                buildList {
                    if (on != null) add(Ask.Option("${on.title}, until ${clock(on.stop)}") { record(ch, on) })
                    for ((label, minutes) in listOf("30 minutes" to 30, "1 hour" to 60, "2 hours" to 120, "3 hours" to 180)) {
                        add(Ask.Option(label) { book(ch.name, RecordRequest(ch.id, minutes = minutes)) })
                    }
                    add(Ask.Option("Close"))
                },
            )
        }
    }

    /** Record [p]: first how early and how late, with the usual already there. */
    fun record(ch: Channel, p: Programme) {
        val begun = p.start <= ServerClock.nowS()
        // Its start is in catch-up: the server adds it once the recording is over.
        val whole = begun && ch.catchupDays > 0 && p.start >= ServerClock.nowS() - ch.catchupDays * 86_400L
        val times = Times(if (begun) null else Times.USUAL_BEFORE, Times.USUAL_AFTER)
        _ask.value = Ask(
            "Record ${p.title}?",
            (if (begun) "On now, until ${clock(p.stop)}" else "${dayAndTime(p.start)} – ${clock(p.stop)}") + " on ${ch.name}.\n" +
                "Programmes don't always keep to the guide's times." +
                if (whole) "\nFrom the start: what you've missed is added from catch-up after it ends." else "",
            buildList {
                fun go(fromStart: Boolean) = book(
                    p.title,
                    RecordRequest(ch.id, programmeStart = p.start, beforeMin = times.before, afterMin = times.after, fromStart = fromStart),
                )
                if (whole) add(Ask.Option("● Record from the start") { go(true) })
                add(Ask.Option(if (whole) "● Record from now" else "● Record") { go(false) })
                add(Ask.Option("Don't record"))
            },
            times,
        )
    }

    /** Start [r] more or less early and end it more or less late: only its end, once it has begun. */
    private fun askToChangeTimes(r: Recording) {
        val from = r.programmeStart ?: return
        val times = Times(if (r.state == "scheduled") r.beforeMin else null, r.afterMin)
        _ask.value = Ask(
            "Change times", "${r.title}, ${dayAndTime(from)} – ${clock(r.programmeStop ?: r.end)}",
            listOf(
                Ask.Option("Save") { changeTimes(r, TimesRequest(times.before ?: r.beforeMin, times.after)) },
                Ask.Option("Leave it as it is"),
            ),
            times,
        )
    }

    private fun changeTimes(r: Recording, to: TimesRequest) {
        viewModelScope.launch {
            serverAction("Couldn't change it", onApi = { e ->
                if (e.reason != "clash") false
                else {
                    _ask.value = Ask("Record for longer?", said(e), listOf(
                        Ask.Option("Change it anyway") { changeTimes(r, to.copy(anyway = true)) }, Ask.Option("Leave it as it is"),
                    ))
                    true
                }
            }) {
                val now = api.changeTimes(r.id, to)
                _messages.tryEmit("${now.title} records from ${clock(now.start)} until ${clock(now.end)}")
            }
            loadRecordings()
        }
    }

    private fun book(what: String, r: RecordRequest) {
        viewModelScope.launch {
            serverAction("Couldn't record $what", onApi = { e ->
                if (e.reason != "clash") false
                else {
                    _ask.value = Ask("Record this too?", said(e), listOf(
                        Ask.Option("Record anyway") { book(what, r.copy(anyway = true)) }, Ask.Option("Don't record"),
                    ))
                    true
                }
            }) {
                val rec = api.record(r)
                EventLog.add("Recording asked for: ${rec.title} on ${rec.channel}")
                _messages.tryEmit(
                    if (rec.start > ServerClock.nowS() + 30) "${rec.title} will be recorded"
                    else "Recording ${rec.title} until ${clock(rec.end)}" + if (r.fromStart) ", and its start is added after that" else ""
                )
            }
            loadRecordings()
        }
    }

    private fun stopRecording(r: Recording) {
        viewModelScope.launch {
            serverAction("Couldn't stop it") {
                api.stopRecording(r.id)
                _messages.tryEmit(if (r.state == "scheduled") "Recording cancelled: ${r.title}" else "Stopped recording ${r.title}")
            }
            loadRecordings()
        }
    }

    private fun deleteRecording(r: Recording) {
        viewModelScope.launch {
            serverAction("Couldn't delete it") {
                api.deleteRecording(r.id)
                forgetPlace(r.id)
                _messages.tryEmit("Deleted ${r.title}")
            }
            loadRecordings()
        }
    }

    private fun said(e: ApiException) = e.detail?.get("message")?.jsonPrimitive?.content?.takeIf { it.isNotBlank() }

    /** Runs [block], saying what went wrong. [onApi]: true if it dealt with the server's answer. */
    private suspend fun serverAction(failure: String, onApi: (ApiException) -> Boolean = { false }, block: suspend () -> Unit) {
        try {
            block()
        } catch (e: CancellationException) {
            throw e
        } catch (e: ApiException) {
            if (e.code == 401) unpair()
            else if (!onApi(e)) _messages.tryEmit(said(e) ?: "$failure (${e.message})")
        } catch (_: Exception) {
            _messages.tryEmit("$failure: can't reach the House Tuner server")
        }
    }

    private fun askedFor(r: Recording) =
        "${r.askedBy.ifBlank { "Someone else" }} asked for this one, so it can't be stopped from this TV."

    /** OK on a recording in the list: what can be done with it. */
    fun askAboutRecording(r: Recording) {
        val at = placeOf(r)
        val live = r.state == "recording"
        _ask.value = Ask(
            r.title,
            when {
                r.active && !r.canStop -> askedFor(r)
                live && !r.playable -> "It has only just begun."
                else -> null
            },
            buildList {
                if (r.playable) {
                    if (at > 0) add(Ask.Option("▶ Continue from ${mmss(at)}") { playRecording(r) })
                    add(Ask.Option(if (at > 0) "Play from the start" else "▶ Play") { playRecording(r, fromStart = true) })
                }
                if (r.canChange) add(Ask.Option(if (live) "Change when it ends" else "Change times") { askToChangeTimes(r) })
                if (r.canStop) add(Ask.Option(if (live) "Stop recording" else "Cancel recording") {
                    if (live) _ask.value = Ask("Stop recording ${r.title}?", "What it has so far is kept.", listOf(
                        Ask.Option("Stop recording") { stopRecording(r) }, Ask.Option("Keep recording"),
                    )) else stopRecording(r)
                })
                if (r.canDelete) add(Ask.Option(if (r.state == "failed") "Remove from the list" else "Delete") {
                    if (r.state == "failed") deleteRecording(r)
                    else _ask.value = Ask("Delete ${r.title}?", "It goes for everyone, and can't be brought back.", listOf(
                        Ask.Option("Keep it"), Ask.Option("Delete") { deleteRecording(r) },
                    ))
                })
                add(Ask.Option("Close"))
            },
        )
    }

    // -- playing one

    /** Where [r] was left on this TV, in ms (0: at its start). Kept as counted from when it should
     *  begin, so it stays right when its start is added from catch-up. */
    fun placeOf(r: Recording): Long = ((places[r.id] ?: 0) - r.leadS * 1000).coerceAtLeast(0)

    /** Play [r] from where it was left. It uses no provider's stream, so this TV's is let go. */
    fun playRecording(r: Recording, fromStart: Boolean = false) {
        if (!foreground) return
        endGameTry()
        closeSecond()
        leaveRecording()
        if (fromStart) forgetPlace(r.id)
        for (job in listOf(tuneJob, retryJob, heartbeatJob, pauseJob)) job?.cancel()
        _catchup.value = null
        catchupResumeMs = 0
        _livePaused.value = false
        _shifted.value = false
        shiftLeaseId = null
        shiftUrl = null
        _tuneError.value = null
        _serverUnreachable.value = false
        _stopped.value = null
        stoppedRecording = null
        _takeover.value = null
        retries = 0
        EventLog.add("Playing the recording ${r.title} from ${mmss(placeOf(r))}")
        _recPlaying.value = r
        lastRecording = r.id
        player.playRecording(api.recordingUrl(r.id), placeOf(r), night = r.channelId?.let { nightModeFor(it) })
        releaseLease()
        keepPlaces()
        _showVideo.tryEmit(Unit)
    }

    /** Remember where it is every so often, in case the TV is switched off at the wall. */
    private fun keepPlaces() {
        placeJob?.cancel()
        placeJob = viewModelScope.launch { while (true) { delay(10_000); keepPlace() } }
    }

    private fun keepPlace() {
        val r = _recPlaying.value ?: return
        if (!player.recording) return
        val at = player.positionMs
        val all = player.durationMs
        // Barely begun, or as good as over: next time from the start.
        if (at < 30_000 || (!player.recordingGrows && all > 0 && at > all - 60_000)) forgetPlace(r.id)
        else { places[r.id] = at + r.leadS * 1000; savePlaces() }
    }

    private fun forgetPlace(id: Int) { if (places.remove(id) != null) savePlaces() }

    private fun savePlaces() {
        // Recordings come and go: only the newest 200 are worth remembering.
        while (places.size > 200) places.remove(places.keys.min())
        prefs.recordingPlaces = json.encodeToString(places.toMap())
    }

    /** Something else is about to play (or nothing): keep the place. */
    private fun leaveRecording() {
        keepPlace()
        placeJob?.cancel()
        _recPlaying.value = null
    }

    private fun recordingEnded() {
        val r = _recPlaying.value ?: return
        placeJob?.cancel()
        forgetPlace(r.id)
        _recPlaying.value = null
        _messages.tryEmit("End of ${r.title}: back to live")
        if (_current.value != null) backToLive() else player.stop()
    }

    private fun recordingGone() {
        _messages.tryEmit(
            if (api.onBackup) "The main server isn't answering, so recordings can't play: back to live"
            else "That recording isn't there any more: back to live"
        )
        backToLive()
    }

    /** After a player error or the network coming back: where it was. */
    private fun reopenRecording(r: Recording, why: String) {
        EventLog.add("Reopening the recording: $why")
        val at = player.positionMs
        val paused = player.paused
        player.playRecording(api.recordingUrl(r.id), at, night = r.channelId?.let { nightModeFor(it) })
        if (paused) player.setPaused(true)
    }

    private fun skipInRecording(deltaMs: Long) {
        val all = player.durationMs
        if (deltaMs > 0 && player.recordingGrows && all > 0 && player.positionMs + deltaMs > all - 10_000) {
            _messages.tryEmit("That's all there is so far: it's still recording")
        } else player.seekBy(deltaMs)
    }

    // ---- favourites ------------------------------------------------------------

    private class FavouriteChange(val groupId: Int, val channelId: Int, val on: Boolean)

    /** Changes already showing on this TV that the server hasn't answered yet, oldest first. */
    private val unsentFavourites = mutableListOf<FavouriteChange>()

    /**
     * Shows at once, then tells the server, one channel at a time; what fails is undone. The
     * lineup (every channel) is only fetched again if something else in it changed too.
     */
    fun setFavourites(group: FavGroup, channels: List<Channel>, on: Boolean) {
        val idx = _index.value ?: return
        val ids = idx.lineup.favourites.firstOrNull { it.id == group.id }?.channelIds ?: return
        val todo = channels.filter { (it.id in ids) != on }
        if (todo.isEmpty()) return
        val changes = todo.map { FavouriteChange(group.id, it.id, on) }
        unsentFavourites += changes
        _index.value = idx.withFavourites(group.id, todo.map { it.id }, on)
        val what = if (todo.size == 1) "" else "${channelCount(todo.size)} "
        _messages.tryEmit((if (on) "Added ${what}to " else "Removed ${what}from ") + group.label)
        viewModelScope.launch {
            var outOfDate = false
            lineupLock.withLock {
                val left = changes.toMutableList()
                val failed = mutableListOf<FavouriteChange>()
                var error: Exception? = null
                try {
                    var version = _index.value?.lineup?.version ?: 0
                    while (left.isNotEmpty()) {
                        val c = left.first()
                        try {
                            val v = api.setFavourite(group.id, c.channelId, on)
                            // One more than before (or no change): ours is the only difference.
                            if (v != version && v != version + 1) outOfDate = true
                            version = v
                        } catch (e: ApiException) {
                            // The server said no: to this channel, or because the group is gone.
                            failed += c; error = e; outOfDate = true
                        }
                        left -= c
                    }
                    if (!outOfDate) _index.value = _index.value?.withVersion(version)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    failed += left; error = e // can't reach the server: the rest won't go either
                    outOfDate = outOfDate || failed.size < changes.size
                } finally {
                    unsentFavourites -= changes.toSet()
                }
                // Put them back where they were, unless changed again since.
                for (c in failed.sortedBy { ids.indexOf(it.channelId) }) {
                    if (unsentFavourites.none { it.groupId == c.groupId && it.channelId == c.channelId }) {
                        _index.value = _index.value?.withFavourite(c.groupId, c.channelId, !on, at = ids.indexOf(c.channelId))
                    }
                }
                error?.let {
                    val which = if (changes.size == 1) "favourites" else "${failed.size} of ${channelCount(changes.size)}"
                    _messages.tryEmit("Couldn't change $which (${it.message})")
                }
            }
            if (outOfDate) refreshLineup()
        }
    }

    fun setFavourite(group: FavGroup, ch: Channel, on: Boolean) = setFavourites(group, listOf(ch), on)

    /** The star: in or out of the main Favourites list. */
    fun toggleFavourite(ch: Channel) {
        val main = _index.value?.mainFavourites ?: return
        setFavourite(main, ch, ch.id !in main.channelIds)
    }

    /** Runs a favourites change on the server, then reloads the lineup so every list updates. */
    private fun favouritesChange(failure: String, success: String? = null, block: suspend () -> Unit) {
        viewModelScope.launch {
            try {
                block()
                refreshLineup()
                success?.let { _messages.tryEmit(it) }
            } catch (e: Exception) {
                if (e is CancellationException) throw e
                _messages.tryEmit("$failure (${e.message})")
            }
        }
    }

    fun renameGroup(group: FavGroup, name: String) =
        favouritesChange("Couldn't rename the group", "Renamed to ${name.trim()}") { api.renameFavouriteGroup(group.id, name.trim()) }

    fun deleteGroup(group: FavGroup) =
        favouritesChange("Couldn't delete the group", "Deleted ${group.label}") { api.deleteFavouriteGroup(group.id) }

    fun moveGroup(group: FavGroup, delta: Int) =
        favouritesChange("Couldn't move the group") { api.moveFavouriteGroup(group.id, delta) }

    fun moveChannelInGroup(group: FavGroup, ch: Channel, delta: Int) =
        favouritesChange("Couldn't move the channel") { api.moveFavouriteChannel(group.id, ch.id, delta) }

    fun removeFromGroup(group: FavGroup, ch: Channel) = setFavourite(group, ch, false)

    /** A new group for these channels' provider, with them in it. */
    fun createGroupAndAdd(name: String, channels: List<Channel>) {
        val source = channels.firstOrNull()?.sourceId ?: return
        viewModelScope.launch {
            try {
                val id = api.createFavouriteGroup(name.trim(), source)
                try {
                    for (ch in channels) api.setFavourite(id, ch.id, true)
                } finally {
                    refreshLineup() // shows the group, and whatever got into it
                }
                _messages.tryEmit("Created ${name.trim()} and added ${channels.singleOrNull()?.name ?: channelCount(channels.size)}")
            } catch (e: Exception) {
                if (e is CancellationException) throw e
                _messages.tryEmit("Couldn't create the group (${e.message})")
            }
        }
    }
}
