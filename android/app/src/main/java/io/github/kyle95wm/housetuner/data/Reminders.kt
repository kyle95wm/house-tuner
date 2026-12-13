package io.github.kyle95wm.housetuner.data

import kotlinx.serialization.Serializable

/** "Remind me" on a future programme in the guide. Kept on this TV only. Times in epoch seconds. */
@Serializable
data class Reminder(
    val channelId: Int,
    val channelName: String,
    val title: String,
    val start: Long,
    val stop: Long,
)
