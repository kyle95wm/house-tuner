package io.github.kyle95wm.housetuner.data

import android.util.Base64
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import kotlinx.serialization.Serializable
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import io.github.kyle95wm.housetuner.BuildConfig
import java.net.InetSocketAddress
import java.net.Socket
import java.security.MessageDigest
import java.security.cert.X509Certificate

/**
 * Which server this TV uses, and how it comes to trust it.
 *
 * Built with a server address (HOME_SERVER_URL in gradle.properties), the app uses that
 * server and the backup, and trusts only the certificates built into it (res/raw).
 *
 * Built without one (the app other households install), the TV finds the server itself: it
 * looks for it on the network, or someone types its address. It trusts the certificate that
 * server gives it from then on, and only that one. Before the TV is approved, the TV and the
 * admin page both show that certificate's check code, so someone can see they match.
 */
object Servers {
    const val PORT = 8787

    /** True when the server is found on the network rather than built into the app. */
    val findsItsOwn: Boolean get() = BuildConfig.SERVER_URL.isBlank()

    /** The servers to use, main first. */
    fun list(prefs: Prefs): List<String> =
        if (findsItsOwn) listOfNotNull(prefs.serverUrl)
        else listOf(BuildConfig.SERVER_URL, BuildConfig.STANDBY_URL).map { it.trim().trimEnd('/') }.filter { it.isNotEmpty() }

    /** "4F2A-91C3": the first 8 hex digits of the certificate's SHA-256, as the server's
     *  admin page shows it (server/app/tls.py check_code). */
    fun checkCode(der: ByteArray): String {
        val hex = MessageDigest.getInstance("SHA-256").digest(der).take(4).joinToString("") { "%02X".format(it) }
        return hex.substring(0, 4) + "-" + hex.substring(4)
    }

    /** The check code of the chosen server's certificate, or null. */
    fun checkCode(prefs: Prefs): String? = pinnedCert(prefs)?.let { checkCode(it) }

    /** The ports to look on: the usual one, and the chosen server's if it's another. */
    fun portsToTry(prefs: Prefs): List<Int> =
        (listOf(PORT) + listOfNotNull(prefs.serverUrl?.let { runCatching { it.toHttpUrl().port }.getOrNull() })).distinct()

    fun pinnedCert(prefs: Prefs): ByteArray? =
        prefs.serverCert?.let { runCatching { Base64.decode(it, Base64.NO_WRAP) }.getOrNull() }

    /** "192.168.1.20", "192.168.1.20:8787" or "https://…" -> "https://192.168.1.20:8787". */
    fun normalise(input: String): String? {
        var t = input.trim().trimEnd('/')
        if (t.isEmpty()) return null
        t = t.removePrefix("https://").removePrefix("http://")
        val host = t.substringBefore('/').trim()
        if (host.isEmpty() || host.any { it.isWhitespace() }) return null
        val withPort = if (':' in host) host else "$host:$PORT"
        return "https://$withPort"
    }
}

@Serializable
private data class Hello(
    val service: String = "", val version: String = "", val role: String = "", val check: String = "",
    /** Other apps' servers this one also serves (so their TVs can use it too). */
    val also: List<String> = emptyList(),
)

/** A server that answered on the network. [certDer] is the certificate it gave. */
data class FoundServer(val url: String, val version: String, val backup: Boolean, val certDer: ByteArray) {
    val check: String get() = Servers.checkCode(certDer)
    val host: String get() = url.removePrefix("https://").substringBefore(':')
}

/** Looks for servers. [probe] trusts any certificate: it's only used to say hello and to see
 *  which certificate a server gives, never to send anything private. */
class ServerFinder(private val net: Net) {
    private val probe: OkHttpClient get() = net.probe

    /** Why the last [hello] found nothing, in a few words (shown when an address was typed). */
    @Volatile var lastProblem: String? = null
        private set

    /** Asks [url] who it is. Null if nothing there is our server (see [lastProblem]). */
    suspend fun hello(url: String): FoundServer? = withContext(Dispatchers.IO) {
        try {
            probe.newCall(Request.Builder().url("$url/api/v1/hello").build()).execute().use { r ->
                if (!r.isSuccessful) return@use fail("it answered ${r.code}")
                // Read from the connection itself: OkHttp only lists certificates it could
                // check against an authority, and this server's signs its own.
                val cert = certificateOf(url) ?: return@use fail("it gave no certificate")
                val h = json.decodeFromString(Hello.serializer(), r.body?.string().orEmpty())
                if (h.service != "housetuner" && "housetuner" !in h.also) return@use fail("something else answered there")
                lastProblem = null
                FoundServer(url, h.version, h.role == "standby", cert.encoded)
            }
        } catch (e: Exception) {
            fail(e.javaClass.simpleName + (e.message?.let { ": $it" } ?: ""))
        }
    }

    /** The certificate the server at [url] gives, read from a secure connection to it. */
    private fun certificateOf(url: String): X509Certificate? {
        val u = url.toHttpUrl()
        val factory = net.probeSockets ?: return null
        return (factory.createSocket() as javax.net.ssl.SSLSocket).use { sock ->
            sock.connect(InetSocketAddress(u.host, u.port), 2000)
            sock.soTimeout = 3000
            sock.startHandshake()
            sock.session.peerCertificates.firstOrNull() as? X509Certificate
        }
    }

    private fun fail(why: String): FoundServer? {
        lastProblem = why
        android.util.Log.w("ServerFinder", why)
        return null
    }

    /** Every server on this TV's part of the network (the same first three numbers of its
     *  address), on any of [ports], main servers first. Takes a few seconds. */
    suspend fun scan(ports: List<Int> = listOf(Servers.PORT)): List<FoundServer> = coroutineScope {
        val ip = localIp() ?: return@coroutineScope emptyList()
        val prefix = ip.substringBeforeLast('.')
        val gate = Semaphore(48)
        (1..254).flatMap { n -> ports.map { port -> "$prefix.$n" to port } }.map { (host, port) ->
            async(Dispatchers.IO) {
                gate.withPermit {
                    val open = runCatching {
                        Socket().use { it.connect(InetSocketAddress(host, port), 400); true }
                    }.getOrDefault(false)
                    if (open) hello("https://$host:$port") else null
                }
            }
        }.awaitAll().filterNotNull().sortedWith(compareBy({ it.backup }, { it.host }, { it.url }))
    }

    /** The server whose certificate is [cert], if it now answers somewhere other than
     *  [current] on this network: the same server, moved to another address. */
    suspend fun findMoved(cert: ByteArray, current: String, ports: List<Int>): FoundServer? =
        scan(ports).firstOrNull { it.certDer.contentEquals(cert) && it.url != current }
}
