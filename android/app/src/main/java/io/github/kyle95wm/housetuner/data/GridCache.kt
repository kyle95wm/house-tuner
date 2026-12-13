package io.github.kyle95wm.housetuner.data

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

/**
 * Guide grid data, loaded in 3-hour blocks per channel as the grid scrolls ([want]), kept
 * for 15 minutes. Main thread only.
 */
class GridCache(private val api: Api, private val scope: CoroutineScope) {
    companion object { const val BLOCK_S = 3 * 3600L }

    private val blocks = HashMap<Pair<Int, Long>, Pair<Long, List<Programme>>>() // (channel, block) -> (loaded at, programmes)
    private val _version = MutableStateFlow(0)
    /** Bumped whenever new data arrives (read [programmes] again). */
    val version: StateFlow<Int> = _version.asStateFlow()
    private val pending = LinkedHashSet<Pair<Int, Long>>()
    private var job: Job? = null

    private fun nowS() = System.currentTimeMillis() / 1000

    fun want(channels: Collection<Channel>, fromS: Long, toS: Long) {
        val now = nowS()
        var added = false
        for (b in (fromS / BLOCK_S)..((toS - 1) / BLOCK_S)) {
            for (ch in channels) {
                if (ch.epgId.isBlank()) continue
                val key = ch.id to b
                val have = blocks[key]
                if ((have == null || now - have.first > 900) && pending.add(key)) added = true
            }
        }
        if (added && job?.isActive != true) {
            job = scope.launch {
                delay(100)
                while (pending.isNotEmpty()) {
                    val b = pending.first().second
                    val batch = pending.filter { it.second == b }.take(150)
                    pending.removeAll(batch.toSet())
                    val start = b * BLOCK_S
                    val r = runCatching { api.grid(batch.map { it.first }, start, start + BLOCK_S) }.getOrNull() ?: continue
                    val at = nowS()
                    for ((id, _) in batch) blocks[id to b] = at to (r.channels[id.toString()] ?: emptyList())
                    _version.value++
                }
            }
        }
    }

    /** What's loaded for [channelId] overlapping [fromS, toS), by start time. */
    fun programmes(channelId: Int, fromS: Long, toS: Long): List<Programme> {
        val out = LinkedHashMap<Long, Programme>()
        for (b in ((fromS - BLOCK_S) / BLOCK_S)..((toS - 1) / BLOCK_S)) {
            blocks[channelId to b]?.second?.forEach { p -> if (p.stop > fromS && p.start < toS) out.putIfAbsent(p.start, p) }
        }
        return out.values.sortedBy { it.start }
    }

    fun clear() {
        blocks.clear()
        _version.value++
    }
}
