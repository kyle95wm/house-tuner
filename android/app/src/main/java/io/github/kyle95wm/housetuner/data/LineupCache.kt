package io.github.kyle95wm.housetuner.data

import android.content.Context
import java.io.File

/** Keeps the last lineup on disk so the app can start playing before the network answers. */
class LineupCache(context: Context) {
    private val file = File(context.filesDir, "lineup.json")

    fun load(): Lineup? = runCatching {
        if (file.exists()) json.decodeFromString(Lineup.serializer(), file.readText()) else null
    }.getOrNull()

    fun save(raw: String) {
        runCatching {
            val tmp = File(file.parentFile, "lineup.json.tmp")
            tmp.writeText(raw)
            tmp.renameTo(file)
        }
    }

    fun clear() {
        file.delete()
    }
}
