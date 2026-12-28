package io.github.kyle95wm.housetuner.data

import android.os.Build
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.Response
import okhttp3.RequestBody.Companion.toRequestBody
import io.github.kyle95wm.housetuner.BuildConfig
import java.io.IOException
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/** An HTTP error from the server. [reason] is the server's machine-readable reason, if any. */
class ApiException(val code: Int, val reason: String?, message: String?, val detail: JsonObject? = null) :
    IOException("HTTP $code${reason?.let { " ($it)" } ?: ""}${message?.let { ": $it" } ?: ""}")

val json = Json {
    ignoreUnknownKeys = true
    explicitNulls = false
    encodeDefaults = true
}

class Api(private val client: OkHttpClient, private val prefs: Prefs) {
    /** The main server first, then the backup (used only while the main one can't be reached). */
    private val servers: List<String> get() = Servers.list(prefs)
    @Volatile private var active = 0
    private val jsonType = "application/json".toMediaType()

    /** The server in use now ("" before a server has been chosen). */
    val base: String get() = servers.getOrElse(active) { servers.firstOrNull().orEmpty() }
    val onBackup: Boolean get() = active != 0

    /** Called when the chosen server gives a different certificate from the one this TV
     *  trusts (only for apps that find their own server). */
    var onCertificateChanged: (() -> Unit)? = null

    /** Since when (elapsedRealtime) no request has reached a server; 0 while they do. */
    @Volatile private var unreachableSince = 0L

    /** How long the server has gone without answering anything, in ms (0: it answers). */
    fun unreachableForMs(): Long =
        unreachableSince.takeIf { it > 0 }?.let { android.os.SystemClock.elapsedRealtime() - it } ?: 0L

    /** Called with true when the app moves to the backup server, false when it's back on the main one. */
    var onServerChanged: ((Boolean) -> Unit)? = null

    private fun use(index: Int) {
        if (index == active) return
        active = index
        EventLog.add(if (index == 0) "Back on the main server" else "Main server unreachable: using the backup server")
        onServerChanged?.invoke(index != 0)
    }

    /** Does the main server answer? Used while on the backup, to move back. */
    suspend fun mainServerUp(): Boolean = withContext(Dispatchers.IO) {
        runCatching {
            client.newCall(Request.Builder().url(servers[0] + "/healthz").build()).execute().use { it.isSuccessful }
        }.getOrDefault(false)
    }

    fun useMainServer() = use(0)

    /**
     * One request, to the server in use. If it can't be reached, the other server is tried and,
     * if it answers, used from then on. The backup refuses streams while the main server is up
     * ("standby"): then the app moves back to the main server.
     */
    private suspend fun call(method: String, path: String, body: String? = null, auth: Boolean = true): String {
        val first = active
        try {
            return callOn(first, method, path, body, auth)
        } catch (e: ApiException) {
            if (e.code == 503 && e.reason == "standby" && first != 0) {
                use(0)
                return callOn(0, method, path, body, auth)
            }
            throw e
        } catch (e: IOException) {
            if (servers.size < 2) throw e
            val other = if (first == 0) 1 else 0
            val text = try {
                callOn(other, method, path, body, auth)
            } catch (answered: ApiException) {
                // The other server is there, it just said no (say, a heartbeat for a stream it
                // doesn't know): use it, and let the caller deal with its answer.
                if (answered.reason == "standby") throw e // the backup thinks the main one is up
                use(other)
                throw answered
            } catch (_: IOException) {
                throw e // neither answers: report the first problem
            }
            use(other)
            return text
        }
    }

    /** Waits on the server up to 25 s, so it needs a longer read timeout than other calls. */
    private val listenClient: OkHttpClient by lazy { client.newBuilder().readTimeout(40, java.util.concurrent.TimeUnit.SECONDS).build() }

    /**
     * Send to TV: wait for something sent from /watch, on the server in use (heartbeats and
     * polls do the switching between servers). Null when nothing came in time: ask again.
     */
    suspend fun listen(): RemoteCommand? =
        json.decodeFromString(ListenResponse.serializer(), callOn(active, "GET", "/api/v1/devices/listen", null, true, listenClient)).command

    private suspend fun callOn(index: Int, method: String, path: String, body: String?, auth: Boolean, http: OkHttpClient = client): String =
        withContext(Dispatchers.IO) {
            val url = servers.getOrNull(index) ?: throw IOException("No server chosen yet")
            val builder = Request.Builder()
                .url(url + path)
                .header("X-App-Version", "${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})")
                .header("X-App-Package", BuildConfig.APPLICATION_ID)
            localIp()?.let { builder.header("X-Local-IP", it) }
            io.github.kyle95wm.housetuner.update.UpdateAbility.current?.let { builder.header("X-Silent-Update", it) }
            if (auth) prefs.token?.let { builder.header("Authorization", "Bearer $it") }
            val reqBody: RequestBody? = body?.toRequestBody(jsonType)
                ?: if (method == "PUT" || method == "POST") ByteArray(0).toRequestBody(null) else null
            builder.method(method, reqBody)
            val response = try {
                http.newCall(builder.build()).await()
            } catch (e: IOException) {
                if (generateSequence<Throwable>(e) { it.cause }.any { it is CertificateChanged }) onCertificateChanged?.invoke()
                else if (unreachableSince == 0L) unreachableSince = android.os.SystemClock.elapsedRealtime()
                throw e
            }
            unreachableSince = 0L
            response.use { r ->
                val text = r.body?.string().orEmpty()
                if (!r.isSuccessful) {
                    var reason: String? = null
                    var message: String? = null
                    var detailObj: JsonObject? = null
                    runCatching {
                        val detail = json.parseToJsonElement(text).jsonObject["detail"]
                        if (detail is JsonObject) {
                            detailObj = detail
                            reason = detail["reason"]?.jsonPrimitive?.content
                            message = detail["message"]?.jsonPrimitive?.content
                        }
                    }
                    throw ApiException(r.code, reason, message, detailObj)
                }
                text
            }
        }

    /**
     * Runs the call, cancelled with the coroutine. A blocking execute() would carry on after
     * its coroutine was cancelled: an abandoned tune could then be granted on the server
     * after the one that replaced it, and end the newer stream as "replaced".
     */
    @OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class) // resume(value, onCancellation)
    private suspend fun Call.await(): Response = suspendCancellableCoroutine { cont ->
        cont.invokeOnCancellation { cancel() }
        enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                if (cont.isActive) cont.resumeWithException(e)
            }

            override fun onResponse(call: Call, response: Response) {
                // Cancelled just as the answer came: close it so the connection isn't leaked.
                cont.resume(response) { _: Throwable -> response.close() }
            }
        })
    }

    suspend fun register(): RegisterResponse {
        val req = RegisterRequest(
            deviceId = prefs.deviceId,
            claimSecret = prefs.claimSecret,
            model = deviceModel().take(100),
            androidVersion = Build.VERSION.RELEASE.take(20),
            appVersion = BuildConfig.VERSION_NAME,
            certCheck = Servers.checkCode(prefs).orEmpty(),
        )
        val text = call("POST", "/api/v1/devices/register", json.encodeToString(RegisterRequest.serializer(), req), auth = false)
        return json.decodeFromString(RegisterResponse.serializer(), text)
    }

    /** Returns the raw JSON too, so it can be cached for instant start-up. */
    suspend fun lineup(): Pair<Lineup, String> {
        val text = call("GET", "/api/v1/lineup")
        // Big (every channel): not on the main thread, where it would freeze the picture.
        return withContext(Dispatchers.Default) { json.decodeFromString(Lineup.serializer(), text) } to text
    }

    /** The newest published app, or null if none (204). */
    suspend fun latestRelease(): AppRelease? {
        val text = call("GET", "/api/v1/app/latest")
        return if (text.isBlank()) null else json.decodeFromString(AppRelease.serializer(), text)
    }

    /** What's on now and next on [ids] (channels without a guide are left out). */
    suspend fun nowNext(ids: Collection<Int>): NowNextResponse =
        json.decodeFromString(NowNextResponse.serializer(), call("GET", "/api/v1/epg/now-next?channels=${ids.joinToString(",")}"))

    suspend fun searchProgrammes(q: String): SearchResponse =
        json.decodeFromString(SearchResponse.serializer(), call("GET", "/api/v1/epg/search?limit=40&q=" + java.net.URLEncoder.encode(q, "UTF-8")))

    /** Programmes on [ids] overlapping [startS, endS) (epoch seconds). */
    suspend fun grid(ids: Collection<Int>, startS: Long, endS: Long): GridResponse =
        json.decodeFromString(GridResponse.serializer(), call("GET", "/api/v1/epg/grid?channels=${ids.joinToString(",")}&start=$startS&end=$endS"))

    /** Live channels other devices are watching (an older server without it: none). */
    suspend fun watching(): List<Watching> = try {
        json.decodeFromString(WatchingResponse.serializer(), call("GET", "/api/v1/streams/watching")).channels
    } catch (e: ApiException) {
        if (e.code == 404 || e.code == 422) emptyList() else throw e
    }


    suspend fun lineupVersion(): VersionResponse =
        json.decodeFromString(VersionResponse.serializer(), call("GET", "/api/v1/lineup/version"))

    /**
     * Ask for a stream slot. Throws ApiException 409 (provider full: see [fullDetail]),
     * or 403 (the TV to take over has a higher priority). A takeover can take up to
     * ~12 s: the server waits for the other TV to stop first.
     */
    suspend fun tune(channelId: Int, takeoverLeaseId: String? = null, catchup: Catchup? = null, second: Boolean = false): TuneResponse {
        val body = json.encodeToString(
            TuneRequest.serializer(),
            TuneRequest(channelId, takeoverLeaseId = takeoverLeaseId, catchupStart = catchup?.start, catchupEnd = catchup?.stop,
                catchupTitle = catchup?.title.orEmpty(), second = second),
        )
        return json.decodeFromString(TuneResponse.serializer(), call("POST", "/api/v1/streams/tune", body))
    }

    /** Keep a stream slot. Throws ApiException 410 (ended: reason/by in detail) or 404 (unknown). */
    suspend fun heartbeat(leaseId: String): HeartbeatResponse {
        val events = EventLog.unsent()
        val body = buildString {
            append("{\"device_time_ms\":").append(System.currentTimeMillis())
            if (events.isNotEmpty()) append(",\"events\":").append(eventsJson(events))
            append("}")
        }
        val text = deliveringEvents(events) { call("POST", "/api/v1/streams/$leaseId/heartbeat", body) }
        return json.decodeFromString(HeartbeatResponse.serializer(), text)
    }

    /** Sends events when nothing is playing (no heartbeat to carry them). */
    suspend fun sendEvents() {
        val events = EventLog.unsent()
        if (events.isEmpty()) return
        val body = "{\"device_time_ms\":${System.currentTimeMillis()},\"events\":${eventsJson(events)}}"
        deliveringEvents(events) { call("POST", "/api/v1/streams/events", body) }
    }

    private fun eventsJson(events: List<EventLog.Event>): String = events.joinToString(",", "[", "]") {
        "{\"seq\":${it.seq},\"t\":${it.timeMs},\"text\":${kotlinx.serialization.json.JsonPrimitive(it.text)}}"
    }

    /** Runs [send], which carries [events]; any answer from the server (even an error) means it got them. */
    private suspend fun deliveringEvents(events: List<EventLog.Event>, send: suspend () -> String): String {
        val upTo = events.lastOrNull()?.seq ?: return send()
        try {
            return send().also { EventLog.sent(upTo) }
        } catch (e: ApiException) {
            EventLog.sent(upTo)
            throw e
        }
    }

    /**
     * Paused live TV: ask the server to record the channel from now on this lease, so play
     * resumes from the pause on any channel (GET …/shift/index.m3u8). Not recording is an
     * answer, not an error: an older server (404/405 for the route), a lease it doesn't know,
     * or one it can't record (409: catch-up, direct mode, disk full).
     */
    suspend fun pause(leaseId: String): PauseResult = try {
        val r = json.decodeFromString(PauseResponse.serializer(), call("POST", "/api/v1/streams/$leaseId/pause"))
        PauseResult(r.recording, r.maxS, r.startedAtMs, why = if (r.recording) null else "the server didn't start recording")
    } catch (e: ApiException) {
        if (e.code == 404 || e.code == 405 || e.code == 409 || e.code == 501) {
            PauseResult(false, why = e.detail?.get("message")?.jsonPrimitive?.content ?: e.reason ?: "HTTP ${e.code}")
        } else {
            throw e
        }
    }

    fun fullDetail(e: ApiException): SourceFull? =
        e.detail?.let { runCatching { json.decodeFromJsonElement(SourceFull.serializer(), it) }.getOrNull() }

    suspend fun release(leaseId: String) {
        call("DELETE", "/api/v1/streams/$leaseId")
    }

    /** Returns the lineup's version with the change in it. */
    suspend fun setFavourite(groupId: Int, channelId: Int, on: Boolean): Int =
        json.decodeFromString(
            VersionResponse.serializer(),
            call(if (on) "PUT" else "DELETE", "/api/v1/favourites/$groupId/channels/$channelId"),
        ).version

    suspend fun renameFavouriteGroup(groupId: Int, name: String) {
        call("PATCH", "/api/v1/favourites/$groupId", json.encodeToString(RenameRequest.serializer(), RenameRequest(name)))
    }

    suspend fun deleteFavouriteGroup(groupId: Int) {
        call("DELETE", "/api/v1/favourites/$groupId")
    }

    suspend fun moveFavouriteGroup(groupId: Int, delta: Int) {
        call("POST", "/api/v1/favourites/$groupId/move", json.encodeToString(MoveRequest.serializer(), MoveRequest(delta)))
    }

    suspend fun moveFavouriteChannel(groupId: Int, channelId: Int, delta: Int) {
        call(
            "POST",
            "/api/v1/favourites/$groupId/channels/$channelId/move",
            json.encodeToString(MoveRequest.serializer(), MoveRequest(delta)),
        )
    }

    // ---- recordings (made and kept by the server)

    suspend fun recordings(): Recordings =
        json.decodeFromString(Recordings.serializer(), call("GET", "/api/v1/recordings"))

    /** Throws ApiException 409 "clash" when that's more at once than the provider sends: ask,
     *  then send it again with [RecordRequest.anyway]. */
    suspend fun record(r: RecordRequest): Recording =
        json.decodeFromString(RecordResponse.serializer(), call("POST", "/api/v1/recordings", json.encodeToString(RecordRequest.serializer(), r))).recording

    /** Start one earlier or later, and end it earlier or later. Throws 409 "clash" as [record] does. */
    suspend fun changeTimes(id: Int, r: TimesRequest): Recording =
        json.decodeFromString(RecordResponse.serializer(), call("POST", "/api/v1/recordings/$id/times", json.encodeToString(TimesRequest.serializer(), r))).recording

    /** Cancel one that's coming up, or end one being made (what it has is kept). */
    suspend fun stopRecording(id: Int) { call("POST", "/api/v1/recordings/$id/stop") }

    suspend fun deleteRecording(id: Int) { call("DELETE", "/api/v1/recordings/$id") }

    fun recordingUrl(id: Int): String = "$base/api/v1/recordings/$id/index.m3u8"

    /** The sports hub: games on now and over the next two days, the best 3 channels of each. */
    suspend fun sports(): SportsResponse =
        json.decodeFromString(SportsResponse.serializer(), call("GET", "/api/v1/sports?airings=3&calendar=1"))

    suspend fun sportsScores(): SportsScores =
        json.decodeFromString(SportsScores.serializer(), call("GET", "/api/v1/sports/scores"))

    fun badgeUrl(name: String): String = "$base/api/v1/sports/badges/$name"

    /** One game with every channel showing it. */
    suspend fun sportsGame(id: String): SportsGame =
        json.decodeFromString(SportsGame.serializer(), call("GET", "/api/v1/sports/games/" + java.net.URLEncoder.encode(id, "UTF-8")))

    /** A channel showing a game didn't start here (so the others try it last for a while), or did. */
    suspend fun reportChannel(id: Int, working: Boolean) {
        call("POST", "/api/v1/sports/channels/$id", json.encodeToString(ChannelReport.serializer(), ChannelReport(working)))
    }

    suspend fun followTeam(name: String, sport: String) {
        call("POST", "/api/v1/sports/teams", json.encodeToString(FollowRequest.serializer(), FollowRequest(name, sport)))
    }

    suspend fun unfollowTeam(id: Int) {
        call("DELETE", "/api/v1/sports/teams/$id")
    }

    suspend fun createFavouriteGroup(name: String, sourceId: Int): Int {
        val body = json.encodeToString(NewGroupRequest.serializer(), NewGroupRequest(name, sourceId))
        return json.decodeFromString(NewGroupResponse.serializer(), call("POST", "/api/v1/favourites", body)).id
    }
}

/** "Google TV Streamer", not "Google Google TV Streamer". */
fun deviceModel(): String =
    if (Build.MODEL.startsWith(Build.MANUFACTURER, ignoreCase = true)) Build.MODEL
    else "${Build.MANUFACTURER} ${Build.MODEL}".trim()

/** This TV's LAN address (the server behind Docker can't see it), e.g. 192.168.1.50. */
fun localIp(): String? = runCatching {
    java.net.NetworkInterface.getNetworkInterfaces().toList()
        .filter { it.isUp && !it.isLoopback && !it.isVirtual }
        .flatMap { it.inetAddresses.toList() }
        .firstOrNull { it is java.net.Inet4Address && it.isSiteLocalAddress }
        ?.hostAddress
}.getOrNull()
