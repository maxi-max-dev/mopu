package dev.mopu.multiscreen;

import android.accessibilityservice.AccessibilityService;
import android.app.KeyguardManager;
import android.graphics.Point;
import android.graphics.Rect;
import android.hardware.display.DisplayManager;
import android.os.Bundle;
import android.os.PowerManager;
import android.os.SystemClock;
import android.view.Display;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import org.json.JSONArray;
import org.json.JSONObject;

/** Display-0-only navigation. No generic gestures, intents, or key injection. */
final class ScopeDisplay {
    private static final int LIMIT = 501;
    private static final int JOURNAL = 24;
    private static final ArrayDeque<String> visits = new ArrayDeque<>();
    private static long sequence, watchUntil;
    private static String lastPackage;
    private static String journal;

    static synchronized void reset() {
        watchUntil = 0;
        sequence = 0;
        visits.clear();
        lastPackage = null;
        journal = UUID.randomUUID().toString();
    }

    static synchronized void watch(Access service, AccessibilityEvent event) {
        if (SystemClock.elapsedRealtime() > watchUntil ||
            (event.getEventType() != AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED &&
             event.getEventType() != AccessibilityEvent.TYPE_WINDOWS_CHANGED)) return;
        // Window IDs, unlike event package alone, keep other displays out.
        List<AccessibilityWindowInfo> windows = service.getWindowsOnAllDisplays().get(Display.DEFAULT_DISPLAY);
        if (windows == null) return;
        for (AccessibilityWindowInfo w : windows) {
            if (w.getId() != event.getWindowId() || w.getType() != AccessibilityWindowInfo.TYPE_APPLICATION ||
                !(w.isActive() || w.isFocused())) continue;
            AccessibilityNodeInfo root = w.getRoot();
            if (root != null && root.getPackageName() != null) visit(root.getPackageName().toString());
        }
    }

    private static void visit(String pkg) {
        if (!pkg.equals(lastPackage)) {
            lastPackage = pkg;
            sequence++;
            visits.addLast(pkg);
            if (visits.size() > JOURNAL) visits.removeFirst();
        }
    }

    static synchronized JSONObject call(Bridge bridge, String method, String arg) throws Exception {
        Access service = Access.live;
        if (service == null) throw new IllegalStateException("accessibility disconnected");
        KeyguardManager keyguard = bridge.getContext().getSystemService(KeyguardManager.class);
        PowerManager power = bridge.getContext().getSystemService(PowerManager.class);
        if (!power.isInteractive() || keyguard.isKeyguardLocked()) throw new IllegalStateException("primary locked/asleep");
        Capture capture = new Capture(bridge, service);
        watchUntil = SystemClock.elapsedRealtime() + 130000;
        if (capture.pkg != null) visit(capture.pkg);
        capture.data.put("journal", journal).put("window_seq", sequence);
        capture.data.put("visits", new JSONArray(visits));
        String fingerprint = android.util.Base64.encodeToString(MessageDigest.getInstance("SHA-256")
            .digest(capture.data.toString().getBytes(StandardCharsets.UTF_8)), android.util.Base64.NO_WRAP);
        capture.data.put("snapshot", fingerprint);
        if (method.equals("scope_tree")) return capture.data;
        JSONObject cmd = new JSONObject(arg);
        if (!capture.safe || !capture.complete || !fingerprint.equals(cmd.getString("snapshot")) ||
            !cmd.getString("package").equals(capture.pkg)) return refused("主屏窗口或控件已变化");
        String verb = cmd.getString("verb");
        int i = cmd.getInt("node");
        if (i == -1 && (verb.equals("back") || verb.equals("home"))) {
            // Global navigation is used only with the active focused display-0 app.
            return result(service.performGlobalAction(verb.equals("back") ?
                AccessibilityService.GLOBAL_ACTION_BACK : AccessibilityService.GLOBAL_ACTION_HOME));
        }
        if (i < 0 || i >= capture.refs.size()) return refused("目标控件已失效");
        AccessibilityNodeInfo node = capture.refs.get(i);
        if (!node.isEnabled() || !node.isVisibleToUser() || node.isPassword()) return refused("控件不可用");
        if (verb.equals("tap") && node.isClickable()) {
            return result(node.performAction(AccessibilityNodeInfo.ACTION_CLICK));
        }
        if (verb.equals("swipe") && node.isScrollable()) {
            AccessibilityNodeInfo.AccessibilityAction action;
            switch (cmd.getString("value")) {
                case "up": action = AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_DOWN; break;
                case "down": action = AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_UP; break;
                case "left": action = AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_RIGHT; break;
                case "right": action = AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_LEFT; break;
                default: return refused("未知滑动方向");
            }
            if (node.getActionList().contains(action)) return result(node.performAction(action.getId()));
            // Generic forward/backward is safe as semantic vertical scrolling.
            if (cmd.getString("value").equals("up")) return result(node.performAction(AccessibilityNodeInfo.ACTION_SCROLL_FORWARD));
            if (cmd.getString("value").equals("down")) return result(node.performAction(AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD));
            return refused("控件未提供该方向的滚动动作");
        }
        if ((verb.equals("text") || verb.equals("enter")) && node.isFocused() && node.isEditable()) {
            if (verb.equals("enter")) {
                if (android.os.Build.VERSION.SDK_INT < 30 ||
                    !node.getActionList().contains(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER))
                    return refused("搜索框未提供键盘提交动作");
                return result(node.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.getId()));
            }
            Bundle data = new Bundle();
            data.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, cmd.getString("value"));
            return result(node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, data));
        }
        return refused("此控件不支持已核验的导航动作");
    }

    private static JSONObject result(boolean ok) throws Exception {
        return ok ? new JSONObject().put("display", 0).put("dispatched", true) : refused("控件拒绝此动作");
    }

    private static JSONObject refused(String why) throws Exception {
        return new JSONObject().put("display", 0).put("dispatched", false).put("reason", why);
    }

    private static final class Capture {
        final JSONObject data = new JSONObject();
        final JSONArray nodes = new JSONArray();
        final List<AccessibilityNodeInfo> refs = new ArrayList<>();
        boolean safe = true, complete = true;
        String pkg;

        Capture(Bridge bridge, Access service) throws Exception {
            Display display = bridge.getContext().getSystemService(DisplayManager.class).getDisplay(Display.DEFAULT_DISPLAY);
            Point size = new Point();
            display.getRealSize(size);
            List<AccessibilityWindowInfo> windows = service.getWindowsOnAllDisplays().get(Display.DEFAULT_DISPLAY);
            if (windows == null) throw new IllegalStateException("primary windows unavailable");
            JSONArray windowIds = new JSONArray();
            AccessibilityNodeInfo app = null;
            for (AccessibilityWindowInfo window : windows) {
                AccessibilityNodeInfo root = window.getRoot();
                int type = window.getType();
                String owner = root == null ? "" : str(root.getPackageName());
                String rootId = root == null ? "" : str(root.getViewIdResourceName());
                // No clicks on dialogs, floating windows, system permission or
                // settings pages. Keyboard and passive system bars aren't candidates.
                if (type == AccessibilityWindowInfo.TYPE_INPUT_METHOD) {
                    windowIds.put(window.getId());
                } else if (type == AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY &&
                           owner.equals(bridge.getContext().getPackageName())) {
                    continue;
                } else if (type == AccessibilityWindowInfo.TYPE_SYSTEM && owner.equals("com.android.systemui") &&
                    (rootId.equals("com.android.systemui:id/status_bar") || rootId.equals("com.android.systemui:id/navigation_bar_frame") ||
                     rootId.equals("com.android.systemui:id/navigation_bar_view"))) {
                    continue;
                } else if (type == AccessibilityWindowInfo.TYPE_APPLICATION && window.isActive() && window.isFocused() &&
                    root != null && !owner.isEmpty() && app == null) {
                    windowIds.put(window.getId());
                    app = root;
                    pkg = owner;
                } else {
                    windowIds.put(window.getId());
                    safe = false;
                }
            }
            if (app == null) throw new IllegalStateException("no active focused primary application");
            walk(app, -1, 0);
            data.put("display", display.getDisplayId()).put("package", pkg).put("width", size.x).put("height", size.y)
                .put("rotation", display.getRotation()).put("safe_window", safe).put("complete", complete)
                .put("windows", windowIds).put("nodes", nodes);
        }

        private void walk(AccessibilityNodeInfo n, int parent, int depth) throws Exception {
            if (refs.size() >= LIMIT || depth > 40) { complete = false; return; }
            if (!pkg.equals(str(n.getPackageName()))) safe = false;
            int i = refs.size();
            refs.add(n);
            Rect rect = new Rect(); n.getBoundsInScreen(rect);
            nodes.put(new JSONObject().put("node", i).put("parent", parent).put("class", str(n.getClassName()))
                .put("bounds", new JSONArray(new int[]{rect.left, rect.top, rect.right, rect.bottom}))
                .put("password", n.isPassword()).put("input_type", n.getInputType()).put("editable", n.isEditable())
                .put("enabled", n.isEnabled()).put("visible", n.isVisibleToUser()).put("focused", n.isFocused())
                .put("clickable", n.isClickable()).put("scrollable", n.isScrollable()).put("view", str(n.getViewIdResourceName()))
                .put("text", n.isPassword()?"":str(n.getText())).put("description", n.isPassword()?"":str(n.getContentDescription()))
                .put("hint", n.isPassword()?"":str(n.getHintText())));
            for (int child = 0; child < n.getChildCount(); child++) {
                AccessibilityNodeInfo next = n.getChild(child);
                if (next != null) walk(next, i, depth + 1);
                else complete = false;
            }
        }
    }

    private static String str(CharSequence text) { return text == null ? "" : text.toString(); }
}
