import { api, messageFor } from "./api";
import { isActiveJob, mergeActivityEvents, needsLiveJobUpdates } from "./jobs";
import { observeAppChanges } from "./foregroundActivity";
import type { ActivityEvent, JobActivity } from "./jobs";

export type ActivityFeedState = {
  jobId: string;
  activity: JobActivity | null;
  events: ActivityEvent[];
  connection: "connecting" | "live" | "reconnecting" | "offline" | "idle" | "paused";
  error: string;
};
const isOnline = () => typeof navigator === "undefined" || navigator.onLine !== false;
export const emptyActivityFeed = (jobId: string): ActivityFeedState => ({
  jobId,
  activity: null,
  events: [],
  connection: isOnline() ? "connecting" : "offline",
  error: "",
});

// Each subscription owns its requests, stream and timers. Closed EventSource
// instances cannot reconnect themselves; ordinary CONNECTING ones still can.
export function subscribeJobActivity(jobId: string, publish: (state: ActivityFeedState) => void) {
  let state = emptyActivityFeed(jobId);
  let stopped = false;
  let source: EventSource | undefined;
  let pending: Promise<void> | undefined;
  let refreshTimer: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController | undefined;
  let snapshotDirty = false;
  let transportFailed = false;
  const visible = () => !document.hidden;
  const available = () => !stopped && visible() && isOnline();
  const needsUpdates = () => !state.activity || needsLiveJobUpdates(state.activity.job);
  function closeStream() {
    source?.close();
    source = undefined;
  }
  function clearTimers() {
    clearTimeout(refreshTimer);
    refreshTimer = undefined;
    snapshotDirty = false;
  }
  function update(patch: Partial<ActivityFeedState>) {
    if (!stopped) {
      state = { ...state, ...patch };
      publish(state);
    }
  }
  function connect(cursor: number) {
    if (!available() || !needsUpdates() || transportFailed) return;
    if (typeof EventSource === "undefined") {
      update({ connection: "idle" });
      return;
    }
    if (source && source.readyState !== EventSource.CLOSED) {
      if (source.readyState === EventSource.OPEN) update({ connection: "live" });
      return;
    }
    source?.close();
    const stream = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/events?after=${cursor}`);
    source = stream;
    const current = () => available() && needsUpdates() && source === stream;
    stream.onopen = () => {
      if (current()) update({ connection: "live" });
    };
    stream.onerror = () => {
      if (!current()) return;
      // EventSource would retry forever even after an expired session or an
      // unavailable origin. Recheck once, then wait for a foreground action.
      clearTimers();
      closeStream();
      transportFailed = true;
      update({ connection: isOnline() ? "reconnecting" : "offline" });
      void load(false);
    };
    const refreshAfterChange = () => {
      if (!current() || refreshTimer !== undefined) return;
      refreshTimer = setTimeout(() => {
        refreshTimer = undefined;
        if (current()) {
          if (pending) snapshotDirty = true;
          else void load();
        }
      }, 350);
    };
    stream.addEventListener("job_activity", (event) => {
      if (!current()) return;
      try {
        const incoming = JSON.parse((event as MessageEvent<string>).data) as ActivityEvent;
        update({ events: mergeActivityEvents(state.events, [incoming]) });
      } catch {
        /* An authoritative snapshot recovers a malformed event. */
      }
      refreshAfterChange();
    });
    stream.addEventListener("state_changed", refreshAfterChange);
    stream.addEventListener("resync_required", () => {
      if (current()) {
        update({ events: [] });
        void load();
      }
    });
  }
  function load(reconnect = true): Promise<void> {
    if (!available()) return Promise.resolve();
    if (pending) return pending;
    const current = new AbortController();
    controller = current;
    pending = (async () => {
      try {
        const snapshot = await api<JobActivity>(
          `/jobs/${encodeURIComponent(jobId)}/activity?limit=200`,
          { signal: current.signal },
        );
        if (!available() || current.signal.aborted || controller !== current) return;
        update({
          activity: snapshot,
          error: "",
          events: snapshot.resync_required
            ? snapshot.events
            : mergeActivityEvents(state.events, snapshot.events),
        });
        if (needsUpdates()) {
          if (reconnect) connect(snapshot.cursor);
        } else {
          clearTimers();
          closeStream();
          update({ connection: "idle" });
        }
      } catch (err) {
        if (controller === current && !current.signal.aborted && available()) {
          clearTimers();
          closeStream();
          update({ error: messageFor(err), connection: "reconnecting" });
        }
      } finally {
        if (controller === current) {
          controller = undefined;
          pending = undefined;
          if (snapshotDirty) {
            snapshotDirty = false;
            void load();
          }
        }
      }
    })();
    return pending;
  }
  function suspend() {
    clearTimers();
    closeStream();
    controller?.abort();
    controller = undefined;
    pending = undefined;
    update({ connection: isOnline() ? "paused" : "offline" });
  }
  const offline = () => suspend();
  const wake = () => {
    if (available()) {
      transportFailed = false;
      update({ connection: state.activity ? "reconnecting" : "connecting" });
      void load();
    }
  };
  const visibilityChanged = () => {
    if (visible()) wake();
    else suspend();
  };
  window.addEventListener("offline", offline);
  window.addEventListener("online", wake);
  window.addEventListener("focus", wake);
  document.addEventListener("visibilitychange", visibilityChanged);
  const stopObserving = observeAppChanges(() => {
    // Held jobs have no per-job connection. Committed changes can move a
    // parked job back into runnable work without a polling interval.
    if (
      !source &&
      state.activity &&
      isActiveJob(state.activity.job) &&
      !state.error &&
      !needsUpdates()
    )
      void load();
  });
  publish(state);
  if (available()) void load();
  else suspend();
  return {
    refresh: () => {
      transportFailed = false;
      return load();
    },
    stop() {
      stopped = true;
      suspend();
      stopObserving();
      window.removeEventListener("offline", offline);
      window.removeEventListener("online", wake);
      window.removeEventListener("focus", wake);
      document.removeEventListener("visibilitychange", visibilityChanged);
    },
  };
}
