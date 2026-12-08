#!/bin/zsh
set -e
TASK_JAVA=${JAVA_HOME:-/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home}
TASK_SDK=${ANDROID_HOME:?Set ANDROID_HOME}
TASK_DIR="${0:A:h}"
mkdir -p "$TASK_DIR/build/classes"
"$TASK_JAVA/bin/javac" -source 8 -target 8 -Xlint:-options -cp "$TASK_SDK/platforms/android-35/android.jar" -d "$TASK_DIR/build/classes" "$TASK_DIR"/src/dev/mopu/multiscreen/*.java
JAVA_HOME="$TASK_JAVA" "$TASK_SDK/build-tools/35.0.1/d8" --lib "$TASK_SDK/platforms/android-35/android.jar" --output "$TASK_DIR/build" "$TASK_DIR"/build/classes/dev/mopu/multiscreen/*.class
"$TASK_SDK/build-tools/35.0.1/aapt2" compile --dir "$TASK_DIR/res" -o "$TASK_DIR/build/resources.zip"
"$TASK_SDK/build-tools/35.0.1/aapt2" link -o "$TASK_DIR/build/unsigned.apk" --manifest "$TASK_DIR/AndroidManifest.xml" -I "$TASK_SDK/platforms/android-35/android.jar" "$TASK_DIR/build/resources.zip"
python3 - "$TASK_DIR" <<'PY'
import sys,zipfile,pathlib
p=pathlib.Path(sys.argv[1])/'build'
with zipfile.ZipFile(p/'unsigned.apk','a',compression=zipfile.ZIP_DEFLATED) as z:z.write(p/'classes.dex','classes.dex')
PY
JAVA_HOME="$TASK_JAVA" "$TASK_SDK/build-tools/35.0.1/apksigner" sign --ks "${MOPU_SIGNING_KEY:?Set MOPU_SIGNING_KEY to existing bridge key}" --ks-pass "${MOPU_SIGNING_PASS:?Set MOPU_SIGNING_PASS, e.g. env:KEYSTORE_PASSWORD}" --out "$TASK_DIR/build/bridge.apk" "$TASK_DIR/build/unsigned.apk"
JAVA_HOME="$TASK_JAVA" "$TASK_SDK/build-tools/35.0.1/apksigner" verify "$TASK_DIR/build/bridge.apk"
