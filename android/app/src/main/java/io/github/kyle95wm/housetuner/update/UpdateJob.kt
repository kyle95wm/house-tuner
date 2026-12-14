package io.github.kyle95wm.housetuner.update

import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import android.content.Context
import android.os.Build
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import io.github.kyle95wm.housetuner.data.Api
import io.github.kyle95wm.housetuner.data.Net
import io.github.kyle95wm.housetuner.data.Prefs

/** Whether the app is on screen, for the background update job (this process only). */
object AppVisibility {
    @Volatile var onScreen = false
}

/**
 * How this TV can take an update without anyone pressing Install, sent to the server with
 * every call (X-Silent-Update) so the Devices page can show it:
 *  - "shizuku": through Shizuku (the Shield, Android 11).
 *  - "silent": Android 12+, and the app installed its current version itself.
 *  - "asks_once": Android 12+, but the current version came from Downloader or adb: the
 *    next in-app update asks once, later ones don't.
 *  - "needs_permission": Android 12+, and "install unknown apps" is off for House Tuner.
 *  - "shizuku_stopped": Shizuku is installed but not running (it stops when the TV restarts).
 *  - "shizuku_not_allowed": Shizuku runs, but House Tuner hasn't been allowed to use it.
 *  - "asks": Android 11 or older without Shizuku: every update asks.
 */
object UpdateAbility {
    @Volatile var current: String? = null

    private const val SHIZUKU_PACKAGE = "moe.shizuku.privileged.api"

    fun check(context: Context, shizuku: ShizukuInstaller, updater: Updater): String {
        val value = when {
            shizuku.granted() -> "shizuku"
            Build.VERSION.SDK_INT >= 31 && updater.canUpdateSilently() -> "silent"
            Build.VERSION.SDK_INT >= 31 && updater.canInstall() -> "asks_once"
            Build.VERSION.SDK_INT >= 31 -> "needs_permission"
            shizuku.running() -> "shizuku_not_allowed"
            installed(context, SHIZUKU_PACKAGE) -> "shizuku_stopped"
            else -> "asks"
        }
        current = value
        return value
    }

    private fun installed(context: Context, pkg: String): Boolean = runCatching {
        context.packageManager.getPackageInfo(pkg, 0)
        true
    }.getOrDefault(false)
}

/**
 * Checks for app updates about once an hour, also while the app is closed (the TV in
 * standby overnight), and installs one silently on a TV set to auto-update on the admin
 * page, when Android allows it without a confirmation (see [UpdateAbility]). Nothing is
 * opened afterwards: the TV stays as it was. While the app is on screen it does its own
 * checks (and waits for playback to stop), so this job leaves it alone.
 */
class UpdateJobService : JobService() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    override fun onStartJob(params: JobParameters): Boolean {
        scope.launch {
            try {
                runOnce(applicationContext)
            } catch (e: Exception) {
                Log.w("HouseTuner", "Background update check failed: ${e.message}")
            } finally {
                jobFinished(params, false)
            }
        }
        return true
    }

    override fun onStopJob(params: JobParameters): Boolean {
        scope.coroutineContext.cancelChildren()
        return true // try again later
    }

    companion object {
        private const val JOB_ID = 4712
        private const val EVERY_MS = 60 * 60 * 1000L

        /** Once is enough: the job survives app restarts, updates and reboots. */
        fun schedule(context: Context) {
            val js = context.getSystemService(JobScheduler::class.java) ?: return
            if (js.getPendingJob(JOB_ID) != null) return
            val job = JobInfo.Builder(JOB_ID, ComponentName(context, UpdateJobService::class.java))
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(EVERY_MS)
                .setPersisted(true)
                .build()
            runCatching { js.schedule(job) }.onFailure { Log.w("HouseTuner", "Couldn't schedule update checks: ${it.message}") }
        }

        suspend fun runOnce(context: Context) {
            if (AppVisibility.onScreen) return
            val prefs = Prefs(context)
            if (prefs.token == null) return // not paired yet
            val net = Net(context)
            val api = Api(net.server, prefs)
            val updater = Updater(context, net.server, prefs) { api.base }
            val shizuku = ShizukuInstaller(context.packageName)
            // Shizuku hands this process its binder a moment after it starts.
            withTimeoutOrNull(3_000) { while (!shizuku.running()) delay(200) }
            UpdateAbility.check(context, shizuku, updater)

            val r = api.latestRelease() ?: return // also tells the server what this TV can do
            if (!updater.isNewer(r) || !r.autoInstall) return
            val viaShizuku = shizuku.granted()
            if (!viaShizuku && !updater.canUpdateSilently()) return // would need someone to press Install
            Log.i("HouseTuner", "Installing ${r.versionName} in the background")
            val apk = updater.download(r) {}
            if (AppVisibility.onScreen) return // opened meanwhile: it takes over from here
            prefs.reopenAfterUpdate = false
            if (viaShizuku && shizuku.install(apk, reopen = false) == null) return
            if (updater.canUpdateSilently()) updater.install(apk, background = true)
        }
    }
}
