package io.github.kyle95wm.housetuner.update

import android.content.pm.PackageManager
import android.os.SystemClock
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import rikka.shizuku.Shizuku
import java.io.File
import kotlin.coroutines.resume

/**
 * Silent installs through Shizuku, when the TV runs it (the Shield: Android 11 has no
 * other way to update without a confirmation screen).
 *
 * Shizuku runs commands with shell rights, and `pm install` as the shell needs no
 * confirmation. The same command reopens the app afterwards, which an app can't do for
 * itself from the background. Anything missing (Shizuku not installed or not running,
 * permission refused) and the caller falls back to the normal installer.
 */
class ShizukuInstaller(private val packageName: String) {

    /** Shizuku is installed and running (it must be restarted after a reboot without root). */
    fun running(): Boolean = runCatching { Shizuku.pingBinder() && !Shizuku.isPreV11() }.getOrDefault(false)

    /** Shizuku is running and already lets House Tuner install (no prompt needed). */
    fun granted(): Boolean = running() && runCatching { Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED }.getOrDefault(false)

    /** Ask Shizuku for permission if needed: the user allows House Tuner once, on the TV. */
    suspend fun ensurePermission(): Boolean {
        if (!running()) return false
        if (Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED) return true
        if (Shizuku.shouldShowRequestPermissionRationale()) return false // refused for good
        return withTimeoutOrNull(120_000) {
            suspendCancellableCoroutine { cont ->
                val listener = object : Shizuku.OnRequestPermissionResultListener {
                    override fun onRequestPermissionResult(requestCode: Int, grantResult: Int) {
                        if (requestCode != REQUEST_CODE) return
                        Shizuku.removeRequestPermissionResultListener(this)
                        if (cont.isActive) cont.resume(grantResult == PackageManager.PERMISSION_GRANTED)
                    }
                }
                Shizuku.addRequestPermissionResultListener(listener)
                cont.invokeOnCancellation { Shizuku.removeRequestPermissionResultListener(listener) }
                Shizuku.requestPermission(REQUEST_CODE)
            }
        } ?: false
    }

    /**
     * Install [apk] and (with [reopen]) open the app again. Returns null on success (usually
     * the app is replaced before this returns), or what went wrong.
     */
    suspend fun install(apk: File, reopen: Boolean = true): String? = withContext(Dispatchers.IO) {
        // The update kills this app, and the command with it, before "am start" can run.
        // So first allow the app to reopen itself (UpdatedReceiver does it afterwards).
        runCatching { newProcess(arrayOf("appops", "set", packageName, "SYSTEM_ALERT_WINDOW", "allow")).waitFor() }
        val cmd = "pm install -r -i $packageName -S ${apk.length()}" +
            if (reopen) " && am start -n $packageName/.ui.MainActivity" +
                " --el ${UpdatedReceiver.EXTRA_UPDATED_AT} ${SystemClock.elapsedRealtime()}" else ""
        val p = newProcess(arrayOf("sh", "-c", cmd))
        p.outputStream.use { out -> apk.inputStream().use { it.copyTo(out) } }
        val output = p.inputStream.bufferedReader().readText() + p.errorStream.bufferedReader().readText()
        val code = p.waitFor()
        if (code == 0 && output.contains("Success")) null else output.lines().firstOrNull { it.isNotBlank() } ?: "pm exited $code"
    }

    /** Shizuku.newProcess is private in API 13 but still the simplest way to run a command. */
    private fun newProcess(cmd: Array<String>): Process {
        val m = Shizuku::class.java.getDeclaredMethod(
            "newProcess", Array<String>::class.java, Array<String>::class.java, String::class.java,
        )
        m.isAccessible = true
        return m.invoke(null, cmd, null, null) as Process
    }

    private companion object {
        const val REQUEST_CODE = 4711
    }
}
