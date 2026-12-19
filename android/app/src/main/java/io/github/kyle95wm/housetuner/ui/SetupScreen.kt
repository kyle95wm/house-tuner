package io.github.kyle95wm.housetuner.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.platform.LocalSoftwareKeyboardController
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.tv.material3.Text
import kotlinx.coroutines.delay
import io.github.kyle95wm.housetuner.R

/**
 * First launch of an app built without a server address: find the household's server on the
 * network, or type its address. Choosing one goes on to the pairing code.
 */
@Composable
fun SetupScreen(state: Screen.Setup, vm: AppViewModel) {
    val appName = androidx.compose.ui.res.stringResource(R.string.app_name)
    var address by rememberSaveable { mutableStateOf("") }
    val keyboard = LocalSoftwareKeyboardController.current
    val first = remember { FocusRequester() }
    val field = remember { FocusRequester() }
    val connect = remember { FocusRequester() }
    LaunchedEffect(state.found.isEmpty(), state.searching) {
        delay(60)
        // Focus a found server, else Connect: focusing the address box would open the keyboard.
        runCatching { if (state.found.isNotEmpty()) first.requestFocus() else if (!state.searching) connect.requestFocus() }
    }

    if (state.fromMain) androidx.activity.compose.BackHandler { vm.leaveSetup() }

    Box(Modifier.fillMaxSize().background(Tuner.PanelSolid), contentAlignment = Alignment.Center) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(14.dp),
            modifier = Modifier.widthIn(max = 820.dp),
        ) {
            Text(appName, color = Tuner.Head, fontSize = 40.sp, fontWeight = FontWeight.Bold)
            Text("Find your server", color = Tuner.Text, fontSize = 26.sp)
            Text(
                if (state.fromMain)
                    "Pick this TV's server below, or type its new address, and it carries on as before. " +
                        "Picking a different server means approving this TV again there. Back returns to watching."
                else
                    "The server is the computer that runs $appName for your home. " +
                        "Pick it below, or type its address: the same numbers you typed in Downloader.",
                color = Tuner.Muted, fontSize = 18.sp, textAlign = TextAlign.Center,
            )
            Spacer(Modifier.height(4.dp))

            if (state.searching) Text("Looking on this network…", color = Tuner.Text, fontSize = 18.sp)
            state.found.forEachIndexed { i, s ->
                TunerButton(
                    s.url.removePrefix("https://").removeSuffix(":${io.github.kyle95wm.housetuner.data.Servers.PORT}") +
                        (if (state.fromMain && vm.isThisTvsServer(s)) "  ·  this TV's server" else "") +
                        (if (s.backup) "  (backup server)" else "") + (if (s.version.isNotEmpty()) "  ·  server ${s.version}" else ""),
                    onClick = { vm.chooseServer(s) },
                    modifier = if (i == 0) Modifier.focusRequester(first) else Modifier,
                )
            }
            if (!state.searching) TunerButton("Look again", onClick = { vm.findServers() })

            Spacer(Modifier.height(6.dp))
            Row(verticalAlignment = Alignment.CenterVertically) {
                BasicTextField(
                    value = address,
                    onValueChange = { address = it.take(60) },
                    singleLine = true,
                    textStyle = TextStyle(color = Tuner.Text, fontSize = 22.sp),
                    cursorBrush = SolidColor(Tuner.Head),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri, imeAction = ImeAction.Go),
                    keyboardActions = KeyboardActions(onGo = { keyboard?.hide(); vm.connectTo(address) }),
                    modifier = Modifier.width(420.dp).focusRequester(field)
                        .onPreviewKeyEvent { ev ->
                            // OK opens the keyboard when it's let go (see the search box).
                            if (ev.key == Key.DirectionCenter) {
                                if (ev.type == KeyEventType.KeyUp) keyboard?.show()
                                true
                            } else false
                        }
                        .background(Tuner.Row, RoundedCornerShape(10.dp)).padding(horizontal = 16.dp, vertical = 12.dp),
                    decorationBox = { inner ->
                        if (address.isEmpty()) Text("Address, e.g. 192.168.1.20", color = Tuner.Muted, fontSize = 22.sp)
                        inner()
                    },
                )
                Spacer(Modifier.width(12.dp))
                TunerButton("Connect", onClick = { keyboard?.hide(); vm.connectTo(address) }, Modifier.focusRequester(connect))
            }

            state.message?.let { Text(it, color = Tuner.Error, fontSize = 16.sp, textAlign = TextAlign.Center) }
        }
    }
}
