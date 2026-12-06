const ACTIVE_INTERVAL_MS = 4000;
type Events = Pick<EventTarget, "addEventListener" | "removeEventListener">;
type Visibility = Events & Pick<Document, "hidden">;

// Idle pages keep event listeners, not a timer. An action, focus or return to
// the visible page discovers work started elsewhere without polling forever.
export function startStatusPolling(
  refresh: (signal: AbortSignal) => Promise<void>,
  needsUpdates: () => boolean,
  visibility: Visibility = document,
  events: Events = window,
  intervalMs = ACTIVE_INTERVAL_MS,
) {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let pending: AbortController | undefined;
  let online = typeof navigator === "undefined" || navigator.onLine !== false;
  const available = () => !stopped && !visibility.hidden && online;
  function clearTimer() {
    clearTimeout(timer);
    timer = undefined;
  }
  function update() {
    clearTimer();
    if (available() && !pending && needsUpdates())
      timer = setTimeout(() => {
        timer = undefined;
        void poll();
      }, intervalMs);
  }
  async function poll() {
    if (!available() || pending) return;
    clearTimer();
    const controller = new AbortController();
    pending = controller;
    try {
      await refresh(controller.signal);
    } catch {
      /* The caller owns its visible error state; active work may retry. */
    } finally {
      if (pending === controller) {
        pending = undefined;
        update();
      }
    }
  }
  function suspend() {
    clearTimer();
    pending?.abort();
    pending = undefined;
  }
  const visible = () => {
    if (visibility.hidden) suspend();
    else void poll();
  };
  const focus = () => {
    if (available()) void poll();
  };
  const offline = () => {
    online = false;
    suspend();
  };
  const reconnected = () => {
    online = true;
    if (available()) void poll();
  };
  visibility.addEventListener("visibilitychange", visible);
  events.addEventListener("focus", focus);
  events.addEventListener("offline", offline);
  events.addEventListener("online", reconnected);
  void poll();
  return {
    update,
    stop() {
      stopped = true;
      suspend();
      visibility.removeEventListener("visibilitychange", visible);
      events.removeEventListener("focus", focus);
      events.removeEventListener("offline", offline);
      events.removeEventListener("online", reconnected);
    },
  };
}
