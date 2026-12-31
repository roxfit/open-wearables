# WHOOP sleep and recovery

## Isolated verification

The optional WHOOP importer is disabled by default. Set `WHOOP_OVERNIGHT_SLEEP_ENABLED=true` only on an isolated non-production stack, including the workers handling polls and webhooks. Production ignores the flag. Keep the shared stack unchanged. The flag controls all behaviour described below.

## What changes

- Regular incremental pulls include at least the last 48 hours of WHOOP sleep and recovery. Longer windows are preserved. Workouts, cycles, first syncs, explicit date ranges, historical imports and other providers keep their existing windows. The same collection requests cover the wider window. Large responses can require extra pages.
- Sleep scores use the wake timestamp and the local offset from the [WHOOP sleep API](https://developer.whoop.com/api/). Reprocessing a session can update an existing unlinked bedtime score in place when the owner, provider, category and original bedtime match. No historical migration runs on startup.
- The importer matches sessions by owner, source and WHOOP sleep ID. A nearby nap stays separate. A repeated pending result cannot erase final sleep stages. The recovery webhook reuses the sleep it already fetched to associate measurements with the correct session.

## Checks on main

1. Use a dedicated connection and compare a bounded source history with the imported main sleeps, naps and recoveries. Record distinct IDs and local wake dates. A completed poll with an empty response cannot tell us whether the device recorded a night.
2. Wait for a regular morning poll. Check wake date, stage minutes, score ID and recovery measurements. Compare a late final score with the pending record.
3. Repeat the poll and replay the same webhook on the isolated stack. Check there is one session per provider ID and owner, one score of each expected kind and no repeat creation notifications.
4. Review any partial pulls or extra pages before considering a wider rollout. Gaps older than the window require a separate historical read.

Disable the flag to stop the trial. Previously persisted corrections remain in the test database.
