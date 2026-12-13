package io.github.kyle95wm.housetuner.data

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

/**
 * What's on now and next, per channel id, fetched as screens ask for it ([want]) and
 * batched: scrolling the guide asks for each screenful once. An entry goes stale when its
 * programme ends, or after 10 minutes (the guide may have changed). Main thread only.
 */
class NowNextCache(private val api: Api, private val scope: CoroutineScope) {
    private val _data = MutableStateFlow<Map<Int, List<Programme>>>(emptyMap())
    val data: StateFlow<Map<Int, List<Programme>>> = _data.asStateFlow()

    private val fetchedAt = HashMap<Int, Long>()
    private val pending = LinkedHashSet<Int>()
    private var job: Job? = null

    private fun nowS() = System.currentTimeMillis() / 1000

    private fun stale(id: Int, now: Long): Boolean {
        val at = fetchedAt[id] ?: return true
        if (now - at > 600) return true
        val first = _data.value[id]?.firstOrNull() ?: return false
        return first.stop <= now
    }

    /** Ask for these channels; channels without a guide are skipped. */
    fun want(channels: Collection<Channel>) {
        val now = nowS()
        var added = false
        for (ch in channels) {
            if (ch.epgId.isNotBlank() && ch.id !in pending && stale(ch.id, now)) { pending.add(ch.id); added = true }
        }
        if (added && job?.isActive != true) {
            job = scope.launch {
                delay(120) // gather a screenful
                while (pending.isNotEmpty()) {
                    val batch = pending.take(200)
                    pending.removeAll(batch.toSet())
                    val r = runCatching { api.nowNext(batch) }.getOrNull() ?: continue
                    ServerClock.heard(r.now)
                    val got = r.channels.mapKeys { it.key.toInt() }
                    val at = nowS()
                    for (id in batch) fetchedAt[id] = at
                    _data.value = _data.value - batch.toSet() + got
                }
            }
        }
    }

    fun clear() {
        fetchedAt.clear()
        _data.value = emptyMap()
    }
}

/**
 * The server's clock, for what must match the provider's: reminders and rewinding live.
 * A TV whose clock is minutes out would otherwise remind late or rewind to the wrong
 * moment. Small differences (a TV synced over the internet, plus the time the answer took)
 * are ignored, so normal TVs just use their own clock.
 */
object ServerClock {
    @Volatile private var offsetMs = 0L

    /** [serverNowS]: the "now" in a server answer (epoch seconds), just received. */
    fun heard(serverNowS: Long) {
        if (serverNowS <= 0) return
        val off = serverNowS * 1000 - System.currentTimeMillis()
        // Over a day out is a bad answer, not a bad clock.
        offsetMs = if (kotlin.math.abs(off) < 30_000 || kotlin.math.abs(off) > 86_400_000) 0 else off
    }

    fun nowS(): Long = (System.currentTimeMillis() + offsetMs) / 1000
}

/** The programme on at [nowS] and the one after it, from a now/next entry. */
fun List<Programme>?.nowAndNext(nowS: Long): Pair<Programme?, Programme?> {
    val list = this.orEmpty().filter { it.stop > nowS }
    val now = list.firstOrNull()?.takeIf { it.isOn(nowS) }
    val next = if (now != null) list.getOrNull(1) else list.firstOrNull()
    return now to next
}
