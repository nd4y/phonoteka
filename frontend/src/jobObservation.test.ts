import { describe, expect, it } from "vitest";
import { needsLiveJobUpdates } from "./jobs";

describe("job observation is separate from available job controls", () => {
  it.each(["queued", "running", "pending", "waiting_provider", "waiting_storage"])(
    "keeps live observation for %s",
    (state) => {
      expect(needsLiveJobUpdates({ state, stage: "" })).toBe(true);
    },
  );
  it.each([
    "succeeded",
    "failed",
    "cancelled",
    "conflict",
    "interrupted",
    "needs_review",
    "paused",
    "waiting_authorization",
  ])("does not poll an idle %s job", (state) => {
    expect(needsLiveJobUpdates({ state, stage: "" })).toBe(false);
  });
  it("keeps automatic deferred retries but not a hold waiting for a person", () => {
    expect(needsLiveJobUpdates({ state: "deferred", stage: "", retry_at: 1000 })).toBe(true);
    expect(needsLiveJobUpdates({ state: "deferred", stage: "", retry_at: null })).toBe(false);
    expect(needsLiveJobUpdates({ state: "deferred", stage: "", retry_at: NaN })).toBe(false);
    expect(needsLiveJobUpdates({ state: "running", stage: "waiting_authorization" })).toBe(false);
  });
});
