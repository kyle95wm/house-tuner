package io.github.kyle95wm.housetuner.update

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.net.Uri
import android.os.Build
import android.os.SystemClock
import android.provider.Settings
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import io.github.kyle95wm.housetuner.BuildConfig
import io.github.kyle95wm.housetuner.data.AppRelease
import io.github.kyle95wm.housetuner.data.Prefs
import io.github.kyle95wm.housetuner.ui.IntroState
import java.io.File
import java.io.IOException
import java.security.MessageDigest

/**
 * Downloads a published APK from our server and hands it to Android's installer.
 *
 * Safety: the download uses the pinned-HTTPS client, its size and SHA-256 must match what
 * the server announced, and Android itself refuses an update not signed with our key.
 */
class Updater(
    private val context: Context,
    private val client: OkHttpClient,
    private val prefs: Prefs,
    private val baseUrl: () -> String, // the server in use (main or backup)
) {
    private val dir = File(context.cacheDir, "updates")

    fun isNewer(r: AppRelease) = r.versionCode > BuildConfig.VERSION_CODE

    /** Android 8+ asks the user once per app to allow installing other apps. */
    fun canInstall(): Boolean =
        Build.VERSION.SDK_INT < 26 || context.packageManager.canRequestPackageInstalls()

    /**
     * Android 12+ lets an app update itself without asking, once it installed the current
     * version itself (it's the "installer of record"). A first install from Downloader or adb
     * isn't: that TV's first in-app update asks, and later ones don't.
     */
    fun canUpdateSilently(): Boolean {
        if (Build.VERSION.SDK_INT < 31 || !canInstall()) return false
        return runCatching {
            context.packageManager.getInstallSourceInfo(context.packageName).installingPackageName == context.packageName
        }.getOrDefault(false)
    }

    fun permissionIntent(): Intent =
        Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}"))

    suspend fun download(r: AppRelease, onProgress: (Int) -> Unit): File = withContext(Dispatchers.IO) {
        dir.mkdirs()
        // The background update job and the on-screen Install can download at the same time
        // (each with its own Updater): each writes its own file, and only leftovers an hour
        // old are cleared, never a file the other one is writing or installing.
        val hourAgo = System.currentTimeMillis() - 3_600_000L
        dir.listFiles()?.forEach { if (it.lastModified() < hourAgo) it.delete() }
        val out = File(dir, "HouseTuner-${r.versionCode}-${System.nanoTime()}.apk")
        val req = Request.Builder()
            .url(baseUrl() + r.url)
            .apply { prefs.token?.let { header("Authorization", "Bearer $it") } }
            .build()
        val digest = MessageDigest.getInstance("SHA-256")
        try {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("The server said ${resp.code}")
                val body = resp.body ?: throw IOException("Empty download")
                var done = 0L
                var lastPct = -1
                body.byteStream().use { input ->
                    out.outputStream().use { output ->
                        val buf = ByteArray(64 * 1024)
                        while (true) {
                            val n = input.read(buf)
                            if (n < 0) break
                            output.write(buf, 0, n)
                            digest.update(buf, 0, n)
                            done += n
                            val pct = if (r.size > 0) (done * 100 / r.size).toInt() else 0
                            if (pct != lastPct) { lastPct = pct; onProgress(pct) }
                        }
                    }
                }
                if (done != r.size) throw IOException("Download incomplete ($done of ${r.size} bytes)")
            }
            val sha = digest.digest().joinToString("") { "%02x".format(it) }
            if (!sha.equals(r.sha256, ignoreCase = true)) {
                throw IOException("The download is damaged (checksum mismatch)")
            }
        } catch (e: Throwable) {
            out.delete() // a failed download isn't kept (each has its own name)
            throw e
        }
        out
    }

    /**
     * Starts the install. The result arrives in [InstallReceiver]. [background]: nobody is
     * at the TV (the update job), so an install that would need confirming is dropped
     * rather than putting a confirmation screen over whatever is on.
     */
    fun install(apk: File, background: Boolean = false) {
        val installer = context.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
            setAppPackageName(context.packageName)
            // Android 12+: once this app installed itself, later updates need no confirmation.
            if (Build.VERSION.SDK_INT >= 31) setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        }
        val id = installer.createSession(params)
        installer.openSession(id).use { session ->
            session.openWrite("base.apk", 0, apk.length()).use { out ->
                apk.inputStream().use { it.copyTo(out) }
                session.fsync(out)
            }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
            val done = Intent(context, InstallReceiver::class.java).putExtra(InstallReceiver.EXTRA_BACKGROUND, background)
            val pi = PendingIntent.getBroadcast(context, id, done, flags)
            session.commit(pi.intentSender)
        }
    }

    companion object {
        /** Install failures, for the UI (null = none). */
        val installError = MutableStateFlow<String?>(null)
    }
}

/** Android's answer to an install: ask the user to confirm, or report a failure. */
class InstallReceiver : BroadcastReceiver() {
    companion object {
        const val EXTRA_BACKGROUND = "background"
    }

    override fun onReceive(context: Context, intent: Intent) {
        when (val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                if (intent.getBooleanExtra(EXTRA_BACKGROUND, false)) {
                    val session = intent.getIntExtra(PackageInstaller.EXTRA_SESSION_ID, -1)
                    if (session >= 0) runCatching { context.packageManager.packageInstaller.abandonSession(session) }
                    return
                }
                @Suppress("DEPRECATION")
                val confirm = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT) ?: return
                context.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                if (AppVisibility.onScreen) IntroState.ownScreen = true
            }
            PackageInstaller.STATUS_SUCCESS -> Unit // the app is replaced and restarted
            else -> {
                val msg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)
                Updater.installError.value = when (status) {
                    PackageInstaller.STATUS_FAILURE_ABORTED -> "The update was cancelled"
                    PackageInstaller.STATUS_FAILURE_CONFLICT,
                    PackageInstaller.STATUS_FAILURE_INCOMPATIBLE -> "This update isn't signed with the same key as the installed app"
                    PackageInstaller.STATUS_FAILURE_STORAGE -> "Not enough storage space for the update"
                    else -> "The update failed${msg?.let { ": $it" } ?: ""}"
                }
            }
        }
    }
}

/** After an update started on screen, open the app again. It waits for OK before playing. */
class UpdatedReceiver : BroadcastReceiver() {
    companion object {
        /** On the intent that opens the app after an update: when ([SystemClock.elapsedRealtime]). */
        const val EXTRA_UPDATED_AT = "updated_at"

        /** Whether an update has just opened the app. Android can reuse the intent when somebody
         *  comes back to the app much later, so an old one doesn't count. */
        fun opened(intent: Intent): Boolean {
            val at = intent.getLongExtra(EXTRA_UPDATED_AT, -1)
            return at >= 0 && SystemClock.elapsedRealtime() - at in 0..5 * 60_000L
        }
    }

    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_MY_PACKAGE_REPLACED) return
        // Updated in the background (the TV in standby, or another app on screen): leave it.
        // Unset (an update started by a version before 0.9.7): reopen, as those did.
        val prefs = Prefs(context)
        val reopen = prefs.reopenAfterUpdate
        prefs.reopenAfterUpdate = null
        if (reopen == false) return
        val launch = context.packageManager.getLeanbackLaunchIntentForPackage(context.packageName)
            ?: context.packageManager.getLaunchIntentForPackage(context.packageName)
            ?: return
        launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK).putExtra(EXTRA_UPDATED_AT, SystemClock.elapsedRealtime())
        runCatching { context.startActivity(launch) }
    }
}
