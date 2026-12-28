package io.github.kyle95wm.housetuner.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.setValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.tv.material3.Text
import kotlinx.coroutines.delay

@Composable
internal fun Dialog(content: @Composable () -> Unit) {
    Box(Modifier.fillMaxSize().background(Color(0x99000000)), contentAlignment = Alignment.Center) {
        Box(Modifier.widthIn(max = 720.dp).background(Tuner.PanelSolid, RoundedCornerShape(16.dp)).padding(36.dp)) {
            content()
        }
    }
}

/** Every stream of a provider is in use: take one over (if this TV's priority allows) or cancel. */
@Composable
fun TakeoverDialog(prompt: TakeoverPrompt, onTakeOver: (String) -> Unit, onCancel: () -> Unit) {
    BackHandler(onBack = onCancel)
    val first = remember { FocusRequester() }
    LaunchedEffect(prompt) { delay(40); runCatching { first.requestFocus() } }
    val full = prompt.full
    val allowed = full.inUse.filter { it.canTakeOver }
    Dialog {
        Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text("All ${full.maxStreams} ${full.source} streams are in use", color = Tuner.Head, fontSize = 24.sp, fontWeight = FontWeight.Bold)
            if (full.inUse.isEmpty() && full.external > 0) {
                Text("Another app or device is using this ${full.source} account. Try again when it stops.",
                    color = Tuner.Text, fontSize = 17.sp)
            } else {
                Text("To watch ${prompt.channel.name}, one of these has to stop:", color = Tuner.Text, fontSize = 17.sp)
            }
            Spacer(Modifier.height(4.dp))
            for (h in full.inUse) {
                val what = "${h.device} · ${h.channel}"
                if (h.canTakeOver) {
                    TunerButton(
                        "Take over $what",
                        { onTakeOver(h.leaseId) },
                        if (h == allowed.firstOrNull()) Modifier.focusRequester(first) else Modifier,
                    )
                } else {
                    Text("$what  (higher priority than this TV)", color = Tuner.Muted, fontSize = 16.sp,
                        modifier = Modifier.padding(horizontal = 20.dp, vertical = 10.dp))
                }
            }
            Spacer(Modifier.height(4.dp))
            TunerButton("Cancel", onCancel, if (allowed.isEmpty()) Modifier.focusRequester(first) else Modifier)
        }
    }
}

/** Nobody has pressed a button for hours: it stops in [secondsLeft]. The activity takes the
 *  button that answers, so there's nothing here to focus. */
@Composable
fun IdleWarning(secondsLeft: Int) {
    Dialog {
        Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Text("Still watching?", color = Tuner.Head, fontSize = 26.sp, fontWeight = FontWeight.Bold)
            Text("Press any button to keep watching", color = Tuner.Text, fontSize = 20.sp)
            Text("Stops in ${secondsLeft / 60}:${"%02d".format(secondsLeft % 60)}", color = Tuner.Muted, fontSize = 17.sp)
        }
    }
}

/** A reminded programme is starting: watch it, or not. */
@Composable
fun ReminderDialog(r: io.github.kyle95wm.housetuner.data.Reminder, onWatch: () -> Unit, onDismiss: () -> Unit) {
    BackHandler(onBack = onDismiss)
    val first = remember { FocusRequester() }
    LaunchedEffect(r) { delay(40); runCatching { first.requestFocus() } }
    // It switches by itself when the programme starts, and never in less than 10 s, so there's
    // time to say Not now (a reminder shown late, the TV having been off, counts 10 s).
    val switchAt = remember(r) { maxOf(r.start, io.github.kyle95wm.housetuner.data.ServerClock.nowS() + REMINDER_COUNTDOWN_S) }
    val watch by rememberUpdatedState(onWatch)
    var now by remember(r) { mutableLongStateOf(io.github.kyle95wm.housetuner.data.ServerClock.nowS()) }
    LaunchedEffect(r) {
        while (true) {
            now = io.github.kyle95wm.housetuner.data.ServerClock.nowS()
            if (now >= switchAt) { watch(); break }
            delay(250)
        }
    }
    val left = (switchAt - now).coerceAtLeast(0)
    Dialog {
        Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Text(if (r.start > now + 30) "Starting soon" else if (r.start < now - 120) "Started ${(now - r.start) / 60} min ago" else "Starting now",
                color = Tuner.Head, fontSize = 22.sp, fontWeight = FontWeight.Bold)
            Text(r.title, color = Tuner.Text, fontSize = 26.sp, fontWeight = FontWeight.Bold)
            Text("${clock(r.start)} – ${clock(r.stop)} on ${r.channelName}", color = Tuner.Muted, fontSize = 17.sp)
            Text("Switching to ${r.channelName} in ${left / 60}:${"%02d".format(left % 60)}", color = Tuner.Text, fontSize = 19.sp)
            Spacer(Modifier.height(4.dp))
            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                TunerButton("Watch now", onWatch, Modifier.focusRequester(first))
                TunerButton("Not now", onDismiss)
            }
        }
    }
}

private const val REMINDER_COUNTDOWN_S = 10L

/** "Update available": shown in the middle of the screen at launch, or from the HUD's Update button. */
@Composable
fun UpdateDialog(state: UpdateState, onInstall: () -> Unit, onLater: () -> Unit) {
    val busy = state is UpdateState.Downloading || state is UpdateState.Installing
    BackHandler { if (!busy) onLater() }
    val first = remember { FocusRequester() }
    LaunchedEffect(state::class) { delay(40); runCatching { first.requestFocus() } }
    val release = when (state) {
        is UpdateState.Available -> state.release
        is UpdateState.Downloading -> state.release
        is UpdateState.Installing -> state.release
        is UpdateState.Failed -> state.release
        UpdateState.None -> return
    }
    Dialog {
        Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Text("Update available", color = Tuner.Head, fontSize = 26.sp, fontWeight = FontWeight.Bold)
            Text(
                "House Tuner ${release.versionName} (${release.versionCode}) is ready. " +
                    "This TV has ${io.github.kyle95wm.housetuner.BuildConfig.VERSION_NAME} (${io.github.kyle95wm.housetuner.BuildConfig.VERSION_CODE}).",
                color = Tuner.Text, fontSize = 17.sp,
            )
            when (state) {
                is UpdateState.Downloading -> Text("Downloading… ${state.percent}%", color = Tuner.Text, fontSize = 18.sp)
                is UpdateState.Installing -> Text("Installing… the app restarts when it's done.", color = Tuner.Text, fontSize = 18.sp)
                is UpdateState.Failed -> Text(state.message, color = Tuner.Error, fontSize = 17.sp)
                else -> Unit
            }
            if (!busy) {
                androidx.compose.foundation.layout.Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    TunerButton(if (state is UpdateState.Failed) "Try again" else "Install now", onInstall, Modifier.focusRequester(first))
                    TunerButton("Later", onLater)
                }
            }
        }
    }
}
