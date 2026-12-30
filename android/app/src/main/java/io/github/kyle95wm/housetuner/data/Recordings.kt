package io.github.kyle95wm.housetuner.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/** A recording the server made, is making or has booked. Times in epoch seconds. */
@Serializable
data class Recording(
    val id: Int,
    /** scheduled, recording, done, or failed (nothing was recorded). */
    val state: String,
    val title: String,
    val subtitle: String = "",
    val description: String = "",
    val channel: String = "",
    @SerialName("channel_id") val channelId: Int? = null,
    /** From when to when it records, with a little before and after the programme. */
    val start: Long,
    val end: Long,
    /** The programme's own times; null when it was for a set time. */
    @SerialName("programme_start") val programmeStart: Long? = null,
    @SerialName("programme_stop") val programmeStop: Long? = null,
    /** How much of the programme had gone when it was asked for. */
    @SerialName("late_s") val lateS: Long = 0,
    /** How much is still to be added at its start, from catch-up. */
    @SerialName("start_to_come_s") val startToComeS: Long = 0,
    /** How much isn't there at its start, for whatever reason: a place in it moves by this once it is. */
    @SerialName("lead_s") val leadS: Long = 0,
    /** How long and how big it is (so far). */
    val seconds: Long = 0,
    val size: Long = 0,
    /** Parts the channel didn't send: from and to. */
    val missing: List<List<Long>> = emptyList(),
    @SerialName("missing_s") val missingS: Long = 0,
    @SerialName("cut_short") val cutShort: Boolean = false,
    /** Why it failed or was cut short. */
    val message: String = "",
    /** What's wrong at the moment, while recording. */
    val problem: String = "",
    @SerialName("asked_by") val askedBy: String = "",
    /** How many minutes before the programme it starts, and after it ends. */
    @SerialName("before_min") val beforeMin: Int = 0,
    @SerialName("after_min") val afterMin: Int = 2,
    /** Those can be changed from this TV. (A server from before they could says nothing.) */
    @SerialName("can_change") val canChange: Boolean = false,
    @SerialName("can_stop") val canStop: Boolean = false,
    @SerialName("can_delete") val canDelete: Boolean = false,
    val playable: Boolean = false,
) {
    val active: Boolean get() = state == "scheduled" || state == "recording"
}

@Serializable
data class Recordings(
    val on: Boolean = false,
    val recording: List<Recording> = emptyList(),
    val scheduled: List<Recording> = emptyList(),
    val done: List<Recording> = emptyList(),
    val failed: List<Recording> = emptyList(),
) {
    /** The one that has, or will have, [p] on channel [channelId]. */
    fun of(channelId: Int, p: Programme): Recording? =
        (recording + scheduled).firstOrNull { it.channelId == channelId && it.programmeStart == p.start }

    /** What's being recorded on channel [channelId] at [nowS]. (Just asked for, it may not have begun.) */
    fun now(channelId: Int, nowS: Long): Recording? =
        (recording + scheduled).firstOrNull { it.channelId == channelId && it.start <= nowS + 5 && it.end > nowS }
}

@Serializable
data class RecordRequest(
    @SerialName("channel_id") val channelId: Int,
    @SerialName("programme_start") val programmeStart: Long? = null,
    val minutes: Int? = null,
    /** With [programmeStart]: how many minutes before it to start, and after it to end. */
    @SerialName("before_min") val beforeMin: Int? = null,
    @SerialName("after_min") val afterMin: Int? = null,
    /** A programme that has begun: its start too, which the server adds from catch-up afterwards. */
    @SerialName("from_start") val fromStart: Boolean = false,
    /** Said yes to recording more at once than the provider sends. */
    val anyway: Boolean = false,
)

@Serializable
data class TimesRequest(
    @SerialName("before_min") val beforeMin: Int,
    @SerialName("after_min") val afterMin: Int,
    val anyway: Boolean = false,
)

@Serializable
data class RecordResponse(val recording: Recording)
