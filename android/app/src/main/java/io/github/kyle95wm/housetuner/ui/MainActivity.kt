package io.github.kyle95wm.housetuner.ui

import io.github.kyle95wm.housetuner.update.AppVisibility
import io.github.kyle95wm.housetuner.update.UpdateJobService
import io.github.kyle95wm.housetuner.update.UpdatedReceiver
import android.content.Intent
import android.hardware.display.DisplayManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.view.Display
import android.view.KeyEvent
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.viewModels
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import io.github.kyle95wm.housetuner.data.EventLog
import java.util.Locale

class MainActivity : ComponentActivity() {
    private val vm: AppViewModel by viewModels()

    // The TV's output mode changing (resolution or refresh rate) can interrupt playback:
    // note it, so a hiccup at the same moment can be explained.
    private val displays by lazy { getSystemService(DisplayManager::class.java) }
    private var lastMode: String? = null
    private val displayListener = object : DisplayManager.DisplayListener {
        override fun onDisplayAdded(displayId: Int) {}
        override fun onDisplayRemoved(displayId: Int) {}
        override fun onDisplayChanged(displayId: Int) {
            if (displayId != Display.DEFAULT_DISPLAY) return
            val d = displays.getDisplay(displayId) ?: return
            val m = d.mode
            val mode = String.format(Locale.US, "%dx%d %.2f Hz, %s", m.physicalWidth, m.physicalHeight, m.refreshRate,
                if (d.state == Display.STATE_ON) "on" else "state ${d.state}")
            if (lastMode != null && mode != lastMode) EventLog.add("TV output changed: $lastMode → $mode")
            lastMode = mode
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        vm.openedByUpdate = UpdatedReceiver.opened(intent)
        // Awake only while something plays: paused, stopped or on an error, the TV goes to
        // sleep on its own timer.
        lifecycleScope.launch {
            vm.keepScreenOn.collect { on ->
                if (on) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            }
        }
        UpdateJobService.schedule(applicationContext) // update checks while the app is closed
        displayListener.onDisplayChanged(Display.DEFAULT_DISPLAY) // the starting mode
        displays.registerDisplayListener(displayListener, Handler(Looper.getMainLooper()))
        // To see the "Still watching?" warning without the wait (stop the app first):
        // adb shell am start -n io.github.kyle95wm.housetuner/.ui.MainActivity --ei try_idle_s 150
        intent.getIntExtra("try_idle_s", 0).takeIf { it > 0 }?.let { vm.idleStopMs = it * 1_000L }
        // To see it stop after the TV goes off, without a TV: on for this long, then off:
        // adb shell am start -n io.github.kyle95wm.housetuner/.ui.MainActivity --ei try_tv_off_s 30
        vm.tvOff.pretendOnS = intent.getIntExtra("try_tv_off_s", 0)
        setContent {
            TunerTheme {
                val screen by vm.screen.collectAsStateWithLifecycle()
                // The intro, each time the app is opened (see IntroState). The app starts up behind
                // it, but nothing is drawn under it: the video sits in its own layer and would show
                // through. The sound waits for it too.
                if (!IntroState.shown) {
                    DisposableEffect(Unit) {
                        vm.player.player.volume = 0f
                        onDispose { vm.player.player.volume = 1f }
                    }
                    key(IntroState.opening) {
                        Intro(ready = { screen != Screen.Loading }) {
                            IntroState.shown = true
                        }
                    }
                } else when (val s = screen) {
                    Screen.Loading -> LoadingScreen()
                    is Screen.Pairing -> PairingScreen(
                        s, server = vm.serverAddress, checkCode = vm.checkCode,
                        onChangeServer = if (io.github.kyle95wm.housetuner.data.Servers.findsItsOwn) vm::changeServer else null,
                    )
                    is Screen.Setup -> SetupScreen(s, vm)
                    Screen.Main -> MainScreen(vm)
                }
            }
        }
    }

    // Playback (and, from phase 4, the stream slot) only while the app is on screen.
    // When the TV goes to sleep from its screensaver, Android brings the app back for a moment
    // on the way: nobody opened it, so nothing starts until the TV is awake.
    private val power by lazy { getSystemService(PowerManager::class.java) }
    private var wakeJob: Job? = null
    private var opened = false

    override fun onStart() {
        super.onStart()
        if (power.isInteractive) {
            onOpened()
            return
        }
        wakeJob = lifecycleScope.launch {
            while (!power.isInteractive) delay(100)
            onOpened()
        }
    }

    private fun onOpened() {
        opened = true
        AppVisibility.onScreen = true
        IntroState.back()
        vm.onForeground()
    }

    override fun onResume() {
        super.onResume()
        IntroState.ownScreen = false
    }

    /** Any button (or touch): somebody's there. */
    override fun onUserInteraction() {
        super.onUserInteraction()
        vm.userActivity()
    }

    // The button that answers the "Still watching?" warning does nothing else, wherever the
    // focus is: its repeats and letting go are kept back too. The volume still works.
    private var answeredWith: Int? = null

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        val down = event.action == KeyEvent.ACTION_DOWN
        if (down && event.repeatCount == 0) {
            answeredWith = event.keyCode.takeIf { vm.idleWarning.value != null && it !in VOLUME_KEYS }
        }
        if (answeredWith == event.keyCode) {
            vm.userActivity()
            if (!down) answeredWith = null
            return true
        }
        return super.dispatchKeyEvent(event)
    }

    // Every screen the app opens from here goes through this one (startActivity too).
    @Suppress("DEPRECATION")
    override fun startActivityForResult(intent: Intent, requestCode: Int, options: Bundle?) {
        super.startActivityForResult(intent, requestCode, options)
        IntroState.ownScreen = true // only if it opened: the line above throws if it can't
    }

    override fun onStop() {
        wakeJob?.cancel()
        if (opened) {
            opened = false
            AppVisibility.onScreen = false
            if (!isChangingConfigurations) IntroState.left()
            vm.onBackground()
        }
        super.onStop()
    }

    override fun onDestroy() {
        displays.unregisterDisplayListener(displayListener)
        super.onDestroy()
    }
}

private val VOLUME_KEYS = setOf(KeyEvent.KEYCODE_VOLUME_UP, KeyEvent.KEYCODE_VOLUME_DOWN, KeyEvent.KEYCODE_VOLUME_MUTE)
