export type WebhookObservation = {
  enabled: boolean;
  configured: boolean;
  paused: boolean;
  recovery_suspended: boolean;
  counts: Record<string, number>;
};

export function needsWebhookUpdates(status: WebhookObservation | null): boolean {
  if (!status) return false;
  if ((status.counts.in_flight || 0) > 0) return true;
  return (
    status.enabled &&
    status.configured &&
    !status.paused &&
    !status.recovery_suspended &&
    (status.counts.pending || 0) > 0
  );
}
