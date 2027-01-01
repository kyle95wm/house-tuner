package io.github.kyle95wm.housetuner.player

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.SystemClock
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import io.github.kyle95wm.housetuner.data.EventLog

/**
 * Notices the TV being turned off while the box stays awake, from Android's "HDMI plugged in"
 * signal: some TVs don't tell the box to sleep, but do let go of HDMI.
 *
 * A TV that's off still comes back for up to a minute now and then. So a signal that comes back
 * by itself only counts as a TV that's on once it has stayed for [STEADY_MS]; one that's there
 * as the app opens, or when somebody presses a button, counts straight away. A box that never
 * has one (no TV, or a TV that doesn't give it) is never taken to be off. All of it runs on the
 * main thread.
 */
class TvOff(private val context: Context, private val scope: CoroutineScope) {
    private var plugged = false
    private var pluggedAt = 0L
    /** The TV counts as on: losing the signal now means it went off. */
    private var steady = false
    private var offAt: Long? = null
    private var receiver: BroadcastReceiver? = null
    private var pretendJob: Job? = null

    /** Seconds to pretend the TV is on before it goes off, only to try it (see MainActivity). */
    var pretendOnS = 0

    fun start() {
        stop()
        if (pretendOnS > 0) {
            pretend()
            return
        }
        val r = object : BroadcastReceiver() {
            override fun onReceive(c: Context, i: Intent) = signal(i.getBooleanExtra("state", false))
        }
        // The last signal comes straight back, and again through the receiver.
        val now = ContextCompat.registerReceiver(context, r, IntentFilter(HDMI_PLUGGED), ContextCompat.RECEIVER_NOT_EXPORTED)
        receiver = r
        val on = now?.getBooleanExtra("state", false)
        if (on == true) startOn()
        EventLog.add("TV signal: " + when (on) {
            true -> "on"
            false -> "off"
            null -> "none"
        })
    }

    fun stop() {
        pretendJob?.cancel()
        receiver?.let { runCatching { context.unregisterReceiver(it) } }
        receiver = null
        plugged = false
        steady = false
        offAt = null
    }

    /** The signal was there as the app opened. */
    private fun startOn() {
        signal(true)
        steady = true
    }

    /** Somebody's there, whatever the signal says; with a signal, their TV is on. */
    fun somebodyThere() {
        offAt = null
        if (plugged) steady = true
    }

    /** The TV went off [OFF_MS] ago and hasn't properly come back. */
    fun isOff(): Boolean {
        checkSteady()
        return offAt?.let { SystemClock.elapsedRealtime() - it >= OFF_MS } ?: false
    }

    private fun signal(on: Boolean) {
        checkSteady()
        if (on == plugged) return
        plugged = on
        if (on) {
            pluggedAt = SystemClock.elapsedRealtime()
        } else if (steady) {
            steady = false
            offAt = SystemClock.elapsedRealtime()
            EventLog.add("The TV seems to have been turned off")
        }
    }

    private fun checkSteady() {
        if (!plugged || steady || SystemClock.elapsedRealtime() - pluggedAt < STEADY_MS) return
        steady = true
        if (offAt != null) EventLog.add("The TV is back on")
        offAt = null
    }

    /** On, then off, with one short return like a real TV's. */
    private fun pretend() {
        pretendJob = scope.launch {
            EventLog.add("Pretending the TV goes off in $pretendOnS s")
            startOn()
            delay(pretendOnS * 1_000L)
            signal(false)
            delay(60_000)
            signal(true)
            delay(20_000)
            signal(false)
        }
    }

    companion object {
        private const val HDMI_PLUGGED = "android.intent.action.HDMI_PLUGGED"
        private const val STEADY_MS = 90_000L
        private const val OFF_MS = 3 * 60_000L
    }
}
