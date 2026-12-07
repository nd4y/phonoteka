import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { subscribeJobActivity } from "./jobActivityFeed";
import { followAppEvents } from "./foregroundActivity";
import type { ActivityFeedState } from "./jobActivityFeed";

class Stream extends EventTarget {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static instances: Stream[] = [];
  readyState = Stream.CONNECTING;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(readonly url: string) {
    super();
    Stream.instances.push(this);
  }
  close() {
    this.readyState = Stream.CLOSED;
  }
  opened() {
    this.readyState = Stream.OPEN;
    this.onopen?.();
  }
  failed(permanent = true) {
    this.readyState = permanent ? Stream.CLOSED : Stream.CONNECTING;
    this.onerror?.();
  }
  message(id: number) {
    this.dispatchEvent(
      new MessageEvent("job_activity", { data: JSON.stringify({ id, message: "Этап завершен" }) }),
    );
  }
}
const snapshot = (id = "one", cursor = 1, state = "running", stage = "") =>
  new Response(
    JSON.stringify({
      job: { id, state, stage },
      cursor,
      events: [{ id: cursor, message: `Снимок ${id}` }],
      active_items: [],
      active_items_truncated: false,
      resync_required: false,
      has_more: false,
    }),
  );
const feeds: ReturnType<typeof subscribeJobActivity>[] = [];
function subscribe(id = "one") {
  const publish = vi.fn<(state: ActivityFeedState) => void>();
  const feed = subscribeJobActivity(id, publish);
  feeds.push(feed);
  return { ...feed, publish, latest: () => publish.mock.calls.at(-1)![0] };
}
beforeEach(() => {
  vi.useFakeTimers();
  Stream.instances = [];
  vi.stubGlobal("window", new EventTarget());
  vi.stubGlobal("document", Object.assign(new EventTarget(), { hidden: false }));
  vi.stubGlobal("navigator", { onLine: true });
  vi.stubGlobal("EventSource", Stream);
});
afterEach(() => {
  for (const feed of feeds.splice(0)) feed.stop();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("live job subscription recovery", () => {
  it("pauses after a stalled snapshot and can recover on an explicit refresh", async () => {
    const fetch = vi
      .fn()
      .mockImplementationOnce(
        (_url, options) =>
          new Promise((_resolve, reject) => {
            options.signal.addEventListener("abort", () => reject(options.signal.reason), {
              once: true,
            });
          }),
      )
      .mockResolvedValueOnce(snapshot("one", 28));
    vi.stubGlobal("fetch", fetch);
    const feed = subscribe();
    await vi.advanceTimersByTimeAsync(25_000);
    expect(feed.latest().connection).toBe("reconnecting");
    expect(feed.latest().error).toContain("25 секунд");
    await vi.advanceTimersByTimeAsync(600_000);
    expect(fetch).toHaveBeenCalledOnce();
    await feed.refresh();
    expect(feed.latest().activity?.cursor).toBe(28);
    expect(feed.latest().error).toBe("");
    expect(Stream.instances).toHaveLength(1);
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      "/api/jobs/one/activity?limit=200",
      "/api/jobs/one/activity?limit=200",
    ]);
  });
  it("checks a closed stream once and opens from a fresh cursor on foreground activation", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(snapshot())
      .mockResolvedValueOnce(snapshot("one", 25))
      .mockResolvedValueOnce(snapshot("one", 25));
    vi.stubGlobal("fetch", fetch);
    const feed = subscribe();
    await feed.refresh();
    const old = Stream.instances[0];
    old.opened();
    old.failed();
    expect(feed.latest().connection).toBe("reconnecting");
    await vi.advanceTimersByTimeAsync(600_000);
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(Stream.instances).toHaveLength(1);
    window.dispatchEvent(new Event("focus"));
    await feed.refresh();
    expect(Stream.instances).toHaveLength(2);
    expect(Stream.instances[1].url).toContain("after=25");
    Stream.instances[1].opened();
    old.message(99);
    expect(feed.latest().connection).toBe("live");
    expect(feed.latest().events.map((event) => event.id)).toEqual([1, 25]);
  });
  it("stops native reconnection and does not poll a quiet open stream", async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(snapshot()));
    vi.stubGlobal("fetch", fetch);
    const feed = subscribe();
    await feed.refresh();
    Stream.instances[0].opened();
    await vi.advanceTimersByTimeAsync(600_000);
    expect(fetch).toHaveBeenCalledOnce();
    Stream.instances[0].failed(false);
    await vi.advanceTimersByTimeAsync(600_000);
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(Stream.instances).toHaveLength(1);
    expect(Stream.instances[0].readyState).toBe(Stream.CLOSED);
  });
  it("recovers after the initial HTTP failure and does not need a page reload", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockRejectedValueOnce(new TypeError("offline")).mockResolvedValueOnce(snapshot()),
    );
    const feed = subscribe();
    await feed.refresh();
    expect(feed.latest().error).toContain("соединение");
    await vi.advanceTimersByTimeAsync(600_000);
    expect(Stream.instances).toHaveLength(0);
    await feed.refresh();
    expect(Stream.instances).toHaveLength(1);
    expect(feed.latest().error).toBe("");
  });
  it("discards old in-flight data when switching jobs and aborts its request", async () => {
    let resolve!: (response: Response) => void;
    const fetch = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((done) => {
            resolve = done;
          }),
      )
      .mockResolvedValueOnce(snapshot("two", 20));
    vi.stubGlobal("fetch", fetch);
    const first = subscribe();
    const pending = first.refresh();
    first.stop();
    const second = subscribe("two");
    await second.refresh();
    resolve(snapshot());
    await pending;
    expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
    expect(first.publish).toHaveBeenCalledTimes(1);
    expect(second.latest().jobId).toBe("two");
    expect(second.latest().events.map((event) => event.id)).toEqual([20]);
    expect(Stream.instances).toHaveLength(1);
  });
  it("stops delayed refreshes, stream callbacks and timers on unmount", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(snapshot());
    vi.stubGlobal("fetch", fetch);
    const feed = subscribe();
    await feed.refresh();
    const stream = Stream.instances[0];
    stream.message(2);
    feed.stop();
    const count = feed.publish.mock.calls.length;
    stream.opened();
    stream.message(3);
    window.dispatchEvent(new Event("online"));
    await vi.advanceTimersByTimeAsync(12000);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(feed.publish).toHaveBeenCalledTimes(count);
  });
  it("uses the normal session-expiry path when reconnecting receives 401", async () => {
    const expired = vi.fn();
    window.addEventListener("session-expired", expired);
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(snapshot())
        .mockResolvedValueOnce(new Response("{}", { status: 401 })),
    );
    const feed = subscribe();
    await feed.refresh();
    Stream.instances[0].failed();
    await vi.advanceTimersByTimeAsync(6000);
    expect(expired).toHaveBeenCalledOnce();
    expect(Stream.instances).toHaveLength(1);
  });
});

describe("job activity has no idle background work", () => {
  function visible(value: boolean) {
    Object.defineProperty(document, "hidden", { configurable: true, value: !value });
    document.dispatchEvent(new Event("visibilitychange"));
  }
  it.each(["succeeded", "failed", "paused", "waiting_authorization", "deferred"])(
    "keeps %s as one snapshot without stream or timer",
    async (state) => {
      const fetch = vi.fn().mockImplementation(() => Promise.resolve(snapshot("one", 10, state)));
      vi.stubGlobal("fetch", fetch);
      const feed = subscribe();
      await feed.refresh();
      expect(feed.latest().connection).toBe("idle");
      expect(Stream.instances).toHaveLength(0);
      expect(vi.getTimerCount()).toBe(0);
      await vi.advanceTimersByTimeAsync(600_000);
      expect(fetch).toHaveBeenCalledOnce();
      await feed.refresh();
      expect(fetch).toHaveBeenCalledTimes(2);
      expect(vi.getTimerCount()).toBe(0);
    },
  );
  it("loads a parked job again only after a committed change announces runnable work", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(snapshot("one", 1, "queued", "waiting_provider"))
      .mockResolvedValueOnce(snapshot("one", 2, "running"));
    vi.stubGlobal("fetch", fetch);
    const appEvents = followAppEvents();
    try {
      const feed = subscribe();
      await feed.refresh();
      expect(feed.latest().connection).toBe("idle");
      expect(Stream.instances).toHaveLength(1);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetch).toHaveBeenCalledOnce();
      Stream.instances[0].dispatchEvent(new Event("state_changed"));
      await vi.advanceTimersByTimeAsync(300);
      expect(fetch).toHaveBeenCalledTimes(2);
      expect(Stream.instances[1].url).toContain("/jobs/one/events?after=2");
    } finally {
      appEvents.stop();
    }
  });
  it("closes a live stream after the terminal snapshot and cannot reconnect it", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(snapshot())
      .mockResolvedValueOnce(snapshot("one", 2, "succeeded"));
    vi.stubGlobal("fetch", fetch);
    const feed = subscribe();
    await feed.refresh();
    const stream = Stream.instances[0];
    stream.opened();
    stream.message(2);
    await vi.advanceTimersByTimeAsync(350);
    expect(feed.latest().connection).toBe("idle");
    expect(stream.readyState).toBe(Stream.CLOSED);
    expect(vi.getTimerCount()).toBe(0);
    stream.failed();
    stream.message(3);
    await vi.advanceTimersByTimeAsync(600_000);
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(Stream.instances).toHaveLength(1);
    expect(feed.latest().events.map((event) => event.id)).not.toContain(3);
  });
  it("has no request when mounted hidden, then wakes once and sleeps again", async () => {
    visible(false);
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(snapshot()));
    vi.stubGlobal("fetch", fetch);
    const feed = subscribe();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetch).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
    visible(true);
    window.dispatchEvent(new Event("focus"));
    await feed.refresh();
    expect(fetch).toHaveBeenCalledOnce();
    const stream = Stream.instances[0];
    visible(false);
    expect(stream.readyState).toBe(Stream.CLOSED);
    expect(feed.latest().connection).toBe("paused");
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(600_000);
    expect(fetch).toHaveBeenCalledOnce();
    visible(true);
    await feed.refresh();
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(Stream.instances).toHaveLength(2);
  });
  it("aborts an in-flight hidden snapshot and ignores its late result after wake", async () => {
    let finishOld!: (value: Response) => void;
    const fetch = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            finishOld = resolve;
          }),
      )
      .mockResolvedValueOnce(snapshot("one", 20));
    vi.stubGlobal("fetch", fetch);
    const feed = subscribe();
    const old = feed.refresh();
    visible(false);
    expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
    visible(true);
    await feed.refresh();
    finishOld(snapshot("one", 1));
    await old;
    expect(feed.latest().activity?.cursor).toBe(20);
    expect(Stream.instances).toHaveLength(1);
  });
  it("stops network work offline and reconnects only after visible recovery", async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(snapshot()));
    vi.stubGlobal("fetch", fetch);
    const feed = subscribe();
    await feed.refresh();
    Object.defineProperty(navigator, "onLine", { configurable: true, value: false });
    window.dispatchEvent(new Event("offline"));
    expect(Stream.instances[0].readyState).toBe(Stream.CLOSED);
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetch).toHaveBeenCalledOnce();
    visible(false);
    Object.defineProperty(navigator, "onLine", { configurable: true, value: true });
    window.dispatchEvent(new Event("online"));
    expect(fetch).toHaveBeenCalledOnce();
    visible(true);
    await feed.refresh();
    expect(fetch).toHaveBeenCalledTimes(2);
  });
});
