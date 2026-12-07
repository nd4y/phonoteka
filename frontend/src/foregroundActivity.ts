import { useEffect, useRef } from "react";

type Events = Pick<EventTarget, "addEventListener" | "removeEventListener">;
type Visibility = Events & Pick<Document, "hidden">;
type Refresh = (signal: AbortSignal) => Promise<void>;
const changes = new EventTarget();
const changed = "state_changed";

export function observeForeground(
  refresh: Refresh,
  wantsChanges: () => boolean,
  visibility: Visibility = document,
  events: Events = window,
  source: Events = changes,
  initial = true,
) {
  let stopped = false;
  let online = typeof navigator === "undefined" || navigator.onLine !== false;
  let request: AbortController | undefined;
  let queued = false;
  const available = () => !stopped && !visibility.hidden && online;

  async function read(fromChange = false) {
    if (!available()) return;
    if (request) {
      if (fromChange) queued = true;
      return;
    }
    const controller = new AbortController();
    request = controller;
    try {
      await refresh(controller.signal);
    } catch {
      // The view displays the read error. A failed read never schedules retries.
      if (request === controller) queued = false;
    } finally {
      if (request === controller) {
        request = undefined;
        const refreshAgain = queued;
        queued = false;
        if (refreshAgain && wantsChanges()) void read(true);
      }
    }
  }

  function suspend() {
    const inFlight = request;
    request = undefined;
    queued = false;
    inFlight?.abort();
  }

  const wake = () => void read();
  const visibilityChanged = () => {
    if (visibility.hidden) suspend();
    else wake();
  };
  const offline = () => {
    online = false;
    suspend();
  };
  const reconnected = () => {
    online = true;
    wake();
  };
  const invalidate = () => {
    if (wantsChanges()) void read(true);
  };

  visibility.addEventListener("visibilitychange", visibilityChanged);
  events.addEventListener("focus", wake);
  events.addEventListener("offline", offline);
  events.addEventListener("online", reconnected);
  source.addEventListener(changed, invalidate);
  if (initial) wake();
  return {
    refresh: wake,
    stop() {
      stopped = true;
      suspend();
      visibility.removeEventListener("visibilitychange", visibilityChanged);
      events.removeEventListener("focus", wake);
      events.removeEventListener("offline", offline);
      events.removeEventListener("online", reconnected);
      source.removeEventListener(changed, invalidate);
    },
  };
}

// A single foreground connection notifies every mounted view on actual commits.
export function followAppEvents(visibility: Visibility = document, events: Events = window) {
  let stopped = false;
  let online = typeof navigator === "undefined" || navigator.onLine !== false;
  let stream: EventSource | undefined;
  let batch: ReturnType<typeof setTimeout> | undefined;
  const notify = () => changes.dispatchEvent(new Event(changed));
  const close = () => {
    const current = stream;
    stream = undefined;
    clearTimeout(batch);
    batch = undefined;
    current?.close();
  };
  function connect() {
    if (stopped || visibility.hidden || !online || stream) return;
    if (typeof EventSource === "undefined") {
      notify();
      return;
    }
    const current = new EventSource("/api/events?live=1");
    stream = current;
    const changedOnStream = () => {
      if (stream === current) notify();
    };
    current.onopen = changedOnStream;
    current.addEventListener(changed, () => {
      if (stream !== current || batch !== undefined) return;
      batch = setTimeout(() => {
        batch = undefined;
        changedOnStream();
      }, 300);
    });
    current.onerror = () => {
      if (stream !== current) return;
      close();
      notify();
    };
  }
  const visibilityChanged = () => {
    if (visibility.hidden) close();
    else connect();
  };
  const offline = () => {
    online = false;
    close();
  };
  const reconnected = () => {
    online = true;
    connect();
  };
  visibility.addEventListener("visibilitychange", visibilityChanged);
  events.addEventListener("focus", connect);
  events.addEventListener("offline", offline);
  events.addEventListener("online", reconnected);
  connect();
  return {
    reconnect: connect,
    stop() {
      stopped = true;
      close();
      visibility.removeEventListener("visibilitychange", visibilityChanged);
      events.removeEventListener("focus", connect);
      events.removeEventListener("offline", offline);
      events.removeEventListener("online", reconnected);
    },
  };
}

export function useForegroundRefresh(
  refresh: Refresh,
  key: string | number,
  wantsChanges: () => boolean,
  enabled = true,
) {
  const current = useRef({ refresh, wantsChanges });
  current.current = { refresh, wantsChanges };
  const observer = useRef<ReturnType<typeof observeForeground> | null>(null);
  useEffect(() => {
    if (!enabled) return;
    const subscription = observeForeground(
      (signal) => current.current.refresh(signal),
      () => current.current.wantsChanges(),
    );
    observer.current = subscription;
    return () => {
      subscription.stop();
      observer.current = null;
    };
  }, [enabled, key]);
  return () => observer.current?.refresh();
}

export function observeAppChanges(listener: () => void) {
  changes.addEventListener(changed, listener);
  return () => changes.removeEventListener(changed, listener);
}
