import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { observeForeground } from "./foregroundActivity";
import { needsWebhookUpdates } from "./webhookPolling";
import type { WebhookObservation } from "./webhookPolling";

let stop: (() => void) | undefined;
beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  stop?.();
  stop = undefined;
  vi.useRealTimers();
});
const idle = (): WebhookObservation => ({
  enabled: true,
  configured: true,
  paused: false,
  recovery_suspended: false,
  counts: { pending: 0, in_flight: 0, delivered: 20 },
});

it("keeps the webhook view quiet until a commit or foreground activation", async () => {
  let status = idle();
  const visibility = Object.assign(new EventTarget(), { hidden: false });
  const events = new EventTarget();
  const changes = new EventTarget();
  const refresh = vi.fn().mockResolvedValue(undefined);
  const observer = observeForeground(
    refresh,
    () => needsWebhookUpdates(status),
    visibility,
    events,
    changes,
  );
  stop = observer.stop;
  await vi.advanceTimersByTimeAsync(600000);
  expect(refresh).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
  status = { ...status, counts: { pending: 1 } };
  changes.dispatchEvent(new Event("state_changed"));
  await vi.advanceTimersByTimeAsync(0);
  expect(refresh).toHaveBeenCalledTimes(2);
  status = idle();
  expect(vi.getTimerCount()).toBe(0);
  events.dispatchEvent(new Event("focus"));
  await vi.advanceTimersByTimeAsync(0);
  expect(refresh).toHaveBeenCalledTimes(3);
  expect(vi.getTimerCount()).toBe(0);
});
it("does not poll deliveries in a hidden view, and refreshes on return", async () => {
  const status = { ...idle(), counts: { in_flight: 1 } };
  const visibility = Object.assign(new EventTarget(), { hidden: true });
  const refresh = vi.fn().mockResolvedValue(undefined);
  const observer = observeForeground(
    refresh,
    () => needsWebhookUpdates(status),
    visibility,
    new EventTarget(),
  );
  stop = observer.stop;
  await vi.advanceTimersByTimeAsync(60000);
  expect(refresh).not.toHaveBeenCalled();
  expect(vi.getTimerCount()).toBe(0);
  visibility.hidden = false;
  visibility.dispatchEvent(new Event("visibilitychange"));
  await vi.advanceTimersByTimeAsync(0);
  expect(refresh).toHaveBeenCalledOnce();
  visibility.hidden = true;
  visibility.dispatchEvent(new Event("visibilitychange"));
  expect(vi.getTimerCount()).toBe(0);
});
it("keeps user-held or unavailable pending deliveries idle but finishes observing an in-flight request", () => {
  for (const state of [
    { paused: true },
    { enabled: false },
    { configured: false },
    { recovery_suspended: true },
  ])
    expect(needsWebhookUpdates({ ...idle(), ...state, counts: { pending: 1 } })).toBe(false);
  expect(needsWebhookUpdates({ ...idle(), paused: true, counts: { in_flight: 1 } })).toBe(true);
  expect(needsWebhookUpdates(null)).toBe(false);
});
