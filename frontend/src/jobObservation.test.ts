import { describe, expect, it } from "vitest";
import { needsLiveJobUpdates } from "./jobs";

describe("job observation is separate from available job controls", () => {
  it.each(["queued", "running", "pending"])("keeps live observation for %s", (state) => {
    expect(needsLiveJobUpdates({ state, stage: "" })).toBe(true);
  });
  it.each([
    "succeeded",
    "failed",
    "cancelled",
    "conflict",
    "interrupted",
    "needs_review",
    "paused",
    "waiting_authorization",
    "waiting_provider",
    "waiting_storage",
  ])("does not poll an idle %s job", (state) => {
    expect(needsLiveJobUpdates({ state, stage: "" })).toBe(false);
  });
  it("parks automatic deferred retries until a real state change", () => {
    expect(needsLiveJobUpdates({ state: "deferred", stage: "", retry_at: 1000 })).toBe(false);
    expect(needsLiveJobUpdates({ state: "deferred", stage: "", retry_at: null })).toBe(false);
    expect(needsLiveJobUpdates({ state: "deferred", stage: "", retry_at: NaN })).toBe(false);
    expect(needsLiveJobUpdates({ state: "running", stage: "waiting_authorization" })).toBe(false);
    expect(
      needsLiveJobUpdates({ state: "queued", stage: "waiting_provider", retry_at: 1000 }),
    ).toBe(false);
    expect(needsLiveJobUpdates({ state: "queued", stage: "waiting_storage", retry_at: 1000 })).toBe(
      false,
    );
  });
});
