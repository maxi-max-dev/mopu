package dev.mopu.multiscreen;

import java.util.HashSet;
import java.util.Set;

/** Pause provenance and the lifecycle of a heartbeat hold, independent of Android storage. */
final class PauseState {
    private PauseState() {}

    static Set<String> reconcile(Set<String> held, Set<String> live, boolean latch) {
        Set<String> next = new HashSet<>(held);
        next.retainAll(live);
        if (latch) next.addAll(live);
        return next;
    }

    static Set<String> onRegistry(Set<String> held, Set<String> oldLive,
                                  Set<String> next, boolean stale) {
        return reconcile(reconcile(held, oldLive, stale), next, false);
    }

    static boolean islandVisible(int liveCount, String source) {
        return liveCount > 0 || !source.equals("none");
    }

    static boolean blocked(boolean stale, boolean individual, boolean manualAll,
                           boolean allowedByHuman, boolean autoHeld) {
        return stale || individual || manualAll && !allowedByHuman || autoHeld;
    }

    static String source(boolean all, boolean explicitlyManual, boolean autoHeld) {
        if (!all) return autoHeld ? "stale" : "none";
        if (explicitlyManual) return autoHeld ? "manual_and_stale" : "manual";
        return autoHeld ? "legacy_and_stale" : "legacy";
    }
}
