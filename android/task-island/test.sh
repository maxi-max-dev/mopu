#!/bin/zsh
set -eu
TASK_JAVA=${JAVA_HOME:-/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home}
TASK_DIR="${0:A:h}"
mkdir -p "$TASK_DIR/build/test-classes"
"$TASK_JAVA/bin/javac" -source 8 -target 8 -Xlint:-options -d "$TASK_DIR/build/test-classes" \
  "$TASK_DIR/src/dev/mopu/multiscreen/PauseState.java" "$TASK_DIR/tests/PauseStateTest.java"
"$TASK_JAVA/bin/java" -cp "$TASK_DIR/build/test-classes" dev.mopu.multiscreen.PauseStateTest
