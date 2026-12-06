import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { startStatusPolling } from "./statusPolling";

class Visibility extends EventTarget {
  hidden = false;
  show(visible: boolean) {
    this.hidden = !visible;
    this.dispatchEvent(new Event("visibilitychange"));
  }
}
let visibility: Visibility;
let events: EventTarget;
const controllers: ReturnType<typeof startStatusPolling>[] = [];
function start(refresh: (signal: AbortSignal) => Promise<void>, active: () => boolean) {
  const controller = startStatusPolling(refresh, active, visibility, events);
  controllers.push(controller);
  return controller;
}
beforeEach(() => {
  vi.useFakeTimers();
  visibility = new Visibility();
  events = new EventTarget();
  vi.stubGlobal("navigator", { onLine: true });
});
afterEach(() => {
  controllers.splice(0).forEach((controller) => controller.stop());
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("idle-aware root status", () => {
  it("reads once then leaves no timer or requests for an idle visible page", async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    start(refresh, () => false);
    await vi.advanceTimersByTimeAsync(0);
    expect(refresh).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(600_000);
    expect(refresh).toHaveBeenCalledOnce();
    events.dispatchEvent(new Event("focus"));
    await vi.advanceTimersByTimeAsync(0);
    expect(refresh).toHaveBeenCalledTimes(2);
    expect(vi.getTimerCount()).toBe(0);
  });
  it("does not request from an initially hidden page and refreshes once on return", async () => {
    visibility.hidden = true;
    const refresh = vi.fn().mockResolvedValue(undefined);
    start(refresh, () => false);
    await vi.advanceTimersByTimeAsync(600_000);
    expect(refresh).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
    visibility.show(true);
    events.dispatchEvent(new Event("focus"));
    await vi.advanceTimersByTimeAsync(0);
    expect(refresh).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
  });
  it("observes work every four seconds until the refreshed job becomes terminal", async () => {
    let active = true;
    const refresh = vi
      .fn()
      .mockResolvedValue(undefined)
      .mockImplementationOnce(async () => {})
      .mockImplementationOnce(async () => {
        active = false;
      });
    start(refresh, () => active);
    await vi.advanceTimersByTimeAsync(0);
    expect(vi.getTimerCount()).toBe(1);
    await vi.advanceTimersByTimeAsync(4000);
    expect(refresh).toHaveBeenCalledTimes(2);
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(refresh).toHaveBeenCalledTimes(2);
  });
  it("starts and cancels observation when an explicit action updates the jobs", async () => {
    let active = false;
    const refresh = vi.fn().mockResolvedValue(undefined);
    const controller = start(refresh, () => active);
    await vi.advanceTimersByTimeAsync(0);
    active = true;
    controller.update();
    await vi.advanceTimersByTimeAsync(4000);
    expect(refresh).toHaveBeenCalledTimes(2);
    active = false;
    controller.update();
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(refresh).toHaveBeenCalledTimes(2);
  });
  it("aborts hidden requests, discards their completion and resumes without overlap", async () => {
    let resolveOld!: () => void;
    const refresh = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<void>((resolve) => {
            resolveOld = resolve;
          }),
      )
      .mockResolvedValue(undefined);
    start(refresh, () => true);
    const oldSignal = refresh.mock.calls[0][0] as AbortSignal;
    await vi.advanceTimersByTimeAsync(12000);
    expect(refresh).toHaveBeenCalledOnce();
    visibility.show(false);
    expect(oldSignal.aborted).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
    visibility.show(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(refresh).toHaveBeenCalledTimes(2);
    expect(vi.getTimerCount()).toBe(1);
    resolveOld();
    await vi.advanceTimersByTimeAsync(0);
    expect(vi.getTimerCount()).toBe(1);
  });
  it("suspends offline and recovers a rejected active read without replaying work", async () => {
    const refresh = vi
      .fn()
      .mockRejectedValueOnce(new Error("unavailable"))
      .mockResolvedValue(undefined);
    start(refresh, () => true);
    await vi.advanceTimersByTimeAsync(4000);
    expect(refresh).toHaveBeenCalledTimes(2);
    events.dispatchEvent(new Event("offline"));
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(60000);
    expect(refresh).toHaveBeenCalledTimes(2);
    events.dispatchEvent(new Event("online"));
    await vi.advanceTimersByTimeAsync(0);
    expect(refresh).toHaveBeenCalledTimes(3);
  });
  it("removes wake listeners and cannot reschedule after stop", async () => {
    let finish!: () => void;
    const refresh = vi.fn().mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    const controller = start(refresh, () => true);
    controller.stop();
    finish();
    visibility.show(true);
    events.dispatchEvent(new Event("focus"));
    events.dispatchEvent(new Event("online"));
    await vi.advanceTimersByTimeAsync(60000);
    expect(refresh).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(0);
    expect((refresh.mock.calls[0][0] as AbortSignal).aborted).toBe(true);
  });
});
