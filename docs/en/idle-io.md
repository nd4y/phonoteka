# Event-driven idle

The app and worker share a Linux runtime volume. The catalogue signals an impending commit through the runtime marker while holding a short commit lock. A subscriber takes the read side of the lock before querying SQLite. On startup it subscribes before checking durable state. This handles changes during startup and releases the waiter even if a publisher exits during commit. Failed or cancelled transactions do not enqueue new work. The runtime marker is a hint, never the source of queue state.

Workers wait for changed catalogue state, a running lane to finish, or the nearest deadline for accepted work or an enabled schedule. An idle Linux worker with the runtime volume proves liveness through a local socket on request. The legacy heartbeat remains available without the runtime volume. An enabled schedule and relevant changes can drain due maintenance in bounded batches. Expired content remains unusable at the point of access. Expiry alone does not start another periodic cleanup process.

A quiet SSE subscription waits for a commit or the session deadline. Bearer use is recorded when the subscription opens. Revocation still takes effect on the next committed change. A job stream reads the cursor range and only the item details referenced by that range. Foreground pages subscribe to changes, abort observations when hidden and allow an explicit retry after a transport error. Restoring a saved track creates its card and seek position without asking the browser to load the media until playback begins.

The webhook sender waits for committed outbox work or an existing delivery deadline. Metrics snapshots invalidate on changes in their inputs, including job and catalogue projections, and ignore unrelated token/session writes. Time-based measurements still reflect the scrape time.

The summary groups file counts by format in one SQLite pass. Review counts load only possible candidates and use the same classification rules as the review list. The event stream looks up history boundaries by primary key.

The default Compose runs without recurring Docker probes. Use the existing health and protected metrics endpoints on demand. The example configuration lists optional scrape targets as comments. Dedicated local tracing can be started separately when needed. To stop the dedicated trace stack, first turn off Phonoteka's exporters. Stopping those services keeps their volumes and accepted data. The exporter waits indefinitely with an empty buffer and schedules a send deadline only after a span is queued.

For acceptance, measure both a quiet interval and a new committed operation. Cover a paused/held task, hidden tab, idle bearer stream, revocation, scheduler deadline and webhook retry. Check on the actual stack that externally configured scrape and health jobs follow the selected mode. Measure process counters and volume counters separately on shared hosts.
