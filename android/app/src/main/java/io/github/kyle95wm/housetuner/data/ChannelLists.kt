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

/**
 * [from]: an index of the same providers and channels, whose (big) maps are used again, so
 * a change to favourites or to who's watching shows at once, even with thousands of channels.
 */
class LineupIndex private constructor(val lineup: Lineup, val watching: List<Watching>, from: LineupIndex?) {
    constructor(lineup: Lineup) : this(lineup, emptyList(), null)

    val channelsById: Map<Int, Channel> = from?.channelsById ?: lineup.channels.associateBy { it.id }

    /** Who is watching each channel in the "On other TVs" group: "Living Room, Kitchen". */
    val watchersById: Map<Int, String> = watching.filter { it.id in channelsById }
        .associate { it.id to it.devices.joinToString(", ") }

    /** The same lineup with a new "On other TVs" group (this one if nothing changed). */
    fun withWatching(w: List<Watching>): LineupIndex = if (w == watching) this else LineupIndex(lineup, w, this)

    /** The same lineup under the server's new version number. */
    fun withVersion(version: Int): LineupIndex = LineupIndex(lineup.copy(version = version), watching, this)

    /** The same lineup with a channel put in a favourite group (at [at], or last) or taken out. */
    fun withFavourite(groupId: Int, channelId: Int, on: Boolean, at: Int = -1): LineupIndex {
        val group = lineup.favourites.firstOrNull { it.id == groupId } ?: return this
        if ((channelId in group.channelIds) == on) return this
        return withGroupChannels(groupId, if (!on) group.channelIds - channelId
            else group.channelIds.toMutableList().apply { if (at in 0..size) add(at, channelId) else add(channelId) })
    }

    private fun withGroupChannels(groupId: Int, ids: List<Int>): LineupIndex {
        val changed = lineup.favourites.map { if (it.id == groupId) it.copy(channelIds = ids) else it }
        // A folder lists every channel in its groups, as the server sends it.
        val favourites = changed.map { f ->
            if (!f.folder) f
            else f.copy(channelIds = changed.filter { it.parentId == f.id }.flatMap { it.channelIds }.distinct())
        }
        return LineupIndex(lineup.copy(favourites = favourites), watching, this)
    }

    /** The same lineup with several channels added to the end of a favourite group, or taken out. */
    fun withFavourites(groupId: Int, channelIds: List<Int>, on: Boolean): LineupIndex {
        val group = lineup.favourites.firstOrNull { it.id == groupId } ?: return this
        return withGroupChannels(groupId, if (on) (group.channelIds + channelIds).distinct() else group.channelIds - channelIds.toSet())
    }

    /** The main Favourites list, which can hold any provider's channels. */
    val mainFavourites: FavGroup? = lineup.favourites.firstOrNull { it.builtin != null }

    val providersById: Map<Int, Provider> = lineup.providers.associateBy { it.id }

    /** Folders by id. A folder isn't a list itself: the lists in it follow it in [lists]. */
    val folders: Map<Int, FavGroup> = lineup.favourites.filter { it.folder }.associateBy { it.id }

    private val providerLists: List<ChannelList> = from?.providerLists ?: buildList {
        for (p in lineup.providers) {
            val ids = p.categories.flatMap { it.channelIds }
            add(ChannelList("all:${p.id}", "All channels", p.name, ids.mapNotNull { channelsById[it] }))
            for (c in p.categories) {
                add(ChannelList("cat:${c.id}", c.name, p.name, c.channelIds.mapNotNull { channelsById[it] }))
            }
        }
    }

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
        addAll(providerLists)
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
    private val categoryByChannel: Map<Int, ChannelList> = from?.categoryByChannel ?: buildMap {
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

    /** Favourite groups that can hold every one of [channels]. */
    fun favGroupsFor(channels: List<Channel>): List<FavGroup> {
        val sources = channels.map { it.sourceId }.toSet()
        return lineup.favourites.filter { !it.folder && (it.sourceId == null || sources == setOf(it.sourceId)) }
    }

    fun search(query: String): List<Channel> {
        val q = query.trim()
        if (q.isEmpty()) return emptyList()
        return lineup.channels
            .filter { it.name.contains(q, ignoreCase = true) }
            .sortedWith(compareBy({ !it.name.startsWith(q, ignoreCase = true) }, { it.number }))
            .take(100)
    }
}
