#!/usr/bin/env bash
# Publish an APK as a GitHub release of this repository, where House Tuner servers find
# app updates (APP_RELEASES_REPO in docker-compose.yml). Needs the GitHub CLI (gh), signed in.
#
#   build/release-apk.sh                    the newest APK in dist/
#   build/release-apk.sh dist/HouseTuner-1.2.0-50.apk
#
# The release is tagged v<versionName> on main as it is on GitHub, so push first: the APK
# must be built from exactly that code.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APK="${1:-$(ls -t "$REPO"/dist/HouseTuner-*-*.apk 2>/dev/null | head -1)}"
[ -n "$APK" ] && [ -f "$APK" ] || { echo "No APK found. Run build/build-apk.sh first." >&2; exit 1; }
NAME_CODE="$(basename "$APK" .apk)"
case "$NAME_CODE" in
  HouseTuner-*-[0-9]*) ;;
  *) echo "APK name must look like HouseTuner-<version>-<code>.apk" >&2; exit 1 ;;
esac
CODE="${NAME_CODE##*-}"
NAME="${NAME_CODE#HouseTuner-}"; NAME="${NAME%-*}"
TAG="v$NAME"

command -v gh >/dev/null || { echo "Install the GitHub CLI (gh) and run gh auth login first." >&2; exit 1; }
cd "$REPO"
VP=android/version.properties
if [ "$(grep '^versionCode=' "$VP" | cut -d= -f2)" != "$CODE" ] || [ "$(grep '^versionName=' "$VP" | cut -d= -f2)" != "$NAME" ]; then
  echo "$(basename "$APK") isn't the version in $VP: build it again." >&2; exit 1
fi
if [ -n "$(git status --porcelain)" ]; then
  echo "There are changes that aren't committed: commit and push them, then build again." >&2; exit 1
fi
git fetch -q origin main
if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
  echo "This checkout isn't the same as main on GitHub: push (or pull) first, then build again." >&2; exit 1
fi
if gh release view "$TAG" >/dev/null 2>&1; then
  echo "Release $TAG already exists: set a new versionName in $VP." >&2; exit 1
fi

echo "==> Publishing $(basename "$APK") as release $TAG"
gh release create "$TAG" "$APK" --target "$(git rev-parse HEAD)" --title "House Tuner $NAME" --generate-notes
echo "Done. House Tuner servers download it within 6 hours and offer it to their TVs."
