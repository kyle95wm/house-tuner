#!/usr/bin/env bash
# Build the House Tuner release APK inside Docker (no Android SDK needed on this Mac).
#
#   build/build-apk.sh            build with the current version
#   build/build-apk.sh --bump     increase versionCode by 1 first (do this for every release)
#   build/build-apk.sh --publish  also publish it as a GitHub release (build/release-apk.sh)
#
# Output: dist/HouseTuner-<versionName>-<versionCode>.apk
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
SECRETS="${HOUSETUNER_SECRETS:-$HOME/HouseTuner-secrets}"
IMAGE="housetuner-android-builder:latest"
BUMP=0
PUBLISH=0
for arg in "$@"; do
  case "$arg" in
    --bump) BUMP=1 ;;
    --publish) PUBLISH=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [ ! -f "$SECRETS/keystore.properties" ]; then
  echo "Missing $SECRETS/keystore.properties: the release signing key." >&2
  echo "Restore it from your backup. Do NOT create a new one, or updates will fail on the TVs." >&2
  exit 1
fi

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "Building $IMAGE (first time only, several minutes)..."
  docker build --platform linux/amd64 -t "$IMAGE" -f "$REPO/build/android-builder.Dockerfile" "$REPO/build"
fi

VP="$REPO/android/version.properties"
if [ "$BUMP" = 1 ]; then
  code=$(grep '^versionCode=' "$VP" | cut -d= -f2)
  sed -i '' "s/^versionCode=.*/versionCode=$((code + 1))/" "$VP"
  echo "versionCode $code -> $((code + 1))"
fi
CODE=$(grep '^versionCode=' "$VP" | cut -d= -f2)
NAME=$(grep '^versionName=' "$VP" | cut -d= -f2)

# The limit keeps a build that runs short of memory from taking Docker's other containers with it.
run() {
  docker run --rm --platform linux/amd64 --memory 6g --memory-swap 6g \
    -v "$REPO/android:/work" \
    -v housetuner-gradle-cache:/gradle-cache \
    -v "$SECRETS:/secrets:ro" \
    "$IMAGE" "$@"
}

if [ ! -x "$REPO/android/gradlew" ]; then
  echo "Creating Gradle wrapper..."
  run gradle --no-daemon -q wrapper --gradle-version 8.14.3 --distribution-type bin
fi

# The code check and the shrinking each need a lot of memory, so one after the other.
gradle() {
  run ./gradlew --no-daemon --console=plain --max-workers=1 \
    -Dorg.gradle.jvmargs="-Xmx2g -Dfile.encoding=UTF-8" -Pkotlin.compiler.execution.strategy=in-process "$@"
}
gradle assembleRelease -x lintVitalAnalyzeRelease -x lintVitalReportRelease -x lintVitalRelease
gradle lintVitalRelease

mkdir -p "$REPO/dist"
OUT="$REPO/dist/HouseTuner-$NAME-$CODE.apk"
cp "$REPO/android/app/build/outputs/apk/release/app-release.apk" "$OUT"
echo "Built $OUT ($(du -h "$OUT" | cut -f1))"

if [ "$PUBLISH" = 1 ]; then
  "$REPO/build/release-apk.sh" "$OUT"
fi
