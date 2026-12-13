# House Tuner R8 rules. Libraries (Media3, OkHttp, Compose) ship their own consumer rules.
# Keep line numbers so crash reports stay readable.
-keepattributes SourceFile,LineNumberTable
-renamesourcefileattribute SourceFile

# kotlinx.serialization: keep generated serializers for our API models.
-keepclassmembers @kotlinx.serialization.Serializable class io.github.kyle95wm.housetuner.** {
    *** Companion;
    *** INSTANCE;
    kotlinx.serialization.KSerializer serializer(...);
}
-keepclasseswithmembers class io.github.kyle95wm.housetuner.** {
    kotlinx.serialization.KSerializer serializer(...);
}

# Shizuku: the updater calls Shizuku.newProcess by reflection.
-keep class rikka.shizuku.Shizuku { *; }
-keep class rikka.shizuku.ShizukuRemoteProcess { *; }

# Keep exception class names readable in the TV event log (admin page) and logcat.
-keepnames class * extends java.lang.Throwable
