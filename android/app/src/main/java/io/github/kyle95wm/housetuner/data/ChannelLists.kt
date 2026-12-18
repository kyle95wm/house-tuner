package io.github.kyle95wm.housetuner.data

/**
 * The lists a TV shows and zaps through, in order:
 *   "On other TVs" (only while another device is watching something live), Favourites
 *   (global) and custom favourite groups, then each provider: "All <provider>" followed
 *   by its categories.
 */
data class ChannelList(
    /** "fav:<id>", "all:<sourceId>", "cat:<id>" or [WATCHING_KEY]. Stored to resume zapping in the same list. */
    val key: String,
    val title: String,
    /** Heading this list sits under: "Favourites" or the provider's name. */
    val section: String,
    val channels: List<Channel>,
    val favGroup: FavGroup? = null,
    /** The folder this group is in, if any (the list picker shows it inside the folder). */
    val folder: FavGroup? = null,
)

/** The "On other TVs" group: channels other devices are watching now. */
const val WATCHING_KEY = "watching"
const val WATCHING_TITLE = "On other TVs"

class LineupIndex(val lineup: Lineup, val watching: List<Watching> = emptyList()) {
    val channelsById: Map<Int, Channel> = lineup.channels.associateBy { it.id }

    /** Who is watching each channel in the "On other TVs" group: "Living Room, Kitchen". */
    val watchersById: Map<Int, String> = watching.filter { it.id in channelsById }
        .associate { it.id to it.devices.joinToString(", ") }

    /** The same lineup with a new "On other TVs" group (this one if nothing changed). */
    fun withWatching(w: List<Watching>): LineupIndex = if (w == watching) this else LineupIndex(lineup, w)
    val providersById: Map<Int, Provider> = lineup.providers.associateBy { it.id }

    /** Folders by id. A folder isn't a list itself: the lists in it follow it in [lists]. */
    val folders: Map<Int, FavGroup> = lineup.favourites.filter { it.folder }.associateBy { it.id }

    val lists: List<ChannelList> = buildList {
        // Hidden (not just empty) when nobody else is watching anything.
        val others = watching.mapNotNull { channelsById[it.id] }
        if (others.isNotEmpty()) add(ChannelList(WATCHING_KEY, WATCHING_TITLE, WATCHING_TITLE, others))
        for (g in lineup.favourites) {
            if (g.folder) continue
            add(
                ChannelList(
                    key = "fav:${g.id}",
                    title = g.label,
                    section = "Favourites",
                    channels = g.channelIds.mapNotNull { channelsById[it] },
                    favGroup = g,
                    folder = g.parentId?.let { folders[it] },
                )
            )
        }
        for (p in lineup.providers) {
            val ids = p.categories.flatMap { it.channelIds }
            add(ChannelList("all:${p.id}", "All channels", p.name, ids.mapNotNull { channelsById[it] }))
            for (c in p.categories) {
                add(ChannelList("cat:${c.id}", c.name, p.name, c.channelIds.mapNotNull { channelsById[it] }))
            }
        }
    }

    val listsByKey: Map<String, ChannelList> = lists.associateBy { it.key }

    fun providerName(ch: Channel): String = providersById[ch.sourceId]?.name.orEmpty()

    /**
     * Whose each channel is, by channel id, for a favourites list that can hold any
     * provider's channels. Empty for one provider's list (its name already says), and
     * when there's only one provider.
     */
    fun providerLabels(group: FavGroup?): Map<Int, String> =
        if (group == null || group.sourceId != null || lineup.providers.size < 2) emptyMap()
        else group.channelIds.mapNotNull { channelsById[it] }
            .associate { it.id to providerName(it) }.filterValues { it.isNotBlank() }

    /** Each channel's own category (the first its provider puts it in), by channel id. */
    private val categoryByChannel: Map<Int, ChannelList> = buildMap {
        for (p in lineup.providers) for (c in p.categories) {
            val list = listsByKey["cat:${c.id}"] ?: continue
            for (id in c.channelIds) putIfAbsent(id, list)
        }
    }

    /** The category [ch] is in at its provider, e.g. "News" (null if it's in none). */
    fun categoryFor(ch: Channel): ChannelList? = categoryByChannel[ch.id]

    /** The "All channels" list of the channel's provider: the default zapping list. */
    fun defaultListFor(ch: Channel): ChannelList? = listsByKey["all:${ch.sourceId}"]


    fun lowestNumbered(): Channel? = lineup.channels.minByOrNull { it.number }

    /** Favourite groups a channel can be added to: the global list and its provider's groups. */
    fun favGroupsFor(ch: Channel): List<FavGroup> =
        lineup.favourites.filter { !it.folder && (it.sourceId == null || it.sourceId == ch.sourceId) }

    fun search(query: String): List<Channel> {
        val q = query.trim()
        if (q.isEmpty()) return emptyList()
        return lineup.channels
            .filter { it.name.contains(q, ignoreCase = true) }
            .sortedWith(compareBy({ !it.name.startsWith(q, ignoreCase = true) }, { it.number }))
            .take(100)
    }
}
