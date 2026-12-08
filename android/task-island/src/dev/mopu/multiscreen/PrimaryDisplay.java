package dev.mopu.multiscreen;

import android.accessibilityservice.AccessibilityService;
import android.content.Context;
import android.graphics.Point;
import android.hardware.display.DisplayManager;
import android.os.Bundle;
import android.view.Display;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;
import java.util.ArrayList;
import java.util.List;
import org.json.JSONArray;
import org.json.JSONObject;

/** Whole-phone broker operations have a fixed display. Caller permission is enforced by Bridge. */
final class PrimaryDisplay {
    static JSONObject call(Bridge bridge, String method, String arg) throws Exception {
        final int id = Display.DEFAULT_DISPLAY;
        AccessibilityService service = Access.live;
        if (service == null) throw new IllegalStateException("accessibility disconnected");
        Display display = bridge.getContext().getSystemService(DisplayManager.class).getDisplay(id);
        Point size = new Point();
        display.getRealSize(size);
        JSONObject result = new JSONObject().put("display", display.getDisplayId()).put("width", size.x)
            .put("height", size.y).put("rotation", display.getRotation());
        List<AccessibilityWindowInfo> windows = service.getWindowsOnAllDisplays().get(id);
        if (windows == null) throw new IllegalStateException("primary windows unavailable");
        JSONArray nodes = new JSONArray();
        List<AccessibilityNodeInfo> refs = new ArrayList<>();
        AccessibilityNodeInfo editor = null;
        String foreground = null;
        for (AccessibilityWindowInfo window : windows) {
            if (window.getDisplayId() != id || window.getType() == AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY) continue;
            AccessibilityNodeInfo root = window.getRoot();
            if (root == null) continue;
            if (foreground == null && (window.isFocused() || window.isActive()) && root.getPackageName() != null)
                foreground = root.getPackageName().toString();
            if (method.equals("primary_tree")) bridge.walk(root, nodes, refs, 0);
            if (method.equals("primary_text") && window.getType() == AccessibilityWindowInfo.TYPE_APPLICATION) {
                AccessibilityNodeInfo candidate = root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
                if (candidate != null && candidate.isEditable() && candidate.isEnabled() && candidate.isVisibleToUser()) {
                    if (editor != null) throw new IllegalStateException("ambiguous primary editor");
                    editor = candidate;
                }
            }
        }
        if (method.equals("primary_text")) {
            if (editor == null || editor.isPassword()) throw new IllegalStateException("no visible primary editor");
            String value = new JSONObject(arg).getString("text");
            String previous = editor.getText() == null || editor.isShowingHintText() ? "" : editor.getText().toString();
            int a = editor.getTextSelectionStart(), b = editor.getTextSelectionEnd();
            if (a < 0 || b < 0) a = b = previous.length();
            if (Math.max(a,b) > previous.length()) throw new IllegalStateException("selection changed");
            String inserted = previous.substring(0,Math.min(a,b)) + value + previous.substring(Math.max(a,b));
            Bundle data = new Bundle();
            data.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, inserted);
            if (!editor.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, data)) throw new IllegalStateException("text refused");
            int caret = Math.min(a,b) + value.length();
            Bundle selection = new Bundle();
            selection.putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, caret);
            selection.putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, caret);
            editor.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selection);
            result.put("dispatched", true);
        } else if (method.equals("primary_tree")) result.put("nodes", nodes);
        if (foreground != null) result.put("package", foreground);
        return result;
    }
}
