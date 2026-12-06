import { api, messageFor } from "./api";
import { mergeActivityEvents, needsLiveJobUpdates } from "./jobs";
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
export function subscribeJobActivity(
  jobId: string,
  publish: (state: ActivityFeedState) => void,
  refreshJobs: () => void,
) {
  let state = emptyActivityFeed(jobId);
  let stopped = false;
  let source: EventSource | undefined;
  let pending: Promise<void> | undefined;
  let refreshTimer: ReturnType<typeof setTimeout> | undefined;
  let pollTimer: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController | undefined;
  const visible = () => !document.hidden;
  const available = () => !stopped && visible() && isOnline();
  const needsUpdates = () => !state.activity || needsLiveJobUpdates(state.activity.job);
  function closeStream() {
    source?.close();
    source = undefined;
  }
  function clearTimers() {
    clearTimeout(pollTimer);
    pollTimer = undefined;
    clearTimeout(refreshTimer);
    refreshTimer = undefined;
  }
  function schedule() {
    clearTimeout(pollTimer);
    pollTimer = undefined;
    if (available() && needsUpdates() && !pending)
      pollTimer = setTimeout(() => {
        pollTimer = undefined;
        void load();
      }, 6000);
  }
  function update(patch: Partial<ActivityFeedState>) {
    if (!stopped) {
      state = { ...state, ...patch };
      publish(state);
    }
  }
  function connect(cursor: number) {
    if (!available() || !needsUpdates()) return;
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
      update({ connection: isOnline() ? "reconnecting" : "offline" });
      if (stream.readyState === EventSource.CLOSED) {
        stream.close();
        source = undefined;
      }
    };
    stream.addEventListener("job_activity", (event) => {
      if (!current()) return;
      try {
        const incoming = JSON.parse((event as MessageEvent<string>).data) as ActivityEvent;
        update({ events: mergeActivityEvents(state.events, [incoming]) });
        if (!refreshTimer)
          refreshTimer = setTimeout(() => {
            refreshTimer = undefined;
            if (current()) {
              void load();
              refreshJobs();
            }
          }, 350);
      } catch {
        /* A periodic snapshot recovers a malformed/interrupted event. */
      }
    });
    stream.addEventListener("resync_required", () => {
      if (current()) {
        update({ events: [] });
        void load();
      }
    });
  }
  function load(): Promise<void> {
    if (!available()) return Promise.resolve();
    if (pending) return pending;
    clearTimeout(pollTimer);
    pollTimer = undefined;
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
        if (needsUpdates()) connect(snapshot.cursor);
        else {
          clearTimers();
          closeStream();
          update({ connection: "idle" });
        }
      } catch (err) {
        if (controller === current && !current.signal.aborted && available())
          update({ error: messageFor(err), connection: "reconnecting" });
      } finally {
        if (controller === current) {
          controller = undefined;
          pending = undefined;
          schedule();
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
  publish(state);
  if (available()) void load();
  else suspend();
  return {
    refresh: load,
    stop() {
      stopped = true;
      suspend();
      window.removeEventListener("offline", offline);
      window.removeEventListener("online", wake);
      window.removeEventListener("focus", wake);
      document.removeEventListener("visibilitychange", visibilityChanged);
    },
  };
}
