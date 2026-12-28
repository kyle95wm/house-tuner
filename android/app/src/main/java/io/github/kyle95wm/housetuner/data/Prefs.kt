package io.github.kyle95wm.housetuner.data

import android.content.Context
import android.util.Base64
import java.security.SecureRandom
import java.util.UUID

/** Small per-TV settings. Everything shared by the household lives on the server. */
class Prefs(context: Context) {
    private val sp = context.getSharedPreferences("housetuner", Context.MODE_PRIVATE)

    /** Random ID made on first launch; identifies this TV to the server. */
    val deviceId: String
        get() = sp.getString("device_id", null) ?: UUID.randomUUID().toString().also {
            sp.edit().putString("device_id", it).apply()
        }

    /** Proves to the server that pairing polls come from this TV. */
    val claimSecret: String
        get() = sp.getString("claim_secret", null) ?: run {
            val bytes = ByteArray(24).also { SecureRandom().nextBytes(it) }
            Base64.encodeToString(bytes, Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
                .also { sp.edit().putString("claim_secret", it).apply() }
        }

    var token: String?
        get() = sp.getString("token", null)
        set(v) = sp.edit().putString("token", v).apply()

    /** The server this TV found by itself and chose (apps built without a server address;
     *  see [Servers]), e.g. https://192.168.1.20:8787. */
    var serverUrl: String?
        get() = sp.getString("server_url", null)
        set(v) = sp.edit().putString("server_url", v).apply()

    /** That server's certificate (DER, base64), trusted from when it was chosen: the only
     *  certificate this TV accepts from it. */
    var serverCert: String?
        get() = sp.getString("server_cert", null)
        set(v) = sp.edit().putString("server_cert", v).apply()

    /** Forget the chosen server, its certificate and this TV's pairing with it. */
    fun forgetServer() = sp.edit().remove("server_url").remove("server_cert").remove("token").commit()

    var deviceName: String
        get() = sp.getString("device_name", "") ?: ""
        set(v) = sp.edit().putString("device_name", v).apply()

    var lastChannelId: Int
        get() = sp.getInt("last_channel_id", -1)
        set(v) = sp.edit().putInt("last_channel_id", v).apply()

    /** The list zapping moves through (a favourite group, a category, or a whole provider). */
    var lastListKey: String?
        get() = sp.getString("last_list_key", null)
        set(v) = sp.edit().putString("last_list_key", v).apply()

    /** The list picker shows only this provider's lists (0: every provider). */
    var providerFilter: Int
        get() = sp.getInt("provider_filter", 0)
        set(v) = sp.edit().putInt("provider_filter", v).apply()

    /** Recently watched channel IDs, newest first. */
    /** Last 10 searches, newest first. */
    var recentSearches: List<String>
        get() = sp.getString("recent_searches", "").orEmpty().split('\n').filter { it.isNotBlank() }
        set(v) = sp.edit().putString("recent_searches", v.take(10).joinToString("\n")).apply()

    var recentChannels: List<Int>
        get() = sp.getString("recent_channels", "").orEmpty().split(',').mapNotNull { it.toIntOrNull() }
        set(v) = sp.edit().putString("recent_channels", v.joinToString(",")).apply()


    /** Programme reminders on this TV, as JSON (see Reminder). */
    var remindersJson: String
        get() = sp.getString("reminders", "").orEmpty()
        set(v) = sp.edit().putString("reminders", v).apply()

    /** How far each recording was watched on this TV: {id: ms}, as JSON. */
    var recordingPlaces: String
        get() = sp.getString("recording_places", "").orEmpty()
        set(v) = sp.edit().putString("recording_places", v).apply()

    /** The audio track last picked on this TV ("language|mime|label"), matched on every channel. */
    var audioPreference: String?
        get() = sp.getString("audio_preference", null)
        set(v) = sp.edit().putString("audio_preference", v).apply()

    /** Closed captions: on or off for every channel on this TV. */
    var captionsOn: Boolean
        get() = sp.getBoolean("captions_on", false)
        set(v) = sp.edit().putBoolean("captions_on", v).apply()

    /** Live scores in Sports, on this TV. */
    var sportsScores: Boolean
        get() = sp.getBoolean("sports_scores", false)
        set(v) = sp.edit().putBoolean("sports_scores", v).apply()

    /** Whether to open the app again after an update: true when someone started it at the
     *  TV, false for a background update, null when unknown. */
    var reopenAfterUpdate: Boolean?
        get() = if (sp.contains("reopen_after_update")) sp.getBoolean("reopen_after_update", true) else null
        set(v) = sp.edit().apply { if (v == null) remove("reopen_after_update") else putBoolean("reopen_after_update", v) }.apply()

    /** How captions look on this TV; null follows Google TV's caption settings. */
    var captionLook: CaptionLook?
        get() = CaptionLook.decode(sp.getString("caption_look", null))
        set(v) = sp.edit().putString("caption_look", v?.encode()).apply()
}
