#!/usr/bin/env bash
# Builds riftlive.apk without Gradle: aapt2 + javac + d8 + zipalign + apksigner.
set -e
cd "$(dirname "$0")"

BT="$(pwd)/sdk/android-16"
PLAT="$(pwd)/sdk/android-35/android.jar"
JDK="${RIFT_JDK:-$(dirname "$(command -v javac || echo /nonexistent/javac)")}"
KS="riftlive.jks"
PASS="${RIFT_KS_PASS:-riftlive}"

rm -rf build
mkdir -p build/classes build/dex

if [ ! -f "$KS" ]; then
  "$JDK/keytool" -genkeypair -keystore "$KS" -alias rift -keyalg RSA -keysize 2048 \
    -validity 10000 -storepass "$PASS" -keypass "$PASS" \
    -dname "CN=Rift Live, O=Adham, C=US" >/dev/null 2>&1
  echo "created signing key $KS"
fi

"$JDK/javac" --release 8 -nowarn -classpath "$PLAT" -d build/classes $(find src -name '*.java')
"$JDK/jar" cf build/classes.jar -C build/classes .

"$BT/aapt2.exe" compile --dir res -o build/res.zip
"$BT/aapt2.exe" link -o build/base.apk -I "$PLAT" --manifest AndroidManifest.xml build/res.zip

"$JDK/java" -cp "$BT/lib/d8.jar" com.android.tools.r8.D8 --lib "$PLAT" \
  --min-api 24 --output build/dex build/classes.jar

python - <<'PY'
import zipfile
with zipfile.ZipFile('build/base.apk') as src, zipfile.ZipFile('build/unsigned.apk', 'w') as dst:
    for info in src.infolist():
        item = zipfile.ZipInfo(info.filename, date_time=info.date_time)
        item.compress_type = info.compress_type
        item.external_attr = info.external_attr
        dst.writestr(item, src.read(info.filename))
    dst.write('build/dex/classes.dex', 'classes.dex', compress_type=zipfile.ZIP_DEFLATED)
PY

"$BT/zipalign.exe" -p -f 4 build/unsigned.apk build/aligned.apk
"$JDK/java" -jar "$BT/lib/apksigner.jar" sign --ks "$KS" --ks-pass "pass:$PASS" \
  --key-pass "pass:$PASS" --ks-key-alias rift --min-sdk-version 24 \
  --out riftlive.apk build/aligned.apk

ls -la riftlive.apk
