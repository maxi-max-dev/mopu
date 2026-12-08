package dev.mopu.multiscreen;

import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;

public final class PauseStateTest {
    private static int checks;
    private static final String A = "4:job-a", B = "5:job-b", C = "4:job-c";

    private static Set<String> ids(String... values) {
        return new HashSet<>(Arrays.asList(values));
    }

    private static void check(boolean condition, String label) {
        if (!condition) throw new AssertionError(label);
        checks++;
    }

    public static void main(String[] args) {
        Set<String> held = PauseState.reconcile(ids(), ids(A, B), true);
        check(held.equals(ids(A, B)), "heartbeat loss takes only the old live screens");
        check(PauseState.reconcile(held, ids(A, B), false).equals(held), "recovery does not resume old screens");
        check(PauseState.onRegistry(ids(), ids(A, B), ids(A, C), true).equals(ids(A)),
              "publish after a missed heartbeat latches before publishing, never transfers a recycled id");
        check(PauseState.onRegistry(held, ids(B), ids(A, B, C), false).equals(ids(B)),
              "vanished public display is dropped even if its old registry row was retained");
        check(PauseState.onRegistry(held, ids(A, B), ids(), true).isEmpty(), "clear drops all automatic holds");
        check(PauseState.onRegistry(ids(), ids(), ids(C), true).isEmpty(), "a fresh job after clear is unaffected");
        check(PauseState.onRegistry(held, ids(), ids(C), false).isEmpty(), "new job after old displays physically vanished");
        check(PauseState.blocked(true, false, false, false, false), "stale heartbeat still fences input");
        check(PauseState.blocked(false, false, false, true, true), "old manual allow cannot bypass automatic hold");
        check(!PauseState.blocked(false, false, false, false, false), "fresh screens are not automatically held");
        check(PauseState.blocked(false, false, true, false, false), "manual all survives without any automatic hold");
        check(PauseState.blocked(false, true, false, false, false), "individual manual pause still blocks");
        check(PauseState.source(true, true, false).equals("manual"), "known manual state");
        check(PauseState.source(true, true, true).equals("manual_and_stale"), "overlapping sources");
        check(PauseState.source(false, false, true).equals("stale"), "automatic only");
        check(PauseState.source(true, false, false).equals("legacy"), "do not assume legacy all is automatic");
        check(PauseState.source(true, false, true).equals("legacy_and_stale"), "ambiguous legacy with new heartbeat hold");
        check(PauseState.islandVisible(0, "manual") && PauseState.islandVisible(0, "legacy"),
              "no screens cannot hide a manual or legacy pause");
        check(!PauseState.islandVisible(0, "none"), "no screens or holds hides the island");
        System.out.println("PauseState: " + checks + " checks passed");
    }
}
