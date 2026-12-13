package io.github.kyle95wm.housetuner.data

/**
 * How captions look on this TV, picked by holding OK on the captions button.
 * Each field is an index into its option list below; stored in Prefs as "1,0,0,0,0".
 * When a TV has no saved look, captions follow Google TV's own caption settings and the
 * channel's styling, as they always did.
 */
data class CaptionLook(
    val size: Int = 1,
    val color: Int = 0,
    val background: Int = 0,
    val edge: Int = 0,
    val position: Int = 0,
) {
    fun encode() = listOf(size, color, background, edge, position).joinToString(",")

    val sizeScale get() = SIZES[size.coerceIn(SIZES.indices)].second
    val textColor get() = COLORS[color.coerceIn(COLORS.indices)].second
    val backgroundColor get() = BACKGROUNDS[background.coerceIn(BACKGROUNDS.indices)].second
    val edgeType get() = edge.coerceIn(EDGES.indices)
    val atTop get() = position == 1

    companion object {
        val SIZES = listOf("Small" to 0.75f, "Normal" to 1f, "Large" to 1.35f, "Extra large" to 1.7f)
        val COLORS = listOf(
            "White" to 0xFFFFFFFF.toInt(),
            "Yellow" to 0xFFFFEB3B.toInt(),
            "Cyan" to 0xFF4DD0E1.toInt(),
            "Green" to 0xFF69F0AE.toInt(),
            "Pink" to 0xFFFF80AB.toInt(),
        )
        val BACKGROUNDS = listOf(
            "Black" to 0xFF000000.toInt(),
            "See-through black" to 0x99000000.toInt(),
            "Dark blue" to 0xFF0B1A3A.toInt(),
            "None" to 0x00000000,
        )
        /** Indexes match CaptionStyleCompat's EDGE_TYPE_* constants. */
        val EDGES = listOf("None", "Outline", "Drop shadow")
        val POSITIONS = listOf("Bottom", "Top")

        fun decode(s: String?): CaptionLook? {
            val n = s?.split(",")?.map { it.toIntOrNull() ?: return null } ?: return null
            if (n.size != 5) return null
            return CaptionLook(n[0], n[1], n[2], n[3], n[4])
        }
    }
}
