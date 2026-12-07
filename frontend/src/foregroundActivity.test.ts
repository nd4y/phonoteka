import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { followAppEvents, observeForeground } from "./foregroundActivity";

class Stream extends EventTarget {
  static instances: Stream[] = [];
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  constructor(readonly url: string) {
    super();
    Stream.instances.push(this);
  }
  close() {
    this.closed = true;
  }
}

const visibility = Object.assign(new EventTarget(), { hidden: false });
const events = new EventTarget();
const source = new EventTarget();
let stops: (() => void)[] = [];
const tick = () => vi.advanceTimersByTimeAsync(0);
const changed = () => source.dispatchEvent(new Event("state_changed"));

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("navigator", { onLine: true });
  vi.stubGlobal("EventSource", Stream);
  Stream.instances = [];
  visibility.hidden = false;
});
afterEach(() => {
  for (const stop of stops) stop();
  stops = [];
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("has no idle interval and coalesces changes during a single requested read", async () => {
  const finish: (() => void)[] = [];
  const refresh = vi.fn(() => new Promise<void>((resolve) => finish.push(resolve)));
  const watcher = observeForeground(refresh, () => true, visibility, events, source);
  stops.push(watcher.stop);
  expect(refresh).toHaveBeenCalledOnce();
  changed();
  changed();
  expect(refresh).toHaveBeenCalledOnce();
  finish.shift()?.();
  await tick();
  expect(refresh).toHaveBeenCalledTimes(2);
  finish.shift()?.();
  await vi.advanceTimersByTimeAsync(300_000);
  expect(refresh).toHaveBeenCalledTimes(2);
  expect(vi.getTimerCount()).toBe(0);
});

it("aborts hidden reads, ignores late results, and only resumes when available", async () => {
  const refresh = vi.fn((_signal: AbortSignal) => Promise.resolve());
  const watcher = observeForeground(refresh, () => true, visibility, events, source);
  stops.push(watcher.stop);
  const previous = refresh.mock.calls[0][0];
  visibility.hidden = true;
  visibility.dispatchEvent(new Event("visibilitychange"));
  expect(previous.aborted).toBe(true);
  changed();
  expect(refresh).toHaveBeenCalledOnce();
  events.dispatchEvent(new Event("offline"));
  visibility.hidden = false;
  visibility.dispatchEvent(new Event("visibilitychange"));
  expect(refresh).toHaveBeenCalledOnce();
  events.dispatchEvent(new Event("online"));
  await tick();
  expect(refresh).toHaveBeenCalledTimes(2);
});

it("does not retry a failed read and allows an explicit refresh", async () => {
  const refresh = vi
    .fn()
    .mockRejectedValueOnce(new Error("unavailable"))
    .mockResolvedValue(undefined);
  const watcher = observeForeground(refresh, () => true, visibility, events, source);
  stops.push(watcher.stop);
  changed();
  await vi.advanceTimersByTimeAsync(300_000);
  expect(refresh).toHaveBeenCalledOnce();
  watcher.refresh();
  await tick();
  expect(refresh).toHaveBeenCalledTimes(2);
});

it("opens one event stream with no startup duplicate or automatic reconnect", async () => {
  const refresh = vi.fn().mockResolvedValue(undefined);
  const watcher = observeForeground(refresh, () => true, visibility, events, undefined, false);
  const subscription = followAppEvents(visibility, events);
  stops.push(watcher.stop, subscription.stop);
  const first = Stream.instances[0];
  expect(first.url).toBe("/api/events?live=1");
  expect(refresh).not.toHaveBeenCalled();
  first.onopen?.();
  await tick();
  expect(refresh).toHaveBeenCalledOnce();
  first.dispatchEvent(new Event("state_changed"));
  first.dispatchEvent(new Event("state_changed"));
  await vi.advanceTimersByTimeAsync(300);
  expect(refresh).toHaveBeenCalledTimes(2);
  first.onerror?.();
  await vi.advanceTimersByTimeAsync(300_000);
  expect(first.closed).toBe(true);
  expect(Stream.instances).toHaveLength(1);
  expect(refresh).toHaveBeenCalledTimes(3);
  subscription.reconnect();
  expect(Stream.instances).toHaveLength(2);
  visibility.hidden = true;
  visibility.dispatchEvent(new Event("visibilitychange"));
  expect(Stream.instances[1].closed).toBe(true);
  await vi.advanceTimersByTimeAsync(300_000);
  expect(refresh).toHaveBeenCalledTimes(3);
});
