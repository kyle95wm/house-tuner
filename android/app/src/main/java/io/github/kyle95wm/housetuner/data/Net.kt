package io.github.kyle95wm.housetuner.data

import android.annotation.SuppressLint
import android.content.Context
import okhttp3.OkHttpClient
import java.security.KeyStore
import java.security.cert.CertificateException
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManagerFactory
import javax.net.ssl.X509TrustManager

/** The server gave a certificate other than the one this TV chose to trust. */
class CertificateChanged : CertificateException("The server's certificate has changed")

/**
 * HTTP clients:
 *  - [server]: talks only to the House Tuner server and trusts ONLY its certificate: the
 *    ones built into the app (res/raw/housetuner_server.pem and housetuner_standby.pem, copied from the
 *    servers by deploy/fetch-cert.sh), or, for an app that finds its own server, the one
 *    that server gave when it was chosen (see [Servers]).
 *  - [public]: providers' streams and channel logos, with normal certificate checks.
 *  - [probe]: only for finding servers on the network (see [ServerFinder]).
 */
class Net(context: Context, private val prefs: Prefs = Prefs(context)) {
    val server: OkHttpClient

    /** Secure sockets that accept any certificate, to read the one a server gives (see
     *  [ServerFinder]). Set up with [probe]. */
    var probeSockets: javax.net.ssl.SSLSocketFactory? = null
        private set
    val public: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(8, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .followRedirects(true)
        .followSslRedirects(true)
        .build()

    init {
        val builder = OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(20, TimeUnit.SECONDS)
        if (Servers.findsItsOwn) {
            val pinned = PinnedTrust { Servers.pinnedCert(prefs) }
            val ssl = SSLContext.getInstance("TLS").apply { init(null, arrayOf(pinned), null) }
            // The certificate itself is checked, byte for byte, so its addresses needn't match.
            builder.sslSocketFactory(ssl.socketFactory, pinned).hostnameVerifier { _, _ -> true }
        } else {
            val trustManager = builtInTrust(context)
            val ssl = SSLContext.getInstance("TLS").apply { init(null, arrayOf(trustManager), null) }
            builder.sslSocketFactory(ssl.socketFactory, trustManager)
        }
        server = builder.build()
    }

    /** Trusts any certificate. Only for saying hello to servers while looking for them. */
    val probe: OkHttpClient by lazy {
        val any = TrustAny()
        val ssl = SSLContext.getInstance("TLS").apply { init(null, arrayOf(any), null) }
        probeSockets = ssl.socketFactory
        OkHttpClient.Builder()
            .sslSocketFactory(ssl.socketFactory, any)
            .hostnameVerifier { _, _ -> true }
            .connectTimeout(2, TimeUnit.SECONDS)
            .readTimeout(3, TimeUnit.SECONDS)
            .build()
    }
}

/** The main server's certificate and the backup's, built into the app (each for its own address). */
@SuppressLint("DiscouragedApi") // looked up by name: apps that find their own server have none
private fun builtInTrust(context: Context): X509TrustManager {
    val keyStore = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
        load(null, null)
        for (name in listOf("housetuner_server", "housetuner_standby")) {
            val id = context.resources.getIdentifier(name, "raw", context.packageName)
            if (id == 0) continue
            val cert = context.resources.openRawResource(id).use { CertificateFactory.getInstance("X.509").generateCertificate(it) }
            setCertificateEntry(name, cert)
        }
    }
    val tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
    tmf.init(keyStore)
    return tmf.trustManagers.filterIsInstance<X509TrustManager>().first()
}

/** Accepts exactly one certificate, read each time a connection is made (so choosing a
 *  server takes effect at once). */
@SuppressLint("CustomX509TrustManager")
private class PinnedTrust(private val pinned: () -> ByteArray?) : X509TrustManager {
    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
        val want = pinned() ?: throw CertificateException("No server chosen yet")
        val got = chain?.firstOrNull()?.encoded ?: throw CertificateException("No certificate")
        if (!got.contentEquals(want)) throw CertificateChanged()
    }

    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) =
        throw CertificateException("Not used")

    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
}

/** Accepts any certificate: only for the probe, which sends nothing private. */
@SuppressLint("CustomX509TrustManager", "TrustAllX509TrustManager")
private class TrustAny : X509TrustManager {
    override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) = Unit
    override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) =
        throw CertificateException("Not used")
    override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
}
