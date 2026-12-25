package io.github.kyle95wm.housetuner.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.tv.material3.Text
import kotlinx.coroutines.delay
import io.github.kyle95wm.housetuner.data.Channel
import io.github.kyle95wm.housetuner.data.Programme
import io.github.kyle95wm.housetuner.data.nowAndNext
import java.text.DateFormat
import java.util.Date

/** The current time in epoch seconds, ticking every 15 s (for progress bars). */
@Composable
fun rememberNowS(): Long {
    var now by remember { mutableLongStateOf(System.currentTimeMillis() / 1000) }
    LaunchedEffect(Unit) { while (true) { delay(15_000); now = System.currentTimeMillis() / 1000 } }
    return now
}

/** Now (epoch seconds), updated as each minute starts: for clocks and minutes left. */
@Composable
fun rememberMinuteS(): Long {
    var now by remember { mutableLongStateOf(System.currentTimeMillis() / 1000) }
    LaunchedEffect(Unit) {
        while (true) {
            delay(60_000 - System.currentTimeMillis() % 60_000 + 50)
            now = System.currentTimeMillis() / 1000
        }
    }
    return now
}

/** "42 min left" until [stopS] (rounded up), or null once it's over. */
fun minutesLeft(stopS: Long, nowS: Long): String? {
    val s = stopS - nowS
    return if (s <= 0) null else "${(s + 59) / 60} min left"
}

/** Now and next on [ch], fetching them if needed; (null, null) without a guide. */
@Composable
fun nowNextOf(vm: AppViewModel, ch: Channel?, nowS: Long): Pair<Programme?, Programme?> {
    val all by vm.nowNext.data.collectAsStateWithLifecycle()
    LaunchedEffect(ch?.id, nowS) { ch?.let { vm.nowNext.want(listOf(it)) } }
    return all[ch?.id ?: -1].nowAndNext(nowS)
}

fun clock(s: Long): String = DateFormat.getTimeInstance(DateFormat.SHORT).format(Date(s * 1000))

fun timeRange(p: Programme): String = "${clock(p.start)} – ${clock(p.stop)}"

@Composable
fun ProgressBar(fraction: Float, modifier: Modifier = Modifier, color: Color = Tuner.Head) {
    Box(modifier.height(5.dp).background(Color.Black.copy(alpha = 0.35f), RoundedCornerShape(3.dp))) {
        Box(Modifier.fillMaxHeight().fillMaxWidth(fraction).background(color, RoundedCornerShape(3.dp)))
    }
}

/** Title, episode, time, progress and (optionally) description of what's on now, then what's next. */
@Composable
fun NowNextDetails(now: Programme?, next: Programme?, nowS: Long, descriptionLines: Int, modifier: Modifier = Modifier, titleLines: Int = 2, compact: Boolean = false) {
    Column(modifier) {
        if (now == null && next == null) {
            Text("No programme information", color = Tuner.Muted, fontSize = 16.sp)
            return@Column
        }
        if (now != null) {
            Text("NOW", color = Tuner.Head, fontSize = 12.sp, fontWeight = FontWeight.Bold)
            if (titleLines == 1) {
                OneLine(now.title, scroll = true, color = Tuner.Text, fontSize = 21.sp, fontWeight = FontWeight.SemiBold)
            } else {
                Text(now.title, color = Tuner.Text, fontSize = 21.sp, fontWeight = FontWeight.SemiBold, maxLines = titleLines, overflow = TextOverflow.Ellipsis)
            }
            if (now.detail.isNotBlank()) OneLine(now.detail, scroll = true, color = Tuner.Text, fontSize = 15.sp)
            Spacer(Modifier.height(6.dp))
            Row {
                Text(timeRange(now), color = Tuner.Muted, fontSize = 14.sp, maxLines = 1)
                Spacer(Modifier.width(12.dp))
                Text("${((now.stop - nowS) / 60).coerceAtLeast(0)} min left", color = Tuner.Muted, fontSize = 14.sp, maxLines = 1, softWrap = false)
            }
            Spacer(Modifier.height(4.dp))
            ProgressBar(now.progress(nowS), Modifier.fillMaxWidth())
            if (descriptionLines > 0 && now.description.isNotBlank()) {
                Spacer(Modifier.height(8.dp))
                Text(now.description, color = Tuner.Muted, fontSize = 15.sp, maxLines = descriptionLines, overflow = TextOverflow.Ellipsis)
            }
        }
        if (next != null && compact) {
            Spacer(Modifier.height(8.dp))
            Row {
                Text("NEXT  ", color = Tuner.Head, fontSize = 15.sp, fontWeight = FontWeight.Bold)
                OneLine("${clock(next.start)} · ${next.title}", scroll = true, color = Tuner.Text, fontSize = 15.sp)
            }
        } else if (next != null) {
            Spacer(Modifier.height(12.dp))
            Text("NEXT", color = Tuner.Head, fontSize = 12.sp, fontWeight = FontWeight.Bold)
            Row {
                Text(clock(next.start), color = Tuner.Muted, fontSize = 16.sp)
                Spacer(Modifier.width(10.dp))
                OneLine(next.title + (if (next.detail.isNotBlank()) " · ${next.detail}" else ""), scroll = true, color = Tuner.Text, fontSize = 16.sp)
            }
        }
    }
}
