package io.github.kyle95wm.housetuner.data

import android.util.Log

/**
 * What happened to playback on this TV, in its own words: player errors and their causes,
 * restarts, re-tunes and why, stalls. Heartbeats carry these to the server,
 * which lists them under the TV on the admin page, so a hiccup on any TV can be explained
 * without plugging into it. Also written to logcat (tag HouseTuner).
 */
object EventLog {
    data class Event(val seq: Long, val timeMs: Long, val text: String)

    private const val MAX_PENDING = 50
    private val pending = ArrayDeque<Event>()
    // Increasing across restarts too, so the server can tell a resent event from a new one.
    private var nextSeq = System.currentTimeMillis()

    @Synchronized
    fun add(text: String) {
        Log.i("HouseTuner", text)
        pending.addLast(Event(nextSeq++, System.currentTimeMillis(), text.take(300)))
        while (pending.size > MAX_PENDING) pending.removeFirst()
    }

    @Synchronized
    fun unsent(): List<Event> = pending.toList()

    /** The server has everything up to [seq]. */
    @Synchronized
    fun sent(seq: Long) {
        while (pending.isNotEmpty() && pending.first().seq <= seq) pending.removeFirst()
    }
}
