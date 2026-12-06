import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { startPreparationPolling } from "./preparationPolling";

let visibility: EventTarget & { hidden: boolean };
let stop: (() => void) | undefined;
beforeEach(() => {
  vi.useFakeTimers();
  visibility = Object.assign(new EventTarget(), { hidden: false });
});
afterEach(() => {
  stop?.();
  stop = undefined;
  vi.useRealTimers();
});

it("reads idle preparation once and leaves no periodic timer", async () => {
  const refresh = vi.fn().mockResolvedValue(undefined);
  stop = startPreparationPolling(refresh, false, visibility);
  await vi.advanceTimersByTimeAsync(0);
  expect(refresh).toHaveBeenCalledTimes(1);
  expect(vi.getTimerCount()).toBe(0);
  await vi.advanceTimersByTimeAsync(600000);
  expect(refresh).toHaveBeenCalledTimes(1);
});

it("skips hidden requests and refreshes immediately when visible", async () => {
  visibility.hidden = true;
  const refresh = vi.fn().mockResolvedValue(undefined);
  stop = startPreparationPolling(refresh, false, visibility);
  await vi.advanceTimersByTimeAsync(30000);
  expect(refresh).not.toHaveBeenCalled();
  expect(vi.getTimerCount()).toBe(0);
  visibility.hidden = false;
  visibility.dispatchEvent(new Event("visibilitychange"));
  expect(refresh).toHaveBeenCalledTimes(1);
});

it("keeps active progress frequent and stops after disposal", async () => {
  const refresh = vi.fn().mockResolvedValue(undefined);
  stop = startPreparationPolling(refresh, true, visibility);
  await vi.advanceTimersByTimeAsync(5000);
  expect(refresh).toHaveBeenCalledTimes(2);
  stop();
  await vi.advanceTimersByTimeAsync(30000);
  visibility.dispatchEvent(new Event("visibilitychange"));
  expect(refresh).toHaveBeenCalledTimes(2);
});

it("does not overlap requests and aborts an outstanding request on disposal", async () => {
  const refresh = vi.fn((_signal: AbortSignal) => new Promise<void>(() => {}));
  stop = startPreparationPolling(refresh, true, visibility);
  await vi.advanceTimersByTimeAsync(30000);
  visibility.dispatchEvent(new Event("visibilitychange"));
  expect(refresh).toHaveBeenCalledTimes(1);
  const signal = refresh.mock.calls[0][0];
  stop();
  expect(signal.aborted).toBe(true);
});

it("backs off active failures and retries successfully", async () => {
  const refresh = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValue(undefined);
  stop = startPreparationPolling(refresh, true, visibility);
  await vi.advanceTimersByTimeAsync(9000);
  expect(refresh).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1000);
  expect(refresh).toHaveBeenCalledTimes(2);
  await vi.advanceTimersByTimeAsync(5000);
  expect(refresh).toHaveBeenCalledTimes(3);
});

it("aborts a hidden active read and does not resurrect its old timer", async () => {
  let finishOld!: () => void;
  const refresh = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishOld = resolve;
        }),
    )
    .mockResolvedValue(undefined);
  stop = startPreparationPolling(refresh, true, visibility);
  visibility.hidden = true;
  visibility.dispatchEvent(new Event("visibilitychange"));
  expect((refresh.mock.calls[0][0] as AbortSignal).aborted).toBe(true);
  expect(vi.getTimerCount()).toBe(0);
  await vi.advanceTimersByTimeAsync(60000);
  expect(refresh).toHaveBeenCalledOnce();
  visibility.hidden = false;
  visibility.dispatchEvent(new Event("visibilitychange"));
  await vi.advanceTimersByTimeAsync(0);
  finishOld();
  await vi.advanceTimersByTimeAsync(0);
  expect(refresh).toHaveBeenCalledTimes(2);
  expect(vi.getTimerCount()).toBe(1);
});
