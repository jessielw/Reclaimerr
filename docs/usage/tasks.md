# Tasks

Tasks are scheduled jobs that keep Reclaimerr running on its own.

## Common Tasks

- **Scan cleanup candidates** - evaluates media against the rule engine
- **Tag cleanup candidates** - marks candidates in the media server
- **Delete cleanup candidates** - deletes eligible candidates from rules that opt in to automatic deletion
- **Sync media** - refreshes connected services and libraries
- **Resync media** - rebuilds media records from scratch against the main media server; runs automatically when you change which server is the main one
- **Refresh IMDb Ratings** - refreshes the IMDb dataset cache
- **Refresh AniList Ratings** - refreshes AniBridge mappings and AniList metadata
- **Refresh MDBList Ratings** - refreshes Rotten Tomatoes, Metacritic, Trakt, and Letterboxd values supplied by MDBList
- **Refresh OMDb Ratings** - refreshes Tomatometer and Metacritic fallback values without replacing values available from MDBList
- **Back Up Database** - saves a copy of the database to `DATA_DIR/backups` weekly and keeps the newest few (see [Backups](../deployment/backups.md#built-in-database-backups))

The Tasks page groups these four jobs under **External Ratings**. MDBList and OMDb have independent schedules and refresh state; their default schedules are 6 AM and 7 AM respectively.

IMDb title ratings are stored in a separate cache database under `DATA_DIR/cache/imdb_ratings.sqlite3`. Reclaimerr copies only the relevant denormalized rating values onto movie and series rows in the main app database. This keeps the large IMDb dataset import from blocking normal app writes such as user, settings, and rule changes.

**Resync media** discards and rebuilds the per-file records behind your movies, so every version gets a new internal ID. Existing movie candidates are reattached to the rebuilt records by file path and keep their original flagged date, so review periods are not restarted. A candidate whose file is no longer present is dropped, and the next **Scan cleanup candidates** run re-evaluates it from current data.

## Automatic Cleanup Deletion

Automatic cleanup deletion is intentionally per-rule opt-in.

To enable it:

1. Enable automatic deletion on each cleanup rule that should be allowed to delete candidates.
2. Enable the `Delete Cleanup Candidates` task in Tasks.
3. Review the schedule before letting it run unattended.

New installations default to a daily 2 AM delete task, with the task disabled. Upgrades keep the schedule that is already configured.

Candidates must come from at least one auto-delete-enabled rule and finish their review period. The default review periods are 14 days for movies and 7 days for TV. An auto-delete-enabled rule can override the delay; when several auto-delete-enabled rules match, the longest applicable delay wins. A delay of `0` makes the candidate immediately eligible. The exact eligibility time is calculated from when the candidate was first created, so changing the current delay recalculates existing candidates without resetting their clock. The task deletes an eligible candidate on its next run.

Reclaimerr skips anything with:

- active protection
- pending protection requests
- pending delete requests

The task summary reports opted-in candidates still in their review period as `waiting` and protected, non-opted, or otherwise blocked candidates as `skipped`.

Before automatic deletion, watch-sensitive rules are checked again using fresh data. Missing playback coverage elsewhere in the library does not block candidates that still match their rules. Required values that remain unknown do not authorize a match, and playback refresh failures still stop the recheck.

Manual delete and move actions bypass the automatic review period. If a cleanup scan removes a candidate because it no longer matches, a later match creates a new candidate with a new review-period clock.

The deletion flow is:

1. Radarr for movie candidates when available.
2. Sonarr for series, season, and episode candidates when available.
3. The main media server when the ARR route cannot handle the deletion.
4. Local deletion when fallback deletion is enabled.

See [Deletion Flow](deletion-flow.md) for the full routing order and delete modes.

### Disk-pressure cleanup

Open **Storage → Disk-pressure cleanup** as an administrator. Select one local filesystem or one mount reported by a specific Radarr or Sonarr instance. A local filesystem can cover both services when Reclaimerr can resolve their file paths on that filesystem. An Arr mount covers files verified through that same instance.

To use a local filesystem, add its directory to `STORAGE_PRESSURE_LOCAL_ROOTS` and restart Reclaimerr. Use paths as seen by the Reclaimerr process, such as `/media` in Docker or `D:/Media` on Windows. Each directory you plan to select needs its own entry. To keep an existing local policy active after upgrading, include the path already saved in the policy. Without that entry, scheduled pressure cleanup skips the run. See [Environment Variables](../reference/environment-variables.md#backend-settings) for the setting format.

1. Choose a start threshold and a higher recovery target, in GiB or percent free.
2. Select automatic movie-version, series, season, or episode rules using the **Delete** Arr action. Put the free-space threshold in the policy and use the rule for media eligibility. For a new rule, leave the rule disabled until you save the policy. Optionally limit the policy to selected libraries.
3. Preview the order and estimated size. Enable and save the policy when ready, then check the **Delete cleanup candidates** schedule in Tasks.

Selected rules authorize automatic deletion only through the pressure policy, including when it is paused. Removing a rule from the policy returns it to ordinary automatic cleanup. Independent rules can continue to authorize ordinary cleanup.

After ordinary cleanup, the task starts pressure cleanup if measured free space is below the start threshold. It checks protections, review periods, playback, and the Arr file inventory before each deletion. Movie copies are ordered by the current file's Arr import date. Series, seasons, and episodes use the newest import date across their verified episode files. These require a single Sonarr entry and agreement between the media-server and Sonarr file inventories. A season deletion unmonitors the season and deletes only that season's files; the series stays in Sonarr. An episode deletion unmonitors the episode and deletes its file, and is skipped when that file also holds other episodes.

The task remeasures free space after each target. It stops when it reaches the recovery target, runs out of eligible targets, cannot verify the next step, or confirms a deletion without a measurable increase in free space. A new scheduled run checks the start threshold again. Preview sizes are estimates. The Storage page shows the last run's measurements and stop reason. This policy coordinates cleanup within one Reclaimerr instance.

Set **Review period (days)** on the Storage page to give users notice before pressure cleanup. Below the start threshold, the task selects the oldest verified items whose estimated sizes are needed to reach the recovery target. Only the selected items get a pressure deadline in Leaving Soon. The deadline starts when the item is selected, and the task updates the selection on each run. If free space recovers to the start threshold before a later run or an item is no longer needed, its pressure deadline clears. Before deletion, the task checks eligibility and measures free space again. A setting of `0` keeps the existing candidate review timing and allows pressure cleanup in the run that detects low space.

The run stops before deleting if it cannot verify the oldest-first order. An edit to an authorizing rule also stops the run if it invalidates a queued deletion. During an active run, select **Stop after current item** in Storage to finish and verify any deletion already underway. Future scheduled runs still follow the saved policy. **Candidates** shows the review deadline and whether a pressure-only candidate is waiting for disk pressure or the policy is paused.

## Manual Vs Scheduled Runs

- Manual runs are available for most tasks, but they still respect task-level guards.
- Tasks that require a main media server stay disabled until one is configured.
