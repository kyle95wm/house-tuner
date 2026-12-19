package io.github.kyle95wm.housetuner.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.tv.material3.Text

@Composable
fun LoadingScreen() {
    Box(Modifier.fillMaxSize().background(Tuner.PanelSolid), contentAlignment = Alignment.Center) {
        Text("House Tuner", color = Tuner.Head, fontSize = 40.sp, fontWeight = FontWeight.Bold)
    }
}

@Composable
fun PairingScreen(state: Screen.Pairing, server: String, checkCode: String?, onChangeServer: (() -> Unit)?) {
    Box(Modifier.fillMaxSize().background(Tuner.PanelSolid), contentAlignment = Alignment.Center) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center,
            modifier = Modifier.widthIn(max = 760.dp),
        ) {
            Text("House Tuner", color = Tuner.Head, fontSize = 40.sp, fontWeight = FontWeight.Bold)
            Spacer(Modifier.height(24.dp))
            Text("Pair this TV", color = Tuner.Text, fontSize = 26.sp)
            Spacer(Modifier.height(28.dp))
            Box(
                Modifier.background(Tuner.Row, RoundedCornerShape(16.dp)).padding(horizontal = 48.dp, vertical = 20.dp),
            ) {
                Text(
                    state.code ?: "· · ·",
                    color = Tuner.Head,
                    fontSize = 72.sp,
                    fontWeight = FontWeight.Bold,
                    fontFamily = FontFamily.Monospace,
                    letterSpacing = 6.sp,
                )
            }
            Spacer(Modifier.height(28.dp))
            Text(
                "On a computer, open $server/admin, go to TVs, " +
                    "and approve this code. This screen moves on by itself.",
                color = Tuner.Muted,
                fontSize = 18.sp,
                textAlign = TextAlign.Center,
            )
            checkCode?.let {
                Spacer(Modifier.height(16.dp))
                Text(
                    "Check code $it: the admin page should show the same check code next to this TV.",
                    color = Tuner.Muted, fontSize = 18.sp, textAlign = TextAlign.Center,
                )
            }
            onChangeServer?.let {
                Spacer(Modifier.height(20.dp))
                TunerButton("Choose another server", onClick = it)
            }
            state.message?.let {
                Spacer(Modifier.height(20.dp))
                Text(it, color = Tuner.Error, fontSize = 16.sp, textAlign = TextAlign.Center)
            }
        }
    }
}
