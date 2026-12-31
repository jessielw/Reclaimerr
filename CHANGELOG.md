# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.6.34] - 2026-12-31

### Changed

- Updated backend dependencies (apprise, fastapi, and granian).

### Fixed

- Retained playback still counts toward series and season activity rules after the played episode is removed when another episode from that season remains on the same media server. (#617)

## [0.6.33] - 2026-12-28

### Added

- Sync Plex user watchlists via configured Seerr instances (@rinseaid).
- **New Cleanup Candidates** emails now support custom HTML templates with a starter design and live preview. Use `{{#each items}}...{{/each}}` to show grouped titles with posters, reclaimable sizes, scopes, and matched reasons. The destination's **Max items** setting still limits how many titles appear. (#612 @rinseai)

### Changed

- Updated backend deps: apscheduler, authlib, fastapi, niquests, python-dotenv, semver, uvicorn, platformdirs, and filelock.
- Updated frontend deps (fixing some vulnerabilities).

### Fixed

- Silo Leaving Soon collections now recognize the same movie and TV library types as media sync. Cleanup removes affected titles from existing Silo collections and can proceed when a collection is absent. (#613)
- Sync account favorites and watchlists into favorites cache (@rinseaid).

## [0.6.32] - 2026-12-26

### Added

- **Collection Membership** in **Settings → General → Leaving Soon Collections** now offers **Scheduled deletions only**. This mode follows the dashboard and includes manual schedules, approved requests with a deletion date, and eligible automatic deletions. **All cleanup candidates** remains the default. (#608)
- Support for Silo media server - see [docs](https://jessielw.github.io/Reclaimerr/usage/silo/).

### Changed

- Auto-created system email destinations no longer enable **New Cleanup Candidates** by default for non-admin users. Admins still receive it by default, and any user can opt in manually.

### Fixed

- Large Plex Leaving Soon collections now sync and prune in batches to avoid request URL limits. Reclaimerr verifies the replacement collection before removing the existing one. (#607)

## [0.6.31] - 2026-12-19

### Added

- AUTH_SSO_AUTO_LOGIN to skip the login page for OIDC (@voc0der).
- SERVICE_TLS_VERIFY to accept untrusted service certificates (@voc0der).

### Fixed

- Season cleanup now uses the removed Sonarr copy's file sizes in History and **Cleanup Files Removed** notifications when another copy remains. Batch notifications include the sizes of all distinct Sonarr copies removed in the same run.

## [0.6.30] - 2026-12-16

### Added

- Cleanup rules can use **Watch history → Any copy** to count watches recorded before a file was re-added or a library was rebuilt. **Current copy** remains the default. (#591)
- Add media.hardlink_count condition (@rinseaid)

## [0.6.28] - 2026-12-15

### Fixed

- Candidate cards show the last synced Arr tags from the Radarr or Sonarr instances selected by their matching rules. Media Details combines tags from all enabled instances. Sync Media populates the new per-instance data for existing items and clears deleted tags.
- Approving a protection updates the displayed tags when Reclaimerr removes a managed Arr tag.
- Automatic cleanup rechecks Arr tag conditions before deleting. If a tag rule no longer matches or its data is unavailable, cleanup holds the candidate until the rule can be verified or a scan updates the match.

## [0.6.27] - 2026-12-15

### Fixed

- Arr tags use the correct tags in cleanup scans, previews, and why does this match when using multi instance
  - If no instance is selected rules will still use the combined tags from all instances

## [0.6.26] - 2026-12-14

### Added

- Disk-pressure cleanup can start a configurable review period when free space falls below the start threshold. Only the oldest eligible items estimated to reach the recovery target receive a Leaving Soon deadline. Cleanup updates the selection on each run and verifies free space and eligibility again before deletion. A review period of `0` keeps the existing cleanup timing. (#586)

### Fixed

- Media-server Leaving Soon collections exclude disk-pressure-only candidates until they are selected for review or have a manual deletion scheduled. (#586)

## [0.6.25] - 2026-12-13

### Added

- `POST /api/v1/delete-requests` lets an integration with the new `delete_requests:create` token scope file a pending delete request on behalf of a linked media server user.
- Season cleanup rules can use **Season finale downloaded** and **Days since season finale imported** to start a grace period when the finale becomes available locally. The age uses the earliest successful Sonarr import still in history, so quality upgrades preserve that date. (#583)

### Changed

- Updated several backend + frontend dependencies.

### Fixed

- Series sync no longer attaches a Sonarr entry to a second show that shares a TMDB ID with another. A TMDB match is now rejected when both sides have a TVDB ID and they differ, and the TVDB lookup finds the right show.
- Auto delete not wrapping correctly in some scenarios on the candidates page. 

## [0.6.24] - 2026-12-10

### Added

- Support for Scryer.
- `GET /api/v1/series` and `/api/v1/series/{id}` list each series' Sonarr `copies`, and `POST /api/v1/scheduled-deletions` accepts `arr_config_ids` to schedule a series, season, or episode on just those instances' copies (for example UHD but not HD). Scheduled entries and `GET /api/v1/leaving-soon` report the limit. A limited deletion verifies each named instance before touching any, never falls back to another instance or a media server delete, and keeps the library records while another copy remains.
- Season and episode rules have per-season air conditions from Sonarr: **Season has finale**, **Season has unaired episodes**, **Season finished airing**, **Days since season finale aired**, and **Days since season's last episode aired**. They describe the target's own season, not just the latest one, so a rule can protect a season until it finishes and give viewers a grace period after its finale. An episode without an air date counts as unaired. When Sonarr cannot return a series' episodes, protect rules that use these fields keep their existing protections. (#575)
- **Is oldest available season** matches the lowest-numbered regular season still in the library (specials excluded), for deleting seasons in order without leaving gaps. (#575)
- **Days since watched in this or earlier seasons** gives season and episode rules the latest watch across the target's season and every earlier regular season, from any user or media server. One protect rule such as `< 90` keeps the season being watched and every later season, while older seasons stay eligible. It is missing when none of those seasons has been watched. (#575)
- Disk-pressure cleanup accepts season and episode Delete rules. A season target unmonitors the season and deletes only that season's Sonarr files, one at a time with the same checks as whole series; the series stays in Sonarr while other seasons have files. An episode target unmonitors the episode, deletes its one file, and is skipped when that file also holds other episodes. Both need a single Sonarr entry and matching media-server and Sonarr inventories. (#575)
- **Favorite/watchlist users** conditions have a **Pick Users** button that lists media-server users with their favorite counts, so names no longer have to be typed. A mistyped name in a **matches none** condition matched every item. (#577)
- The rule editor warns when a cleanup rule uses favorite conditions while **Settings → General → Ignore User Favorites** is on. That setting removes favorited items before rules run, so those conditions could never match them and the rule previewed zero matches without saying why. (#577)
- The **Favorites watched by everyone who favorited them** preset matches movies or whole shows once every chosen user who favorited or watchlisted the item has fully watched it. It builds one "didn't favorite it, or finished it" group per user (up to 9), so a household no longer needs a rule for every combination of users. Users with no watch data under their favorites name are flagged, since their favorites can never match. (#577)

### Changed

- Sonarr season file deletes and copy-limited episode file deletes now share one bulk-delete path, so both get the same playback guard and error handling. The copy-deletion symlink tests skip on systems that cannot create symlinks (Windows without Developer Mode).

### Fixed

- The AniList ratings refresh no longer fails every run when one AniList ID has been deleted. AniList answers a whole batch with HTTP 404 in that case, so the batch is now split until the dead ID is isolated and skipped with a warning, and the rest still refresh. (#576)

## [0.6.23] - 2026-12-02

### Added

- The dashboard has a **Recently Removed** row for movie, show, season, and episode deletions. Cards open the matching History results and show the removed copy's quality when it is known.

### Fixed

- Cleanup scans skip previously removed season copies when Sonarr and local storage confirm their files are gone. In a merged HD and UHD library, a rule that targets UHD can skip the removed copy while the HD copy stays visible.

## [0.6.22] - 2026-11-30

### Added

- Enable **Cleanup Files Removed** for a destination under **Settings → Notifications** to get one summary per batch of successful deletions. It includes filenames where available and estimated space reclaimed by movie, show, season, or episode, with a batch total.
- **Storage → Disk-pressure cleanup** can reclaim space from one filesystem until it reaches a recovery threshold. Preview the oldest-first order for movie versions and whole series, and use **Stop after current item** to end an active run. #564

### Fixed

- Cleanup scans no longer send a **New Cleanup Candidates** alert for a movie that's already flagged when another version matches a rule.
- SMTP not working on Windows bundle.
- Disk-pressure cleanup stops if it cannot verify the oldest-first order or if an authorizing rule changes before a deletion. Pressure-only candidates show the policy status alongside their review deadline. #564

## [0.6.20] - 2026-11-27

### Fixed

- Deleting an HD or 4K movie copy now preserves Seerr request history and the other quality's Radarr association. The removed quality becomes requestable again after the media server registers the removal and Seerr runs Media Availability Sync. #560

## [0.6.19] - 2026-11-27

### Fixed

- Protecting a season holds automatic deletion of that season, its episodes, and the whole series. Other seasons and their episodes can still be deleted automatically when eligible. The cleanup log, Candidates API, and Calendar show why a candidate is on hold. #556

## [0.6.18] - 2026-11-25

### Added

- **Settings → Media Servers** lists the main server's libraries with a checkbox for each. **Sync Media** reads only checked libraries, so media in an unchecked one (for example a placeholder "Discover" library) leaves Reclaimerr on the next sync and is never a cleanup candidate. That holds even for a library with most of your media; the large-removal safeguard only waits a sync for titles missing from checked libraries. Every library starts checked, including after upgrading. **Refresh libraries** loads the list before the first sync.
- An admin notice names any enabled cleanup rule whose library filter needs a library that is unchecked, since that filter finds nothing there. Filters that exclude an unchecked library are not flagged.

### Fixed

- **New Cleanup Candidates** notifications count and list only the candidates added by the current scan. Scans with zero additions send no alert.
- Discord destinations that use the same webhook and thread receive one copy of each notification even when their formatting settings differ.
- **Sync Media** no longer fails with `FOREIGN KEY constraint failed` on `episode_versions` when two series from the media server match the same show in Reclaimerr.

## [0.6.17] - 2026-11-22

### Added

- The dashboard's **Leaving Soon** row shows automatic cleanup, manual schedules, and delayed deletion approvals together. Each title appears once, ordered by its earliest deadline. Select a manual schedule or delayed approval to open its entry in **Candidates**.
- An integration can name the user behind an API token call by sending the forward-auth user header, so approvals, denials, retries, schedules and reschedules are recorded as that user instead of the token. The caller must be a trusted forward-auth proxy.
- The person who scheduled a deletion directly is now emailed when it completes or fails, using the Deletion Completed and Deletion Failed notifications. Deletions with a delete request notify the requester as before.

### Fixed

- Plex sync skips trashed movie and episode versions when an available copy exists, so Cleanup Candidates, TV file paths, and season and series sizes reflect available files. #550
- Reclaimerr now clears stale `rec-*` tags from its media details when a movie or series stops matching cleanup rules and Radarr or Sonarr removes the tag. Tags such as `keep` are preserved.

## [0.6.16] - 2026-11-20

### Added

- Email templates (@n00bcodr).

### Changed

- Updated platormdirs and apprise.

### Fixed

- **Why doesn’t this match?** now shows **No playback activity recorded** when playback sources report none and **Playback date unavailable** when activity is known but its date is missing. To include items with no recorded playback, put **Playback activity is false** and the playback age condition in an **OR** group.
- Tautulli history can recover movie and episode plays after Plex rating keys change. Reclaimerr matches Plex GUIDs on the bound server and replays older imports on the next refresh. Plays whose identity cannot be verified still leave affected rule totals unknown. #542

## [0.6.15] - 2026-11-20

### Added

- Custom HTML email templates. Put `<event>.html` in `<data dir>/templates/email/` and choose **Template** on an Email destination to send it instead of the default text body for that event, with `{{token}}` placeholders, optional blocks, a templated subject, and an admin preview endpoint. Administrators can also turn on Use for everyone per event, which sends the template to every Email destination so no one has to change their own setting. Nothing changes unless a destination picks Template or an administrator turns that on. #536
- Importing users from Jellyfin now fills a missing email from a connected Seerr, matched on the media server user ID and then the username, and `POST /api/users/fill-missing-emails-from-seerr` does the same for existing accounts. Existing emails are never overwritten, and imported accounts keep their media server username.
- Leaving Soon, delete requests, and scheduled deletions now expose scoped media server item and movie source IDs so integrations can open the exact item or version. #534
- Scoped API tokens can review delete requests and create or manage scheduled deletions. Movie lookups now include individual versions and their paths, so integrations can schedule one copy. Deletion jobs recheck the authorizing token before execution. #535
- A unified `GET /api/v1/leaving-soon` endpoint for automatic cleanup, manual schedules, and delayed deletion approvals, with deletion dates, scope, version IDs, sizes, filtering, and pagination. #534
- Cleanup candidate API responses and lifecycle events now include `size_bytes` for the selected movie version, movie, series, season, or episode, so integrations can display estimated space savings. #533
- Account and delete-request API responses now include linked Jellyfin, Plex, and Emby identities with server configuration IDs, provider user IDs, usernames, and display names, so integrations can match users across services. #532
- Import users from Jellyfin, Emby, and Plex with user selection, a confirmation screen, explicit existing-account links, configurable access for new accounts, and atomic batches. Available in Settings → Users and through scoped `/api/v1/users` endpoints; API imports are restricted to non-admin accounts. #530
- A configurable grace period for approved deletion requests. Request managers can use the configured delay, delete immediately, or choose a future date and time when approving. The default is 0 days, preserving immediate deletion. #529
- Apprise `json://` and `jsons://` notification destinations now also receive a structured `reclaimerr` object (event type, recipient, deep link, and the event context including poster path and media size) so webhook receivers no longer need to parse the message text. The existing payload fields are unchanged. #536
- Reschedule and cancel controls for approved scheduled deletions, with the deletion time and execution state shown in request details. Delayed approvals appear in Leaving Soon views and collections and use existing requester warning settings, even without a cleanup-rule candidate.

### Fixed

- Fix OpenAPI drift and add regression tests to ensure it doesn't drift again.
- Rescheduling a blocked approved deletion request now confirms its current files and routing instead of failing. Previously, new or replaced files during the grace period left the request approved but unable to run. #529
- Faster delete request lists: schedules and their jobs now load in one batch instead of several queries per request. #535

## [0.6.14] - 2026-11-17

### Changed

- Updated FastAPI.

### Fixed

- Automatic cleanup no longer skips a matching title because other library items have missing playback data. Missing required inputs and playback refresh failures still block deletion.
- Support bundles preserve playback evidence captured during automatic deletion, including selected-item and library-wide gaps, provider status, missing rule inputs and the last revalidation stage. Later refreshes do not overwrite that history; older runs without recorded evidence remain unknown.

## [0.6.13] - 2026-11-17

### Fixed

- Bounded automatic-deletion recording favors actionable and rejected decisions over waiting/disabled candidates. Operation retention preserves each target's latest final outcome and automatic decision before intermediate events.
- Operation diagnostics record late favorites and sibling-protection skips with explicit reasons. A generic failure diagnosis no longer replaces an already-recorded guard outcome.
- Future duplicate and upgrade-leftover deletions retain operation checks, provider/file observations and final outcomes after their target rows disappear, without inventing cleanup candidate IDs. Recording failures leave the operation result unchanged.
- Playback diagnostics include stored activity and username-completeness flags, field-specific unavailability reasons and safe event identity-conflict indicators.
- Duplicate and upgrade-leftover job lookup resolves stored target associations, and relevant jobs appear in media timelines even before operation tracking starts.
- Diagnostics export favorites controls, aliased requester-watch mappings, ARR fallback settings and complete quality-profile action targets, preserving identity relationships across settings and rule evidence.
- Media diagnostics include sibling protections and requests that can block automatic cleanup, stored resync/unavailable-rule holds, manual deletion schedules and deletion-request playback deferrals.
- Support timelines preserve the latest final outcome and automatic-deletion decision for each target/run before sampling intermediate failures, so older errors cannot hide a successful recovery.
- Support bundles include stored background-job result counters, task identities and categorized failures, including failures before task tracking starts. Recent job samples preserve each task's latest job and failure.
- Support bundles retain the latest run of every task, so frequent playback refreshes cannot hide cleanup task runs. Stored playback deferrals and recorded automatic-deletion decisions explain why a completed task left a candidate in place.
- Cleanup scans preserve candidates' original flag dates and deletion timers when a previously matched rule is skipped or its data is temporarily unavailable. Automatic deletion stays on hold until a successful scan verifies the candidate; confirmed non-matches are still removed. #526
- Cron task schedules now use standard weekday numbering: `0` and `7` are Sunday, and `1-5` is Monday through Friday. Weekly defaults and presets now use weekday names. Invalid cron expressions are rejected before saving, including for disabled tasks. #525

### Changed

- Support bundles can optionally attach up to five already-completed diagnostic checks, preserving their timestamps and scope without rerunning them. Check snapshots are cached briefly for the requesting administrator and respect path-sharing controls.
- Candidate and deletion support bundles select all diagnostic sections by default and show automatic-deletion run totals, revalidation evidence and missing-history limitations. Preparing a bundle does not rerun rules or retry deletion.
- **Upgrade note:** Existing cron schedules with numeric weekdays now run on the corrected days. Review custom task schedules after upgrading, especially automatic deletion schedules. Saved expressions are preserved; untouched weekly defaults switch to named weekdays.
- Updated fastapi and platformdirs.

## [0.6.12] - 2026-11-14

### Changed

- Security and dependency updates.

## [0.6.11] - 2026-11-08

### Changed

- Updated backend dependencies (alembic, apprise, authlib, fastapi, niquests, pydantic-settings, python-iso639, and semver).

### Fixed

- Deleting a single movie version through the media-server fallback now also removes the movie from Radarr when no files remain and the rule action is `delete`. Previously only the `remove_if_empty` fallback did, so the entry stayed monitored and Radarr re-downloaded the file (#515).
- A season or episode whose files were already removed (but that the media server still lists, so it was flagged again) no longer fails every run with "No Sonarr episode files found" / "No episode file in Sonarr". When Sonarr and the disk both confirm nothing is left, the candidate is cleared and the media server is asked to rescan the path. Reclaimerr also no longer falls through to a different Sonarr copy (e.g. HD) when the path-matched copy (e.g. UHD) has nothing left to delete.
- Duplicates no longer lists Plex versions whose file is gone from disk (kept by Plex until its trash is emptied) as duplicates. Items where none of the files can be found are left as before, since Reclaimerr then cannot see that storage.
- Deleting a duplicate now refuses when files exist on disk but none of the kept ones do, so the only real copy can no longer be removed.

## [0.6.10] - 2026-11-08

### Security

- Non-admin accounts can freely use notification destinations that deliver to a fixed public service (Discord, Telegram, Slack, Pushover, Pushbullet, ntfy.sh). Any other destination (generic webhooks such as `json://`, self-hosted services, mailto) now stays pending until an admin approves that exact URL, closing a server-side request forgery path to internal network addresses.
- Editing a destination URL withdraws its approval, and approvals are pinned to the exact URL an admin reviewed, so a URL swapped mid-review cannot be approved by mistake.
- Notifications to non-admin destinations no longer follow HTTP redirects, so an approved public host cannot bounce a request to an internal address.
- Email notifications from non-admin accounts can only go to that account's own address. Previously any user could set an arbitrary recipient and have the server's SMTP account email it. Saving another address is rejected, and a previously stored custom address is ignored for non-admins at delivery. Admins can still choose any address.
- The check runs when saving, testing, and on every delivery, so a destination that is not approved (or no longer qualifies, for example after an admin is demoted) is never delivered to.

### Added

- A **Destination approvals** panel in Notification settings for admins to review, approve, or revoke other users' custom destinations, with secrets redacted and internal addresses flagged.
- A single admin notice showing how many destinations are awaiting approval. It updates as destinations are saved, approved, revoked, or deleted, and is checked at startup.

### Changed

- **Upgrade note:** custom notification destinations that non-admin users saved before this release (anything other than Discord, Telegram, Slack, Pushover, Pushbullet, or ntfy.sh) stop delivering until an admin approves them. Admins are notified on startup, and affected users see an "Awaiting approval" badge. Admin-owned destinations are unaffected.
- Non-admin users who save an unparseable or multi-URL destination now get an error at save time instead of a failure at send time.

## [0.6.9] - 2026-11-07

### Added

- **Scheduled manual deletion** for single and bulk cleanup candidates. Choose **Delete on…**, manage schedules from Candidates, and view them on Calendar. Schedules survive rescans and restarts, hold overlapping cleanup, and recheck permissions, protection, playback, and exact file scope before execution.
- A **Next Deletion** tile on the dashboard showing the earliest automatic or manually scheduled deletion.
- **Delete on…** from the Movies and Series delete dialog for users who can manage cleanup. It schedules the deletion directly, with the same checks and views as candidate schedules, and skips the delete request.
- **Reschedule** and **Cancel** buttons directly on scheduled candidate rows.
- Quick time presets (**In 1 hour**, **Tomorrow**, **In 1 week**) when scheduling a deletion, and a note on blocked schedules explaining they must be rescheduled.

### Changed

- Scheduling, rescheduling, or canceling a deletion refreshes the Leaving Soon collections within about a minute, combining bursts of changes into one sync.
- Manually scheduled deletions stay in the Leaving Soon collection, sorted by their scheduled time, even if a rescan removes the candidate.
- Requester Leaving Soon warnings now cover manually scheduled deletions, using the scheduled time, even when automatic deletion is off.
- The dashboard's next deletion date now includes manually scheduled deletions.
- Movie-wide cleanup candidates are now held back by any version-specific protection, protection request, or deletion request on the same movie, instead of only by movie-wide ones.
- Updated backend deps.

### Fixed

- Scheduling a deletion is no longer rejected because an unrelated queued delete or move has media or files that are already gone.

## [0.6.8] - 2026-11-05

### Fixed

- Deletion Requests now loads when a requested movie version is no longer available. Affected requests identify the movie and missing version; owners can cancel stale pending requests and managers can deny them. Approval and retry remain blocked for missing versions. #505

## [0.6.7] - 2026-11-04

### Changed

- Updated backend deps platformdirs & filelock.

### Fixed

- Plex episodes now include watches from every user. Previously only seasons and series merged server-wide history, so an episode watched by another account showed "No value" for **Days since watched** and zero views in episode-scoped rules. #503

## [0.6.6] - 2026-11-01

### Added

- **Why doesn’t this match?** in the rule editor checks one movie version, show, season or episode against the current rule, including unsaved edits. Search for an item and inspect required and actual values, nested AND/OR groups, failed conditions, unavailable data and eligibility exclusions such as favorites or active protections. The check evaluates all enabled branches without saving the rule, creating candidates or protections, or taking rule actions.
- **Support diagnostics** for administrators under **Settings > About**, in media details, and on candidate cards. Preview, copy or download scoped JSON reports with stored playback, configuration, task and database evidence. Separate, explicit checks can inspect saved paths, relationships or a configured provider's connection.
- **Controlled support bundles** with problem presets, section selection, history windows, optional sanitized log summaries and a sanitized SQLite extract. Review the exact contents before downloading; file paths are opt-in, credentials are excluded, and nothing is uploaded automatically. The SQLite extract is for support, not backup or restore.
- **Why this candidate?** shows readable expected and observed rule values, matched and skipped conditions, and protection context. Future scans retain bounded historical evaluations and rule revisions; missing evidence stays unknown rather than being reconstructed by rerunning rules.
- **Per-item move and deletion diagnostics** record observed stages, safe failure categories and exact failed file paths where available. Partial successes and failed fallback attempts remain visible, while interrupted or unrecorded outcomes stay unknown.
- **Support-code lookup** finds retained evidence by scan, job, operation or correlation ID and prepares a matching support bundle without retrying the original work.

### Changed

- Candidate **Debug info** now sits beside the other card actions with consistent button and icon sizing.

### Fixed

- The rule explanation dialog keeps a fixed height while loading items and results, with a stationary header and internal scrolling.
- Retained playback history no longer lets an unresolved episode hide movie history, or an unresolved movie hide episode history. Proven watches remain available while uncertain counts and dates stay unknown. Stable identities take precedence over reused server item IDs, and Tracearr identity recovery validates episode links, retains conflict evidence, and retries failed history replays. #498
- Toggling **Include file paths** updates the diagnostics preview without flashing or remounting the dialog.
- Failed file-copy verification now preserves the useful size-mismatch error instead of trying to read the destination after removing the incomplete copy. The source file remains intact.
- Substantially improved database locking.

## [0.6.5] - 2026-10-28

### Changed

- Updated apprise, granian, and platformdirs.

### Fixed

- Seasons stored directly in the series folder can now be unmonitored and deleted through Sonarr's episode files when no season subfolder exists. Playback protection still checks each file, and other seasons stay untouched. #487
- Notifications: readable cleanup candidate alerts, no duplicate sends (@edmunek)
- Cleanup no longer gets stuck as playback unavailable after successfully removing files. Library reconciliation now requests a path scan instead of a second deletion, so the candidate completes and reclaim history is recorded. #486

## [0.6.4] - 2026-10-25

### Added

- **Recently Added** row on the dashboard: the newest movies and series by media server added date. Click a poster to open its details and request protection or deletion from there. Hover a poster for its full title, added date and who requested it in Seerr. Pick how many titles to show (6, 12 or 24) or collapse the row; both are remembered per browser. The row refreshes every minute along with the rest of the dashboard.
- **Leaving Soon** row on the dashboard: the titles auto-delete will remove or move next, soonest first. Hover for the date, scope and space freed; click to open Candidates filtered to that title. Same count picker and collapse toggle as Recently Added.
- Candidates accepts a `?search=` link (e.g. `#/candidates?search=The%20Matrix`) and opens with that search filled in.
- Browser tabs are named after the open page (e.g. **Candidates · Reclaimerr**) instead of always reading Reclaimerr.
- Dashboard tiles now open the page behind their number: reclaimed totals go to History, library totals to Movies or Series, reclaimable space to Candidates, and request counts to Requests. Tiles for pages you can't access stay plain.

### Fixed

- Don't let "Group movies into collections" hide movies from sync.
- Failed series and movie deletes now say why: the path Reclaimerr looked for, the removal error, and why the media server fallback could not take over.
- Errors with no message (such as timeouts) no longer show as blank reasons or empty toasts.
- One failed series in a Sonarr delete batch no longer marks the rest of the batch as failed.
- Series folder removal now applies path mappings scoped to a single Sonarr instance.
- The **Delete failed** line on a candidate shows the full reason instead of cutting it at 220 characters.
- Delete failure reasons now capitalize media server names (Plex, Jellyfin, Emby).

## [0.6.3] - 2026-10-24

### Changed

- Front and backend security patches.

## [0.6.2] - 2026-10-24

### Changed

- Bumped dependencies.

### Fixed

- Rule node editor search was not working correctly in some cases.
- Edge case bugs where Reclaim Candidates page error and settings page could throw errors when utilizing actions.

## [0.6.1] - 2026-10-23

### Added

- Can now see user last login time in Settings -> Users.
- Improved logging related to database backups.
- After a delete or move, every enabled media server now gets a path rescan, not only the main one. Secondary servers only refresh paths that match their own libraries exactly, and they never receive delete requests. #458

### Changed

- Database backup tasks will now timeout after 600 seconds to prevent blocking other tasks.
- Database backups will now automatically be compressed (.zip).

### Fixed

- Database backups on SMB/NFS locking up when variable `BACKUP_DIR` is used.
- Moving a season that another Sonarr still holds asked the media server to rescan the local path after path mappings, not the path the media server knows, so the rescan missed when the mappings differ.

## [0.6.0] - 2026-10-22

### Added

- Candidates page now shows live progress while a delete or move runs: a progress bar, items completed, the title currently being processed, and an estimated time remaining. The banner returns if you leave the page and come back, and further deletes/moves are disabled until the running one finishes.
- Backup dir env var support.
- New **Match only** rule outcome. A match-only rule never creates candidates or protections and never acts on its own. Scripts read its matches through `GET /api/v1/rules/{rule_id}/matches` (new `rules:read` token scope) and act on them in Radarr or Sonarr themselves. See [Scripting Arr Changes](https://jessielw.github.io/Reclaimerr/usage/scripting-arr-changes/) and the example `scripts/radarr_reprofile_matches.py`. Each request evaluates the rule live, so expect it to take a while on large libraries. Disable or delete match-only rules before downgrading: older versions treat them as cleanup rules.

### Changed

- Display name is now the larger/top name that will be seen everywhere in the app instead of the username.
- Update fastapi, granian, pillow, and pydantic-settings dependencies.

### Security

- Low risk security update - Reclaimerr is not exploitable by this but I figured I would harden it anyways.
- Plex sign-in now has to finish in the browser that started it, and links from other sites can no longer choose where sign-in redirects to. Without an Application URL set, a crafted link could previously capture a Plex sign-in.
- Non-admin users with Manage Users can no longer grant or remove permissions or page access they don't have themselves, including on their own account.
- The IP address shown for a session can no longer be faked with an `X-Forwarded-For` header. It is only taken from forwarding headers when the request comes from a host in `PROXY_TRUSTED_HOSTS`.
- Two first-run setup requests sent at the same moment can no longer both get through. Only the first creates the admin account.
- Sending a test notification is now limited to 5 per minute. Non-admin users get a general error message when a test fails instead of the raw delivery error, which could describe hosts on your network. The full error is still in the logs.
- Login now takes the same time for an unknown username as for a wrong password, so response timing no longer reveals which usernames exist.
- The API docs pages (`/docs`, `/redoc`, `/api/v1/docs`, `/api/v1/redoc`) now load Swagger UI and ReDoc from Reclaimerr itself instead of the jsdelivr CDN, and no longer load Google Fonts or an external favicon. A compromised CDN file could previously have run script as a logged-in admin who opened these pages. If your reverse proxy only forwards selected paths, add `/docs-assets`.

## [0.5.11] - 2026-10-22

### Changed

- Security updates.

## [0.5.10] - 2026-10-21

### Changed

- Security updates.

## [0.5.9] - 2026-10-19

### Added

- Cleanup rules based on first Radarr/Sonarr import (@LacazeThomas)

### Changed

- Bumped 7 backend dependencies.

### Fixed

- Interrupted resyncs now retain movie-file identities in the database. Later successful syncs restore cleanup candidates and deletion requests to the same file without resetting review timers; intervening scans preserve suspended candidates, and queued file operations defer until recovery.
- Movie-version deletion requests now stay attached to the same file after a resync. If that file cannot be matched, approval and retry are blocked instead of deleting the whole movie.
- Failed or interrupted resyncs no longer turn movie-version cleanup candidates into whole-movie deletion targets. Candidates remain without an actionable target until their file identity is restored; successful resyncs preserve their review timers.
- Movie sync no longer mistakes an identical new copy for a rename of a file that is still present. Existing candidates and protections stay attached to the original file, and ambiguous rename matches are skipped.
- Large inventory reductions can now be confirmed across separate sync processes. The previous deletion proposal is saved per media server and media type, allowing a repeated legitimate reduction to clear stale titles instead of remaining blocked indefinitely.
- Removing the last movie or series now clears stale inventory and cleanup candidates once the media server confirms the inventory is empty. Unavailable, incomplete, or filtered-empty responses preserve existing inventory, and large removals still require confirmation on the next sync.
- Storage capacity now counts mounts with matching total and free space once. Administrators can save per-mount Automatic, Include, or Exclude choices on the Storage page to avoid counting pooled storage and its branches together; per-instance totals use the same choices.
- Emby and Jellyfin episode sync now rejects truncated or repeated inventory pages instead of treating them as a complete library. Previously reported totals remain enforced if later pages omit or reduce them, preserving existing episodes and protection when a scan is incomplete.
- Episode watch completion now resolves item IDs within their source server. Linked servers use their own matches instead of crediting an unrelated main-server episode with the same ID; ambiguous shared ID columns are not used for playback lookups.
- Episode protection now covers other episodes sharing the same file. Individual-episode deletion and moves stop before touching combined files, including files identified as combined by Sonarr; Unmonitor Only remains available.
- Emby and Jellyfin combined episode files now include every episode in their reported range. Watch completion and playback mappings cover each episode without multiplying physical storage or season/series playback totals.
- Emby and Jellyfin series inventory no longer depends on the first user's library access. Season and episode watch counts, dates, and ratings now include all users while physical files and sizes are counted once.
- Emby episode-order checks now use the supported item query, restoring Sonarr-dependent rules and season inventory for matching orders. The same fix restores item lookups used by playback and deletion-path checks.
- Movie deletion now honors path mappings scoped to the main media-server instance when selecting a Radarr instance, matching individual movie files, and removing local files after unmonitoring. A valid mapping could previously be ignored, causing deletion to fail or fall back to the media server despite a working Radarr connection.
- Missing Radarr deletion routes now report whether the runtime client is unavailable, the movie has no synced Radarr link, the rule excludes the linked instance, or the file paths cannot be matched. The reason is included in candidate failure details when fallback deletion is disabled.
- Jellyfin API-key item lookups now work when checking active playback, resolving deletion paths, and verifying episode ordering, instead of returning HTTP 400 because no user was attached.
- **Defer When Playback Status Is Unavailable** now applies to final media-server and Radarr/Sonarr deletion-path checks as well as the initial session check. Known playing or paused media remains protected when the setting is off.
- Unmonitor-and-delete actions no longer report success or mark movies and series removed when file removal was deferred, failed, or could not be confirmed. Affected candidates remain available to retry, and confirmed local removals use a media-server path scan.
- Disabled media servers no longer block deletion through playback checks on shared paths.
- Playback-check failures now log the service, configuration, failure stage, and HTTP status or error type at warning level, without exposing credentials. Missing runtime clients are identified explicitly so a successful connection test no longer leaves the cause unexplained.

## [0.5.8] - 2026-10-15

### Added

- **Selected-provider playback history rules.** New **Playback history - selected provider** group adds 11 rule conditions for recorded activity, play counts, durations, viewers, and completed-watch dates. Choose a history provider per server under **Settings → Media Servers**: Automatic prefers a bound Tracearr source, otherwise Tautulli for Plex or Playback Reporting for Jellyfin/Emby. Tautulli settings now include an explicit Plex-server binding. These conditions use all retained provider history, including watches before a file was replaced, without merging native watch state. Unavailable history remains unknown and never silently switches providers; completion conditions require provider completion data.
- **Unsaved rule edit warnings.** Leaving an edited rule through the editor Back button or app navigation asks before discarding changes. Refreshing or closing the tab uses the browser warning. Canceling navigation preserves the draft; unchanged editors and preview-only actions do not prompt.
- **Smoother Storage refresh.** Existing metrics stay visible during refresh, with a full Last updated timestamp. A failed refresh retains the previous values and marks them as previous metrics alongside the error.
- **Show/hide entered API keys.** Service configuration forms have a visibility toggle for newly entered keys or tokens. Saved secrets are never fetched or revealed, and clearing the field restores masking.
- **Copy visible logs.** Settings → Logs can copy the currently displayed filtered entries, with a manual-copy dialog when browser clipboard access is unavailable. Download still saves the full selected log file.
- **Clear filters on History and Protected.** Reset search and media filters on the reclaim feed and Protected page, or status/category filters on recent activity. Empty states now distinguish no recorded items from no filter matches. Sorting and page-size preferences are preserved.
- **Labeled user actions.** User edit/delete buttons have tooltips and accessible names. The disabled self-delete action explains that you cannot delete your own account.
- **User search and role filter.** Find accounts under **Settings → Users** by username, display name, or email, ignoring case, and filter by Admin/User role. Includes a matching-user count and **Clear filters**.
- **Clearer task controls and timestamps.** Queued or running tasks disable **Run now**, and manual-run feedback distinguishes newly queued work from an already active task. Hover over **Last run** or **Next run** to see the full date, time including seconds, and browser timezone, using your selected date format.
- **Rule search and filters.** Search rule names and descriptions, filter by enabled status and target scope, and combine these with the existing outcome filter. Includes a matching-rule count and **Clear filters**.
- **Three new rule presets.** Protect recent imports for 30 days, protect recent playback for 14 days (including unfinished viewing), or review old unwatched movies when their disk has less than 10% free space. Protection presets support movies or whole shows. All start disabled with automatic deletion off.
- **Import list exclusions in rule actions.** New **Unmonitor + Delete Files + Add List Exclusion** action under **Rules → Radarr/Sonarr Configuration** keeps the Arr entry while removing files. For Sonarr season rules, an exclusion is added only when the show has ended and its latest known regular season was removed; announced seasons count, specials do not. A combined **Monitor New Seasons OR Add List Exclusion** action excludes ended shows, otherwise enabling series and new-season monitoring when the latest season is removed. Both actions support Move Instead of Delete, work independently of the global exclusion setting, and record exclusion results or failures in History.
- **Bulk user import from CSV.** New **Import CSV** button under **Settings → Users**, with a downloadable template, validation preview, and bulk account creation. Matches existing accounts by email first, then username, ignoring case; existing accounts are skipped and conflicts block import. New users receive default page access and the Request permission. Passwords are optional for external sign-in; supplied passwords must be changed at first local login.

### Changed

- Standardized the cursor style for elements across the application.

### Fixed

- The Rules page's **Missing Media Data** warning now uses the enabled main server's completed sync and available libraries, so movie-only, series-only, and successfully synced empty libraries no longer trigger a false warning. Legacy library selection flags do not affect readiness.
- Enable automatic S256 PKCE for OIDC (thanks @voc0der).

## [0.5.7] - 2026-10-14

### Added

- **Custom login backgrounds.** Administrators can choose default backdrops, upload a static image, or replace the rotation with up to 50 direct image URLs under **Settings → General → Login background**. Includes previews, a 5–300 second rotation interval, image replacement and removal, and fallback when custom images cannot load.
- **Separate playback-status protection.** New **Defer When Playback Status Is Unavailable** toggle beneath **Protect Active Playback** in **Settings → General**. Turn it off to allow deletions and moves when live-session status cannot be verified, while still protecting known playing or paused media. Both toggles default to on, preserving existing behavior.
- **Login method controls.** Administrators can allow or disable Local, Media, and SSO under **Settings → Authentication**, with **Restore defaults** and validation that keeps at least one configured method enabled. Disabled methods reject new sign-ins through the API, and the last allowed provider cannot be disabled or removed. Set `AUTH_FORCE_LOCAL_LOGIN=true` outside the app and restart to recover local password access; a notice reminds admins to remove the override after fixing settings.
- **Custom SSO login labels.** Optional **SSO tab text** and **SSO button text** under **Settings → Authentication**, with a live preview. Leave either field blank to keep the default “SSO” or “Sign In with SSO” text.
- **Leaving Soon collections on every Emby user’s Home screen.** New **Home screen for all users** option under **Settings → General → Leaving Soon Collections → Visible on (Emby)**, off by default. Requires Emby Server 4.10 or newer. Movie and series rows update on each candidate sync, respect each user’s media access, and preserve their position and display preferences. Rows are removed before their collections become empty or are deleted, preventing a fallback to all movies, and return when candidates return. Turning the option off removes Reclaimerr’s rows on the next sync without changing other Home sections.
- **Sonarr v5 beta episode-order safeguards.** Reclaimerr continues using `/api/v3` for Sonarr v3, v4, and v5 beta. Matching aired/official, DVD, and absolute orders are supported. Cleanup that relies on episode numbering is blocked when Sonarr and the media server use different orders, or the order cannot be verified. Checks honor the rule's selected Sonarr instances and Plex library defaults. Unsupported streaming-order identifiers remain blocked.

### Changed

- Updated FastAPI.

### Fixed

- Plex partial scans after deletion now find the correct library using its configured locations, so removed media can disappear from Plex without waiting for a scheduled scan. Path matching also distinguishes sibling folders such as `/data/tv` and `/data/tv2` (#431).
- Incompatible Sonarr episode inventories, import dates, and linked-server watch data are no longer merged by season/episode number. Sync clears stale Sonarr inventory and import dates when ordering is incompatible, while retaining series references and tags.
- Sonarr season-monitoring updates no longer mutate the fetched series data while preparing requests, preserving episode ordering, language, and unrelated settings.

## [0.5.6] - 2026-10-11

### Added

- **Database backups.** A new weekly **Back Up Database** task saves a copy of the database to `backups/` in the data folder and keeps the newest 4 (adjustable under **Settings → General → Database Backups**). The same card has a **Download backup now** button and lists earlier backups. Backups contain API keys and tokens, so only admins can download them. Restore steps are in the Backups docs.
- **Dashboard widget support.** `GET /api/v1/stats` returns candidate counts, reclaimable and reclaimed space, pending requests, and the next automatic deletion, for dashboards such as Homepage. It needs an API token with the `system:read` scope. The docs include a ready-to-paste Homepage `customapi` example.
- **Requesters are warned before deletion.** When something a Seerr user requested is due for automatic deletion, they get a notification a set number of days before (default 7, under **Settings → General**; 0 turns it off), with a link to request protection. Several titles arrive in one message, and each title warns only once. It only reaches requesters linked to a Reclaimerr account through Plex, Jellyfin, Emby, or email. Others are skipped and counted in the log. The new **Your Requests Leaving Soon** notification type is on for existing destinations.
- **Re-add from History.** Deleted movies and series have a **Re-add** button on the History page. Pick the Radarr or Sonarr instance, root folder, and quality profile, and the title is added back, monitored, with an optional search. Its import exclusion is removed too. If the title is still in Radarr or Sonarr (for example, only one version or season was deleted), the dialog says so instead. A series needs a known TVDB ID; otherwise the dialog explains why it can't be re-added. Needs admin or the Manage Reclaim permission.
- **Export CSV** on the Candidates and History pages downloads every item that matches the current filters, not just the page on screen. Candidates include title, year, type, scope, size, matched rules, flagged date, and auto-delete date. History includes date, title, type, action, size, who approved it, and the file path.
- Optional **External URL** for Radarr, Sonarr, and Seerr. Links on media pages use it instead of the Base URL, so instances reached by an internal hostname (e.g. a Docker container name) still open correctly in the browser.
- **Leaving Soon collections on the Plex Home screen.** New **Visible on (Plex)** checkboxes under **Settings → General → Leaving Soon Collections**: **Library Recommended** and **Home** (your Home and shared users' Home). Reclaimerr rebuilds these collections on every sync, which used to reset a "Visible on" choice made in Plex. The choice is now re-applied after each rebuild and takes effect on the next sync. Both are off by default, which leaves Plex alone. Jellyfin and Emby have no equivalent and are unaffected.
- **Rule file format docs.** New **Rule Format** and **Rule Fields** reference pages document the JSON that **Rules → Export** writes and **Import** reads. They cover every field key, operator, scope, and action setting, with examples. Give both pages to an AI assistant and it can draft rules you can import. Rule Fields is generated from the rule engine, so it stays current.
- **Community Rules.** A new docs page collects rules shared by users, each as a file you can import directly. To share one, add your exported rule in a pull request. Tests check that every shared rule imports cleanly, starts disabled, and contains no IDs or usernames from your own install.
- **Add Discord** button under **Settings → Notifications**. It fills in a Discord URL that sends rich embeds with the Reclaimerr name and logo. Replace `WEBHOOK_ID/WEBHOOK_TOKEN` with the last two parts of your Discord webhook URL.
- Candidate groups with only one flagged item now show **Protect** and **Delete** (and **Move**, when enabled) on the main row, so the group no longer has to be expanded first. This covers a movie with one flagged version and a series with one flagged season or episode. These buttons act on that one item only. Groups with several flagged items still use the buttons on each item.

### Changed

- Candidate action buttons now show tooltips for movies and series that name what each button acts on, for example **Protect version**, **Delete season**, or **Move episode to destination**.
- The separate **Library Scope** section of the rule editor is gone. Libraries are now set with a **Library** condition in the rule tree, which has a searchable picker that shows library names instead of raw library IDs. IDs are still what gets saved, and existing rules keep their libraries; they now appear as the first condition. A library ID the main server no longer has is listed as **Unknown library**, so it can be spotted and removed. A path condition that no longer matches anything in the chosen libraries is reported when you save, instead of being pruned when the scope changes.
- Notifications are branded as Reclaimerr instead of Apprise. Discord embeds no longer show an "Apprise" author line, and email sent without a from name now comes from "Reclaimerr".
- Bumped a few dependencies.
- Update platformdirs.
- Frontend has had packages updated that could have security vulnerabilities.

### Fixed

- **Select Playback Users** in rules listed Plex users who are no longer shared, and the server owner, as bare account numbers, often next to the same person's name from Tautulli. It now lists each person once, by name. Rules that name a person also match plays Plex stored under their account number, and rules that already hold an account number keep working. Accounts no service can name are listed last as "Plex account … (name unknown)".
- A series flagged as a whole while some of its seasons or episodes were also flagged had no **Protect** or **Delete** button for the whole-series entry. It could only be acted on through the group checkbox. The buttons now appear on the series row.
- Fixed smart collections for Plex not showing up in the rule node selector.

## [0.5.5] - 2026-10-05

### Added

- Eight bundled rule presets, including favorites/watchlist protection, finished ended shows, and watched Seerr requests, with required setup, editable unsaved drafts, preview, and disabled defaults.
- Active-playback protection for Plex, Jellyfin, and Emby, enabled by default for deletions, moves, duplicates, and upgrade leftovers. Deferred items retain their deadlines, and approved deletion requests can be retried explicitly.
- Sonarr season rules can now unmonitor and delete or move files, enabling new-season monitoring only when the latest known regular season is removed.
- **Protect title by ID** on the Protected page accepts TMDB, IMDb, AniList, or TVDB (series only) IDs already present in synced metadata. **Protect entire title** is also available on Duplicates. Title protection covers every library, future versions, replacement files, and future seasons and episodes, regardless of file fingerprints.

### Fixed

- Upgrade leftover cleanup now respects whole-title protection, including protection added after a deletion was queued. Protection is checked again before removing the file.

### Changed

- Updated apprise and platformdirs.
- The movie protection dialog now defaults to **Entire title - all libraries and versions**, including movies with only one file. Individual versions can still be selected.
- Fully protected duplicate groups and associated upgrade leftovers are hidden by default. Enable **Show ignored and protected** to view them and manage their protection from the Protected page.

## [0.5.4] - 2026-10-01

### Added

- Landscape thumb support for Leaving Soon collections on Jellyfin/Emby (@jeaboswell).

### Changed

- Updated numerous backend dependencies.
  - Added support for apprise 2.x.x.

## [0.5.3] - 2026-09-25

### Fixed

- The Docker container no longer crashes on startup. SQLAlchemy 2.1 broke startup, so it is now capped below 2.1.

### Changed

- The Docker image now installs the exact dependency versions from `uv.lock`, so new upstream releases can't break a build.

## [0.5.2] - 2026-09-25

### Fixed

- Services can now be saved when set to disabled without an API key.

## [0.5.1] - 2026-09-24

### Added

- Seerr requester badges now show the date each user first requested the title (or season).

### Fixed

- **Seerr requester has watched** no longer reads as false for titles nobody requested. It is now unknown for them, so an `is false` rule only matches requested titles.
- Saving a rule could fail with "database is locked" while a watch snapshot refresh was running. The refresh now holds the database write lock only while it writes, and logs a warning if a write still takes longer than 5 seconds.
- The Movies, Series and Candidates pages could get stuck loading after a restart while Seerr data was still being fetched. They now load right away, and requester badges appear once the fetch finishes.
- Deleting a title that was never requested in Seerr no longer logs a false "Failed to delete Seerr data" warning, and real Seerr errors during the media delete are no longer hidden.
- An unexpected request status from Seerr no longer breaks the whole Seerr refresh.
- A slow Seerr page times out after 60s instead of 5 minutes.

## [0.5.0] - 2026-09-24

### Added

- New **Duplicates** page that lists movies and episodes your media server holds more than one file for. It suggests which file to keep using an adjustable **Keeper preference**, and removes the other copies through Radarr/Sonarr (or the media server) without unmonitoring anything. A delete through Radarr/Sonarr is refused when the kept copy is outside the Arr's folder, since the Arr would otherwise download the item again. Copies in separate libraries (such as a 4K library) are hidden by default, and anything unsafe to automate, such as multi-episode files, is flagged for manual review. Episode duplicates appear after the next **Sync Media**. See [Duplicates](https://jessielw.github.io/Reclaimerr/usage/duplicates/).
- **Upgrade leftovers** on the **Duplicates** page: old downloads that Radarr replaced with an upgrade but that are still in its download folder. A new **Scan Upgrade Leftovers** task (daily, or **Scan now**) finds them from Radarr's import history. It skips anything hardlinked to the current file or still used by any movie, and flags hardlinked leftovers that would free no space. Deleting one removes the file from disk after checking it again, plus its release folder when only extras are left. Radarr only for now.
- Can now see who watched what on Candidates page (if the data is valid) with a count/total count.
- Added filter options in Candidates page for **last viewed**, **watch count**, **date added**, **tmdb rating**, **imdb rating**, and **release year**.
  - How grouped cards sort:
    - Movie versions: all versions share the movie's rating, year and watch data.
    - Series with season or episode candidates: sorted by the whole show's watch count and last-viewed date. Otherwise one heavily watched episode would decide where the whole group lands.

### Fixed

- A cleanup scan no longer skips an entire rule that uses **Playback** fields just because a few media items cannot be seen by your playback provider. Those items now count as unknown for their **Playback** conditions only, the same way rule preview already handled them, so the rest of the rule still runs and an **OR** branch without **Playback** fields can still match them. The **Playback history rule data is unavailable** notice still lists how many items were affected. Rules are still skipped when the playback provider itself fails to refresh or none is configured.
- Fix **Select all on this page** not showing the correct count.

## [0.4.9] - 2026-09-23

### Fixed

- Fixed a failed Plex watch-history request wiping view counts for a whole library ([#401](https://github.com/jessielw/Reclaimerr/issues/401)). If Plex dropped the connection partway through **Sync Media**, Reclaimerr used the partial history as if it were complete and overwrote view counts and last-watched dates with lower values. A **View count** or **Days since watched** rule could then flag hundreds of watched shows at once. A partial fetch can now only raise stored watch data, never lower it, and it is logged as a warning. Partial history is also no longer cached and reused by the next step of the sync.
- New users signing in with Emby was not getting their Emby Connect email imported.
- Spaces in the SMTP **From name** showed up as `+` signs in sent emails.
- Nav customization button not staying fixed to bottom left section on the navbar.

### Changed

- Email notifications are now set up automatically. Turning SMTP on gives every existing user with an email address an email destination, and users added later (or who add an email address later) get one too while SMTP is on. The **Enable for existing users** button is still there to re-add anyone missing. A user who deletes their email destination is not re-subscribed.
- A cleanup scan that suddenly adds far more candidates than usual now holds them back from auto-delete. When a scan adds at least 25 candidates and more than the number that already existed, auto-delete for the new ones is postponed 3 days and admins are notified. A sudden jump usually means bad input, such as lost watch data, and the next sync normally corrects it. A genuine jump, such as a newly added rule, is only delayed.
- Playback rules no longer treat unmatched history as zero plays. When the media server says an item was watched but none of Tracearr's or Tautulli's events matched it, its **Playback** fields now count as unknown instead of 0. Auto-delete then holds those items rather than deleting them. As a result, items Plex counted before your playback provider was set up also show as unknown in playback rules.
- Tracearr refreshes now log how many history rows were skipped, and why (missing rating key, unsupported media type, missing timestamp, or too short).
- Reclaimerr now warns when playback events stop matching current media: either more than 5% of them, or a jump of more than 50 since the last rebuild. Those plays are not counted by playback rules.
- Updated niquests and platformdirs.

## [0.4.8] - 2026-09-21

### Added

- Rules can now switch matching media onto a different quality profile instead of removing it. Pick **Change Quality Profile** as the rule's Arr action, choose the profile, and Reclaimerr points the Radarr or Sonarr entry at it when the review period is up, queueing a search so a replacement release can be grabbed. Nothing is deleted, moved or unmonitored. It is available on movie and whole-series rules with exactly one Arr instance selected, since a Sonarr quality profile covers every season and profile IDs are per instance. An item already on the target profile is cleared without another search, and because a profile change frees no space, those candidates no longer inflate the reclaimable totals on the Dashboard and Storage pages.
- New **Storage** page. It shows every mount your Radarr and Sonarr instances report, with a used/free bar per volume, a per-instance breakdown, your library size by media type, the space cleanup candidates are holding, and everything reclaimed so far split by outcome. A volume reported by more than one instance is counted once, a mount that reports no total is marked rather than guessed at, and an Arr that does not answer is named in a warning instead of failing the page.
- New **Settings - Logs** tab for admins. Read the application log in the browser, filter it by minimum level or by text, switch to a rotated file, follow it with a 10-second auto refresh, and download any of the files. A traceback stays attached to the line that raised it, and lines from an isolated task helper are marked as such.
- New **Calendar** page showing when Reclaimerr is due to act on the media it has flagged. Each day carries a count and the space it would reclaim; click one to see the individual items, whether each is a delete or a move, and which have been postponed. Month and week views are available, and deadlines are shown in your own time zone. Existing users with a restricted page list need an admin to grant them the page under **Settings - Users**.
- Reclaimerr can now tell you when a new release is out. Turn on **Update Available** on any admin destination under **Settings - Notifications**, and you get one message naming the installed and latest versions with a link to the release notes. It is sent once per release, not on every hourly check, and the in-app banner still appears whether or not you enable the notification.
- Reclaimerr can now send notifications by email through a mail server you configure once for the whole instance. Set it up under **Settings - Notifications - Email server (SMTP)**, and users can then add an **Email** destination that goes to their account email address, with no Apprise URL to write. A user can still send to a different address if they want to, and the per-notification-type switches and formatting options work exactly as they do for any other destination. After saving the server settings, **Enable for remaining** creates a destination for every user who has an email address and does not already have one; each of them can edit or delete it afterwards, and running it again never changes a destination someone has already set up.

### Fixed

- Heavy tasks no longer fail when the helper process they run in cannot start. Reclaimerr now recognizes that the task never began, logs the reason once, and runs it directly instead until you restart. Affects **Sync Media**, **Scan Cleanup Candidates**, and the IMDb and AniList rating refreshes.
- A failed task now says why. The error carries the helper's exit code and its last output, instead of only "completed without a result payload".

### Changed

- Task logs are written once, not twice. The helper no longer opens `reclaimerr.log` itself; its lines are tagged `[task-child]` and keep the level they were logged at.
- The helper honors your configured log level. It was always logging at Debug, so heavy tasks filled the log with Debug lines even on Info.
- Updated numerous dependencies.

## [0.4.7] - 2026-09-18

### Added

- Reclaimerr can now delete a single quality version of a movie through Radarr. When a rule matches only some of the files under one Radarr entry, just those files are removed and the entry is kept, instead of the delete being skipped because a whole-movie delete would have taken the rest. This no longer depends on **Allow Media Server Fallback Deletion**, and needs no setting. If a version cannot be matched to exactly one file in Radarr, nothing is deleted and the candidate records why.

### Fixed

- Fixed the rule editor rejecting a cleared auto-delete delay as invalid. Leaving the field blank now restores the server's default review period after a custom delay has been set.
- Fixed a movie indexed by two libraries being undeletable. The same file reported twice looked like two versions, so a rule scoped to one library appeared to select only half of them and the delete was refused as unsafe. Reclaimerr now recognizes the records as one file: deleting it removes every record naming it, its size is counted once instead of twice, and protecting either record protects the file, so the other copy can no longer be deleted out from under it.
- Fixed episodes lingering in Reclaimerr after a season was emptied. A season folder outlives its last episode, so the media server kept reporting the season while reporting nothing inside it, and the episode records - along with the candidates and protections attached to them - were never cleaned up.
- An emptied season folder is no longer flagged as a cleanup candidate. There is no space to reclaim, so the deletion could only ever fail.
- Fixed a series kept in two copies being flagged again right after one copy was deleted. Both copies share one set of season records, and the record was being discarded on the strength of a single delete, taking the surviving copy's protections with it and making the next scan flag it as new. Reclaimerr now keeps the record while another copy still has files.
- Reclaimerr no longer guesses which Sonarr instance holds a season or episode when a series exists in more than one and no path matches. It refuses and explains what to fix, instead of risking the wrong copy being removed. Set the rule's Sonarr instance, or add a path mapping, to make it unambiguous.
- When one copy of a series is deleted and another remains, the media server is now re-scanned rather than told to delete the item, since the stored item may belong to the copy being kept.
- Fixed the review period restarting for every movie after **Resync Media**. Rebuilding version records gave them new IDs, which orphaned existing candidates and caused them to be recreated from scratch. Candidates are now reattached by file path and keep their original flagged date. This also closes a window in which deleting such a candidate could have removed every version of the movie rather than the one selected.
- Two copies of a series in different libraries no longer swap which one Reclaimerr treats as the source of record between syncs.

## [0.4.6] - 2026-09-17

### Fixed

- Plex and SSO sign-in now finishes in the tab you started from, instead of loading a second copy of Reclaimerr in the sign-in window that you had to close and refresh around.
- Fixed Plex sign-in failing with "Sign-in window was closed before authentication completed" while the window was still open.
- Fixed Plex and SSO sign-in not completing behind a reverse proxy unless **Application URL** was set.
- The Plex sign-in window is no longer too small to use, and no longer opens on the wrong monitor.

### Changed

- Sign-in windows now close themselves once you are done.
- Sign-in windows now show a spinner while connecting instead of opening blank.
- The login page now shows that it is waiting for a sign-in window, with a **Cancel** button and a link to reopen the window if you cannot find it.
- Phones and tablets now sign in in the same tab rather than opening a separate window.
- Sign-in no longer depends on the sign-in window being able to report back, so it still completes if your browser or reverse proxy blocks that.

## [0.4.5] - 2026-09-16

### Fixed

- Fixed automatic deletion getting stuck in a review-period loop when **Allow Media Server Fallback Deletion** was disabled. Reclaimerr now always reconciles the media server after removing files, using a media-server delete when allowed or a path re-scan otherwise. Plex users still need **Empty trash automatically after every scan** enabled for missing items to disappear after a re-scan.
- Fixed movies becoming undeletable when stale references from disabled or removed Radarr instances remained attached. Deletion routing now ignores inactive Radarr instances, and syncs clean up references belonging to disabled or deleted configurations.
- Fixes related to anilist 403 errors when their service is down.

### Changed

- Cleanup candidates now show failed deletion attempts directly in the UI, including the attempt count, last attempt time, and recorded reason. Grouped candidates show the worst affected member. These fields are also exposed by `GET /api/v1/candidates`.
- Episode deletions now respect **Allow Media Server Fallback Deletion**, matching season, series, and movie deletions. When fallback deletion is disabled, Reclaimerr uses a path re-scan instead of deleting the episode through the media server.
- Improved logging for movie-version deletion routing and repeated candidate flagging. Logs now explain why a Radarr delete could not be used and warn when a recently actioned title is re-flagged with a restarted review period.
- Updated granian and platform dirs.

## [0.4.4] - 2026-09-10

### Changed

- Updated 14 backend dependencies.

### Fixed

- Last air date could become stale and not match correctly on rules.

## [0.4.3] - 2026-09-04

### Added

- The Leaving Soon collections can now carry your own cover art. **Settings -> General -> Leaving Soon Collections** gains a **Custom collection posters** section with a slot for the movie collection and one for the series collection: upload a JPEG, PNG, or WebP up to 5 MB and Reclaimerr re-encodes it to JPEG, stores it under `data/static/collection-posters`, and pushes it to every enabled Plex, Jellyfin, and Emby server immediately, so you are not waiting on a scan to see it. A poster is saved the moment you pick it rather than on **Save**, which is the one control on that page that behaves that way. Reclaimerr then re-applies the poster on **every sync**, because Plex has no way to remove an item from a collection - the collection is deleted and rebuilt from scratch on each run, and artwork set on the old one dies with it. The consequence is worth being explicit about: on a library where something else manages collection artwork, such as Kometa or Posterizarr, Reclaimerr wins these two collections. Removing a poster only stops Reclaimerr pushing it - on Plex it disappears at the next sync, while on Jellyfin and Emby, which update their BoxSets in place, the last poster pushed stays until you change it on the server. Installs that upload nothing keep the artwork their media server generates from the collection's contents.
- The Leaving Soon collections can now be sorted. **Settings -> General -> Leaving Soon Collections** gains a **Collection Sort** option: `Server default` (the existing behavior -- Reclaimerr does not touch the collection's ordering), `Alphabetical`, or `Leaving soonest first`, which orders the collection by each item's auto-delete deadline so whatever disappears next sits at the front. `Leaving soonest first` is the ordering no media server can produce on its own, because only Reclaimerr knows the deadlines. This is **Plex only**: Plex stores a collection's order server-side, whereas a Jellyfin or Emby collection has no server-side ordering at all -- the only way to force one would be rewriting each item's sort title, which would reorder your whole library rather than just the collection -- so the setting is accepted and ignored there. Existing installs upgrade to `Server default`, so no collection is reordered until you pick something else.
- The Leaving Soon collections can now be named whatever you want. **Settings -> General -> Leaving Soon Collections** takes a name for the movie collection and a name for the series collection instead of one base title that Reclaimerr appended `[Movies]` and `[Series]` to, so a row can read `Expiring Films` rather than `Leaving Soon [Movies]`. Existing names are carried over on upgrade -- a base title of `Leaving Soon` becomes `Leaving Soon [Movies]` and `Leaving Soon [Series]`, which is what the collections were already called, so nothing is renamed on your servers. Reclaimerr still manages exactly two collections per media server; the two names have to differ, because Jellyfin and Emby collections are global and one shared name would resolve to a single collection with each half of the sync stripping out the other half's items. Renaming a collection still moves it: the collection under the old name is deleted and rebuilt under the new one on the next scan, and now only the half you actually renamed is touched, so renaming the movie collection leaves the series collection and its artwork alone.

### Changed

- Notifications have been reworked to be readable at a glance. The media or task a notification is about is now named in the title -- `Delete Request Approved: The Matrix` rather than `Delete Request Approved` -- which is the part a phone shows on a lock screen without opening anything. Bodies follow one shape everywhere: a lead sentence, then the details as a labelled list (`- **Media:** Breaking Bad (2008)`, `- **Scope:** Season 2`, `- **Requested by:** jessie`) instead of the run-on `Label: value` lines they used before. Approve and deny notifications now carry the scope, year, and request number that only the admin-facing ones used to include, so a requester is told which season was acted on rather than just the show.
- Notifications now carry a severity, which is what colours a Discord embed, sets an ntfy or Gotify priority, and picks the icon on transports that show one. Approvals and completed deletions arrive as success, denials and cancellations as warnings, and task or deletion failures as failures; everything previously arrived as an undifferentiated info message.
- The cleanup candidate summary leads with the count and the reclaimable total, then lists the top items grouped under **Movies** and **Series** with the size on each line, ending with `_and 12 more_` when the list is trimmed. Reasons, on the **Top N with reasons** setting, are appended to their item's line rather than bracketed onto the end. The **Count only**, **Top N summary**, and **Top N with reasons** settings themselves are unchanged.
- Error output in a notification -- a failed task's traceback, an arr's rejection of a delete -- is now sent inside a fenced code block, so markdown stops eating the underscores and asterisks in paths and messages. File names are wrapped the same way. Bodies are also capped and trimmed on a line boundary, which keeps a long candidate list arriving as one message instead of being split across several by the transport.

### Fixed

- Reclaimerr's own Leaving Soon collections are no longer counted as user-curated collections by the collection sibling rule fields. The exclusion compared against the literal name `Leaving Soon`, but the collections have always been called `Leaving Soon [Movies]` and `Leaving Soon [Series]`, so it never matched anything -- and with the names now configurable it could not have. It reads the configured names instead.

## [0.4.2] - 2026-09-04

### Fixed

- Deleting a season failed with `FOREIGN KEY constraint failed` on `DELETE FROM seasons` for anyone running a linked media server, whether the season was reclaimed from the candidates view, moved instead of deleted, or pruned by a sync that no longer saw it. Supplemental matches -- the identity map a linked server writes so its watch data can be resolved back to local media -- pointed at the season and its episodes with no `ON DELETE` action, and none of the cleanup that runs before a season is removed touched that table, so the row blocked the delete outright. The constraint now cascades: a match is keyed to a single item on the linked server, so once the local season or episode is gone the row maps nothing and goes with it. Match rows already left dangling are cleaned up on upgrade; the next linked sync rebuilds a server's matches from scratch either way. Only installs with a second media server were affected -- the main server never writes supplemental matches.
- Foreign keys are now enforced on every database connection, instead of only the ones serving a web request. `PRAGMA foreign_keys` is a property of a connection rather than of the database, and connections are pooled and reused, so a background task got enforcement or not depending on whether the connection it borrowed had served a request first. That made every `ON DELETE` rule in the schema a coin flip: the same cleanup run could delete a season and take its episodes with it, or delete the season and strand them. It is the reason the season delete above failed for some people and not others, and the reason the 0.4.1 fix for protections left behind by a replaced movie file had to repair the damage by hand. Enforcement is switched off for migrations alone, where rebuilding a table means dropping one that others reference.
- Rows stranded by deletes that ran before the change are repaired on upgrade -- episodes whose season is gone, candidates and protections scoped to media that no longer exists, playback events pointing at nothing. They were mostly inert while foreign keys went unenforced, but SQLite re-checks a row's references whenever the row is written, so once enforcement is on a stale row stops being dead weight and becomes one the app cannot update. Each is retired the way the cleanup code already retires it: a candidate or protection covering media that is gone is removed, a request still awaiting a decision is removed, and a decided one is detached and kept as history. **Worth knowing:** a stranded row is dropped rather than emptied out, because a candidate with no episode means the whole season and a protection with no version means the whole movie -- emptying one would quietly widen what it covers instead of retiring it.

## [0.4.1] - 2026-09-01

### Fixed

- A rule's managed `rec-*` tag stayed on a movie or series in Radarr/Sonarr after the item stopped being a cleanup candidate. Tag reconciliation only ran inside the scheduled **Tag Cleanup Candidates** task, so a scan that dropped an item -- because a rule condition changed, or because the item picked up an exclusion tag -- left the tag behind until that task next ran, up to a day later. Tags are now reconciled at the end of every cleanup scan, after an automatic deletion run, and after a manual delete or move job, so a managed tag is present only while the item is a current candidate. It matters beyond the scan because unmonitor-only and move actions leave the item in the arr with its tag after it has left the candidate list. Approving a protection or exception request takes the tag off the one title it protects straight away, asking the arr about that item alone rather than running the full sweep inside a request. Reconciliation is best effort throughout: an unreachable Radarr or Sonarr is logged and never fails the work that triggered it.

## [0.4.0] - 2026-09-01

### Added

- Support for multiple media servers
- Per media server sync. Each media server card in **Settings -> Media Servers** has its own **Sync** button and reports its own last-sync time, and the dashboard shows each server's own time labelled main or linked. Syncing the main server runs the full media sync; syncing a linked server refreshes only that server's watch data and supplemental matches, so one linked server no longer waits on, or blocks, another.
- Support for multiple Seerr instances, added from the **Instance** selector on the Seerr settings tab the same way Radarr and Sonarr instances are. A request frontend usually sits beside each media server, so an Overseerr and a Jellyseerr can now be configured side by side. Every instance is queried for the same question and the answers are combined: a title counts as requested if any instance holds a request, its request age is that of the newest live request anywhere, and deleting media clears the request and media entry on every instance. Candidate and media views link to each Seerr that has the item.
- Media libraries now record the server they came from, and with more than one media server configured that server is named beside every library -- in a rule's **Library Scope**, on candidate and media views, and in the reason a rule gives for matching. Two servers can each hold a library called `Movies`, and the provider logo alone does not say whose. With a single media server the name is left off, since there is nothing to tell apart.
- Shows which seasons a rule has matched in the candidates view without having to expand the media.
- Rule fields **Series fully watched** and **Series watched (%)**, for series rules. They answer for the whole show what `Season fully watched` answers for one season, against the same Sonarr episode inventory, so a series can be removed once it has ended and been watched: `Sonarr series status = ended AND Series fully watched is true`. Season 0 specials are excluded, the percentage is episode-weighted across seasons, and a single regular season Sonarr cannot answer for leaves the whole series unknown rather than judging it on the seasons that did report.
- Rule field **Fully watched by users**, available to every scope, listing the people who have each individually finished the target. It takes the usual list operators, so `matches all alice, bob` is true only once both of them have finished it. This could not be expressed before: `Season fully watched` reads the media server's aggregate, which unions every viewer's progress together, so it is already true when one person finished the season and another watched a single episode of it -- and `Playback users` only asks who pressed play. Completion is measured against Sonarr's episode inventory, so a season still carrying unaired episodes cannot read as finished, and a target whose media server cannot report completion stays unknown rather than matching `matches none`.

### Changed

- **Settings -> Media Servers** is now a list of the servers you have, instead of a permanent card for every supported type. Pick a type from **Server type**, choose **Add server**, fill in the dialog, and the server joins the list once it saves -- so a server is either fully configured or not there at all. Each card shows whether that server is main or linked, whether it is enabled, and when it last synced, and carries its own **Set as main**, **Sync**, **Edit**, and **Delete** actions. The separate main-server dropdown and the single **Save** button that covered every server at once are gone: the first server added becomes the main server, and handing that role to another server is confirmed on the card that receives it, since it starts a full resync. Two servers of the same type can no longer be given the same name, which previously overwrote the first server instead of adding a second.
- **Behavior change:** Seerr requester IDs are now written `instanceId:userId` -- for example `7:3` -- in rule conditions and in **Settings -> User Signals -> Seerr Requester to Watch User Mapping**. A Seerr user ID only identifies a person inside the Seerr that issued it, the same reason provider IDs never bridge across playback providers, so with two Seerrs configured a bare `3` names a different person on each. Existing rules and mappings are migrated automatically onto the Seerr that is configured today, so none of them change what they match. The requester picker writes the new form for you and groups its list by instance. A consequence worth knowing: the same person with an account on two Seerrs counts as two requesters, and neither one's watch progress or request dates count towards the other.
- **If any configured Seerr cannot be read, every Seerr-dependent rule is skipped for that run** and the admin notice names the instance, rather than answering from the instances that did respond. A Seerr that is down still holds requests Reclaimerr cannot see, so a partial answer would report "not requested" for those titles -- and for a deletion rule that is the difference between keeping and deleting. Rule previews show the same warning instead of a normal empty result.
- Deleting a Seerr instance now strips its requesters out of saved rules and requester watch mappings, and disables any rule whose requester condition is left with no values. An empty value list is not "matches nothing": `is not any of` against it matches everything, which would silently turn a protect rule into a delete rule.
- Importing a rules file exported before this release now attaches your Seerr to its requester conditions instead of refusing them. Those files name requesters by a bare user ID, which is no longer a valid identity, so every rule using one failed to import. With a single Seerr configured the IDs are qualified onto it, exactly as the automatic migration does for rules already saved. With none or several configured it is still refused -- a bare ID names a different person on each instance and guessing is what the qualified form exists to prevent -- but the message now says so instead of only reporting a validation failure.
- The **Protected** page now names the file a per-version protection covers, with its resolution, codec, HDR and Dolby Vision flags, and size -- the same details the requests pages already show. Two protections on the same movie previously both read "Specific version" with nothing to tell them apart, which is what made a leftover entry impossible to identify.
- Rule import errors are now shown in full rather than counted. "Imported 0 rules with 1 error" left nothing to act on. A rule that imports but names a Seerr instance this install does not have is now called out separately, since its requester conditions match nobody until they are re-picked.

### Fixed

- The same title could appear on the **Protected** page twice after its file was replaced on disk. A replaced file is a new file as far as the media server is concerned -- it reports a new ID, and the rename-detection fallback deliberately does not cover it, since a re-encode changes the size, codec, and resolution it matches on. The sync deleted the old version row, but the protection pointing at it stayed: SQLite foreign keys are only enforced on request-scoped connections, so the `ON DELETE SET NULL` that was supposed to clean this up never fired during a background sync. The leftover entry was the worst of both worlds -- it protected nothing, because the cleanup scan skipped a version ID that no longer existed, while still occupying a row and still suppressing whole-movie candidates. Protecting the replacement then added a second entry beside it. A protection scoped to a file is now removed when that file leaves the library, along with its candidate and any request still awaiting a decision, and existing stale entries are cleaned up and de-duplicated on upgrade. **Worth knowing:** a protected movie file that gets upgraded is no longer protected afterwards, and has to be protected again -- the protection covered that file, and that file is gone.
- Protecting one version of a movie that was already protected as a whole created a second entry, and so did the reverse. Movie protections compared the version ID for exact equality, so a whole-movie protection and a per-version protection never saw each other, even though the first already covers the second. Movie scopes now overlap the same way series scopes always have: a whole-movie protection blocks a per-version one, while protecting the whole movie is still allowed alongside an existing per-version protection, exactly as a series-wide protection is allowed alongside a season-scoped one. The rule is now shared by every route that creates a protection, rather than each one carrying its own copy.
- An expired protection still reported "already protected" and refused a new one, and still appeared on the **Protected** page. It protected nothing -- every rule and cleanup query already ignored it -- so it now neither blocks nor is listed.
- Two people requesting protection for the same title and both being approved created two protection entries. The pending-request check only looked at the person making the request, and the approval itself checked nothing at all. Approving now reuses the protection that already covers the target and widens it if the approval grants longer -- permanent wins, and an expiry only ever moves later. Approving still succeeds either way, since refusing the second approval would leave a legitimate request stuck as pending with no way to resolve it.
- Deleting a movie version through a reclaim run left its protections, requests, and candidates behind pointing at the deleted row, for the same foreign-key reason. Every place a version row is removed now clears what was scoped to it first.
- A **Seerr Requester to Watch User Mapping** left on **Any instance** while a specific instance's user was selected matched that user number on every Seerr -- a different person on each. "Any instance" means the named user anywhere, so an unscoped mapping now matches on the username, and falls back to the bare user ID only when it carries no username at all. Choosing **Any instance** also clears the user selection, since the two cannot both be true.
- Promoting a different media server to main could silently retarget a rule's library scope instead of reporting it. Library rows were keyed by the library id alone, and Jellyfin and Emby derive that id from the library's path -- so two servers each holding a library at the same path report the same id, and the old row was renamed in place while every rule scoped to it kept matching, now against a different server's library. The stale-library notice stayed quiet because the id still existed. Library rows are now scoped to the server that reported them, so the leftover row is replaced and the notice fires, naming the current main server.
- Playback conditions reported 0 plays for media watched on a second media server of the same type. A playback event carries a provider item id -- a Plex ratingKey, a Jellyfin or Emby item id -- that is only unique within the server that issued it, but events were resolved by service _type_ alone. With two Plex servers, the main server's version rows shadowed the linked server's supplemental matches, so a play on the linked server was either credited to whichever title happened to share that ratingKey on the main server or dropped entirely -- and a title watched only on the linked server matched a `Playback plays is 0` deletion rule while its view count plainly said otherwise. Events now record which server they were observed on and resolve against that server's own ids. Retained history is re-attributed and its aggregates rebuilt on the next playback refresh, so existing installs recover their history without re-importing it.
- Episode plays reported by a linked server of the main server's own type were never attributed. There is one episode id column per service _type_, and a linked server may only write it when its type differs from main's -- otherwise it would overwrite the ids media-server deletes rely on -- so a second Plex server's episode ids were recorded nowhere and every episode play it reported resolved against the main server's ids or not at all. Supplemental matches now carry episode ids alongside the movie, series, and season ids they already held, matched on episode number within a season the folder or filename comparison has already paired. Run a sync to populate them.
- Native watch state from a second Jellyfin or Emby server had the same collision: item snapshots were mapped to media by service type, so two servers of one type resolved each other's item ids. Requester-watch evidence and native playback aggregates now resolve each server's ids against that server's own matches.
- The Tracearr server picker listed every Tracearr server once per configured media server of that type, so two Plex servers made each Tracearr Plex server appear twice.
- Tracearr discovery confirmed the main server's Tracearr server for every media server of main's type. Only the main server writes the version rows the probe compares against, so a second Plex server inherited a recommendation that was never about it -- and, because a Tracearr server can only be bound once, the pair could not be saved. A Tracearr server already bound to another media server now moves rather than duplicating, and saved bindings are listed by media server name instead of by type.
- Every media server reported the last completed **Sync Media** run as its own last sync, so two servers of the same type always showed the same time.
- Promoting a second media server of the _same_ type to main left the previous main flagged as main as well. Only servers of a different type were demoted, so two Plex servers could both carry the flag -- and since every lookup of "the main server" expects a single row, the next media sync and the next save from the media server settings both failed with `MultipleResultsFound`. Promotion now demotes every other media server by identity rather than by type.
- A busy database during the session `last_seen_at` write rolled back the request's own database session, which expired the signed-in user and made the next permission check fail with `greenlet_spawn has not been called`. Under a running media sync this took out `/api/info/ui-indicators` repeatedly. The write now runs in its own session.

## [0.3.7] - 2026-08-18

### Added

- Added separate Plex, Jellyfin, and Emby genre rule conditions sourced from the configured main media server. Provider genres remain isolated from TMDB genres and include searchable rule pickers.
- Rule descriptions:
  - Added editor textarea, rule-card display, import/export/API support.
  - Candidate and protected detail views now show current rule descriptions; deleted rules omit them.
- Per user control for datetime format
- **Settings -> User Signals -> Ignore Seerr Request Dates.** Turns the request-date comparison off for `Seerr requester watched after requesting`, leaving it to check completion alone. Intended for installs where the request dates cannot be trusted -- a rebuilt or migrated Seerr, or re-requested seasons, dates its rows after the plays they describe, which makes that comparison un-passable for a whole library. Off by default, applies to every rule at once, and relaxes only the date half: an item nobody finished stays false, and an unreadable media server stays unknown. The **Why?** dialog reports when the switch is on and still lists the plays that predate the request.
- More detailed information for why rules match releases

### Changed

- **Behavior change:** `Seerr requester has watched` no longer includes the request date. It now answers only "did a requester watch this", matching how other projects models the same question. The old meaning moved to a new **`Seerr requester watched after requesting`** condition, and rules saved before this release are migrated onto that field automatically, so no existing rule changes what it matches. New rules should prefer the plain field unless they specifically need the request-date gate.
- **Fixed a false negative in requester watch rules.** The "watched after requesting" bar used the _newest_ request a user had for a movie or season. Seerr writes a separate request row for a 4K copy and for every re-request of an airing season, so a later request moved the bar past plays that had already happened and a season the requester demonstrably finished reported as not watched. The bar is now that requester's earliest request. Request _age_ (`Seerr latest active request`) still tracks the newest request.
- Playback-user identities reported by more than one provider for the same media server are now merged into one account. A Plex server, the Tautulli watching it, and a Plex-bound Tracearr all describe the same people, and treating them as separate accounts made every shared name look like a collision -- which disabled the alias registry entirely for those setups and left manual mappings as the only thing that worked. A name a single provider gives to two of its own users still bridges nothing, and provider ids never bridge across providers.
- The Seerr requester watch-user picker now lists one entry per playback account. Account ids, Tracearr identity uuids, and email addresses appear as that account's other names instead of as separate selectable users, and remain searchable. Mapping coverage is calculated from every identity requester matching actually tries, including the email address it previously ignored.
- At season scope, `Path` now reports the season's own folder, falling back to the series roots only when the provider reports no season path. A series held by two Sonarr instances has one root per instance, so season rules could not tell an HD season from a UHD one.
- `Path` `is`/`is not` now considers every path in scope rather than whichever one was returned first, so the result no longer depends on row order.
- Sonarr series are now matched by TVDB id when Sonarr reports no TMDB id. Sonarr is TVDB-native and returns `tmdbId: 0` for shows it could not map; those series were never matched, so they had no Arr reference or tags and their seasons reported `Season inventory unavailable` on every scan no matter how often `Sync Media` ran.
- The requester watch **Why?** explanation now shows the request date it compared against, each requester's per-season request dates, the timestamp of every completed play, and -- when the answer is false -- which episodes were never watched versus which were watched before the request. It also reports both requester-watch fields, and lists only the episodes the target actually requires instead of every episode in the series.
- Jellyfin v12 user-scoped favorites and episode-parent lookups now use the supported `Items?userId=...` route instead of the removed `Users/{id}/Items` route.
- Requester watch rules now resolve identities through a playback-user alias registry. Every name a provider reports for an account -- Plex account id, username, title, friendly name, and email, plus the Jellyfin, Emby, Tautulli, and Tracearr equivalents -- is recorded together, so matching any one of them reaches the rest. Aliases bridge accounts only within the same media server, and a name shared by two accounts (two Plex profiles both titled `Home`) bridges neither.
- Seerr requester identities now include the linked `plexUsername`, `plexId`, `jellyfinUsername`, and `jellyfinUserId` from Seerr's user directory, and requests keep the identities embedded in their `requestedBy` payload as a fallback when that directory is unreachable.
- Completed plays retained from a superseded durable provider now count as watch evidence for `Seerr requester has watched`. Playback totals still use exactly one provider per media server so plays are never double counted.
- Previewing or scanning a rule that uses `Seerr requester has watched` or `Seerr requester watched after requesting` now refreshes the watch snapshot itself instead of relying on the last `Sync Media` run. The refresh previously keyed on the pre-split field name only, so every rule the split migration moved onto the new field evaluated against whatever the last `Sync Media` left behind.
- Playback-user identities are registered during `Sync Media` and the periodic playback refresh, and once in the background at startup when none have been recorded yet.
- **Behavior change:** `Seerr requester has watched` is now unknown, not false, when the media server holding an item cannot report completion and no retained durable history covers it. Unknown matches neither `is true` nor `is false`, so rules that delete on `is false` will match fewer items -- previously an unreadable media server was indistinguishable from "nobody watched it". The rule preview reports how many items were affected.
- `Season fully watched` and `Season watched (%)` judge stale watch data per episode instead of per season. Replacing one episode file bumped the season added date and discarded the recorded watch state of every other episode in that season.
- Rule previews now warn when Seerr request data could not be loaded, instead of silently evaluating every Seerr condition as unknown and showing an ordinary empty result.
- Rule preview rows using `Seerr requester has watched` gained a **Why?** action that reports the requesters, every identity tried for each of them, the completed watches found, the episodes required, and any media server that could not be read. Backed by a new `GET /api/rules/requester-watch-explain`, whose verdict comes from the same code a cleanup scan uses.
- The Seerr requester watch-user picker now lists every playback account the alias registry knows, including Tautulli and Tracearr users who never appear in the watch snapshot tables and previously could not be selected at all.
- Renamed the **Media Identity Links** panel under Settings -> Users to **Sign-In Identity Links**, and pointed it at Settings -> User Signals. It controls sign-in only and has no effect on rules; the shared name repeatedly sent people to the wrong screen.
- Rule condition filter is now more accurate when searching.
- Updated dependencies:
  - apprise to 1.13.0
  - granian to 2.8.2
  - platformdirs to 4.11.4

### Fixed

- The requester-watch **Why?** dialog no longer claims an unwatched movie requester watched every required episode. Movie requester details now use movie-specific wording and reflect that requester's completed-play state and request date.
- `Seerr requester has watched` reported false for media the requester had demonstrably finished when the Seerr account name differed from the media-server account name, which could make an `is false` cleanup rule delete watched media.
- Binding Tracearr to a Plex server no longer discards the Tautulli history that predates Tracearr when evaluating requester watch state.
- Tracearr play chains whose watched flag is not a JSON boolean (`1`, `"true"`, `watched_status`) are no longer treated as unknown completion, which had silently disabled requester watch rules for a bound Plex server. A Tracearr server that returns plays but never reports completion is now logged as a warning.
- Removed three uncalled supplemental play-count sync functions whose docstrings described precedence rules that no longer ran, so searching for that behavior no longer lands on dead code.
- Durable playback events imported before their media-server IDs were known are re-resolved on each refresh instead of staying permanently unmapped and invisible to rules.
- `Sync Media` failed with "can't compare offset-naive and offset-aware datetimes" while merging episode dates. Media servers report timezone-aware timestamps and SQLite reads them back naive; episode and season dates are now normalized to naive UTC on the way in so the two can never be compared directly.
- Automatic deletion now re-checks any rule whose verdict depends on watch state, not just `playback.*` rules. A season queued as "the requester never watched it" could still be deleted after they watched it during the auto-delete delay.
- Rule editor and preview reasons now use the same label for every field. Sixteen had drifted (`Views` vs `View count`, `Color space` vs `Video color space`, `Seerr requested by user IDs` vs `Seerr requester IDs`, and so on), which read as two different conditions. `TMDB rating (0-10)` intentionally keeps its scale hint in the editor, and a test now guards the rest.
- Preview reasons render byte and duration values in human units (`5 GiB`, `2h 0m`) instead of raw numbers, so size and duration conditions are readable without knowing the field's unit.
- A Tracearr user whose account on the bound server was removed keeps their username for requester matching instead of falling back to an opaque identity id, so their retained history stays attributable.
- Tracearr HTTP 429 responses honor `Retry-After` again. The parsing body had been spliced into an unrelated function after its `return`, leaving it unreachable.

## [0.3.6] - 2026-08-18

### Added

- Tracearr 2.0+ playback history with multi-server discovery, binding, users, durations, and watched-state support
- Now displays deeplinks for arrs on candidates/info pages of media
- Added exact JSON containment filtering via rule_id to internal and /api/v1/candidates APIs.
- Added /api/media/candidates/rules for enabled/disabled candidate-rule options.
- Added a persisted, media-aware rule dropdown.
- Added API documentation and regression coverage, including [6] vs [16] containment.
- Cleanup rules can now target multiple Radarr or Sonarr instances from one rule, with safe path-based deletion routing and managed-tag synchronization across the selected instances.
- Added an "Unmonitor Only" ARR delete behavior (default fallback and per-rule) that un-monitors the Radarr/Sonarr entry without touching files, letting content be reviewed on disk before a manual delete.
- Added TMDB ID, IMDb ID, and TVDB ID as basic rule condition options for matching media by external ID.
- Support for Plex hama metadata engine
  - Harden guid to check for legacy metadata engines

### Changed

- Tracearr bindings now select one authoritative durable history source per media server without double-counting or silent fallback
- Candidate cards now show all matched-rule badges and full “Why matched” explanations.
- Improved Plex SSO back to main browser swap.

### Fixed

- Rule condition **Never watched** now treats either a valid watch timestamp or a positive view count as proof the media was watched

## [0.3.5] - 2026-08-07

### Added

- Opt-in trusted proxy authentication with configurable user headers, strict proxy allowlisting, and existing-user mapping for Authelia-style forward auth
- Optional recovery mode and identity provider sign-out URL for trusted proxy authentication
- Administrators can rename a user, including the initial `admin`, from Settings -> Users, so an account can be lined up with an SSO username without creating a duplicate

### Changed

- Updated dependencies:
  - Backend:
    - alembic to 1.19.0
    - cryptography to 50.0.0
    - fastapi to 0.141.1
    - granian to 2.8.1
    - pydantic-settings to 2.15.0
  - Frontend:
    - nanoid to 3.3.18

### Fixed

- Disk-free rules now use the mounted media volume in Docker and apply scoped path mappings before falling back to Radarr or Sonarr disk data
- Trusted proxy allowlists now reject all-address ranges such as `0.0.0.0/0`, not just `*`
- Trusted proxy authentication now fails closed when the proxy header wrapper has not recorded the socket peer

## [0.3.4] - 2026-07-29

### Added

- Support for Jellyfin's v12 (v12 stable release is set to deprecate 'X-Emby-Token' headers for API calls)

### Changed

- Updated dependencies:
  - FastAPI to 0.140.13

### Fixed

- Several issues for soft-delete and de-dup correctness in the media sync task (@code-boar)
- Playback-user rules now combine the correct Plex, Jellyfin, and Emby users for media linked across multiple servers

## [0.3.3] - 2026-07-24

### Fixed

- Regression: switching the main media server now reliably queues its required full resync

## [0.3.2] - 2026-07-23

### Changed

- Consolidated Python type checking on BasedPyright coverage for backend and desktop code
- Updated dependencies:
  - platformdirs to 4.11.0

### Fixed

- Candidate thumbnails stretched on Safari browsers
- Automatic deletion tasks now initialize configured services before playback revalidation and deletion
- Jellyfin and Emby virtual or pathless episodes no longer create empty TV cleanup candidates

## [0.3.1] - 2026-07-18

### Added

- Jellyfin and Emby playback rules now use persisted native completed-watch snapshots; Playback Reporting remains optional enrichment for durable event and duration data

### Changed

- Playback data now refreshes every 15 minutes by default, and stale rule previews refresh it on demand without requiring a full media sync

### Fixed

- Automatic deletion now revalidates playback-sensitive candidates against fresh watch state before removing them
- Move instead of delete now honors the configured Arr action and verifies source-folder cleanup immediately after moving

## [0.3.0] - 2026-07-18

### Added

- Added a versioned, scoped-token automation API for candidates, lifecycle events, movies, series, protections, task schedules/history/runs, and system status
- Added dedicated Swagger, ReDoc, and OpenAPI documentation containing only the supported external API
- Added durable candidate lifecycle webhooks with encrypted credentials, automatic retries, restart recovery, and delivery history in the new Integrations settings page

### Changed

- Existing delete/move webhooks are migrated to durable lifecycle endpoints, and their legacy editor/configuration is removed so Integrations is the single source of truth
- Organized the external API into stable v1 domain modules with granular least-privilege scopes, discovery links, consistent pagination, and cursor-based event polling
- Background jobs now use a bounded, priority-aware command pool so safe work can proceed concurrently while task runs
- Updated dependencies:
  - ruff to 0.15.22
  - uvicorn to 0.51.0
  - platformdirs to 4.10.1
  - zensical to 0.0.51
  - filelock 3.30.3

### Fixed

- Docker build importing a desktop module it does not need that could sometimes result in a crash at startup
- Jellyfin/Emby **Playback users** rules now use the media server's current watched state, preventing stale Playback Reporting events from matching the wrong users
- Candidates now recovers from invalid saved sort preferences instead of failing to load
- Move instead of delete now carries language-tagged sidecars and logs why a shared source folder was safely retained
- Move instead of delete now safely merges existing destination folders and deduplicates identical files without overwriting conflicts

## [0.2.6] - 2026-07-16

### Fixed

- Hotfix for 0.2.5 failure to launch importing utils from the excluded Desktop module

## [0.2.5] - 2026-07-16

### Changed

- Updated FastAPI to 0.139.2

### Fixed

- Empty movie folders left behind after move cleanup are removed when safe
- Desktop client unable to launch tasks since v0.2.3:
  - Task isolation now launches a dedicated child-task mode so heavy tasks return proper results in frozen Windows builds

## [0.2.4] - 2026-07-15

### Changed

- Season-folder moves now remove the empty series folder left behind when that was the last remaining folder

## [0.2.3] - 2026-07-13

### Added

- Rule conditions and nested groups can now be temporarily disabled/enabled
- Heavy scheduled tasks now run in short-lived child processes by default to release retained post-task memory back to the OS
- Added task memory logging and cleanup for heavy sync, cleanup scan, playback, IMDb, and AniList tasks
- Task execution modes are now explicit, with heavy tasks isolated and lightweight tasks kept inline
- Now logs memory snap shots in debug mode
- Arr tags rule conditions can now match with regular expressions (`matches regex` / `does not match regex`)

### Changed

- Move instead of delete now preserves sidecar/folder assets more safely
  - Item-scoped movie folders move as a folder so posters, subtitles, trailers, extras, and metadata come with the media
  - Mixed folders, such as season folders or multi-version movie folders, stay conservative and only move the selected file plus same-stem sidecars
  - Move cleanup logs now make it clear that post-move \*arr/media-server cleanup failures do not fall back to destructive deletion
- Now aggressively releases RAM back to OS
  - Reclaimerr would idle after a while at about 1 GB of ram, this should take it back down to base line after tasks ~180 MBs of ram
  - Windows uses threaded subprocesses for tasks to instantly release RAM back to OS upon completion of task
  - Unix utilizes asyncio subprocesses for tasks to instantly release ram back to the OS upon completion of tasks
- Optimized task for AniList parsing
  - Skips movie/series updates when AniList values are unchanged
  - Clears stale AniList fields only when needed
  - Commits changed denormalized rows every 500 updates
  - Added tests for AniList
- IMDb ratings now use a separate cache database so large refreshes no longer bulk-write the main app database causing slowdowns/freezes during heavy write periods
- User last seen is best effort with a long time out if a more important task is currently writing

## [0.2.2] - 2026-07-12

### Fixed

- Bug where you could not save a rule with automatic deletion enabled with a blank (default) delay

## [0.2.1] - 2026-07-12

### Changed

- Service bootstrap now retries initialization briefly so transient startup/proxy delays are less likely to leave services unloaded

### Fixed

- Scheduled sync/cleanup tasks no longer disappear for the whole process when the main media server is temporarily unavailable during startup
- Manual sync tasks now reload enabled services before running and fail with a clear error instead of completing silently when no main media server is available
- Main media server sync skip messages now log as warnings so startup/service issues are visible without debug logging

## [0.2.0] - 2026-07-11

### Added

- Rule editor now has an explicit "Automatic Deletion" switch, with delay settings only shown when enabled
- Added the ability to move episodes as this feature was previously blocked to Movie/Season/Series only

### Changed

- Verbiage for movie action in general settings
- **Auto delete** is now controlled **per rule** instead of **globally**:
  - Delete Cleanup Candidates task can now run normally, but it only deletes candidates produced by rules that opted into auto-delete
  - Candidates whose matched rule does not enable auto-delete now show Not enabled for matched rule(s) instead of implying a pending delete date
  - Default review periods remain global defaults, but they are just defaults for rules that opt into auto-delete
  - Updated docs with these changes
- **Move** is now controlled **per rule** instead of **globally**:
  - If this was previously enabled ALL of your rules will be migrated with this set to enabled automatically but all new rules will utilize the default of disabled
  - Manual Delete also honors rule-level move behavior
  - Candidate API now exposes delete_operation: "delete" | "move" so the UI can explain what Delete will do
  - Updated docs with these changes

### Fixed

- Moving files instead of delete would sometimes result in the folder structure not being retained
  - Move helpers now preserve folder structure under the matched path mapping root in
  - Movie moves no longer flatten into the destination root
  - If no path mapping matches, file moves preserve the immediate media folder instead of dropping the file directly into the destination
  - Existing destination files/directories are no longer overwritten; the move fails safely
  - Added unit testing for movie structure preservation, fallback behavior, collision safety, directory moves, and flat season moves

### Removed

- Global auto delete setting has been removed from General settings

## [0.1.11] - 2026-07-10

### Added

- Rule size fields now accept human-friendly B, KB, MB, GB, and TB values while preserving byte-based rule payloads
- Added new rule fields:
  - Title
  - Radarr movie IDs
  - Sonarr series IDs
  - Favorited/watchlisted
  - Favorite/watchlist users
  - Favorite/watchlist user count
  - Season position by air date
  - Episode position by air date
  - Collection sibling last watched
  - Days since collection sibling watched
  - Media server user rating

### Changed

- Revise verbiage for 'canonical season episode inventory unavailable' to something that is a bit more clear
- Updated rule editor dropdown/scoping so the new fields only show where valid
- Updated dependency niquests to 3.20.1

### Fixed

- Season-inventory preview warnings now count only evaluated seasons affected by the current rule and include example titles

## [0.1.10] - 2026-07-07

### Added

- Sonarr's canonical series status is available as a rule field for series, season, and episode targets, with fail-closed multi-instance handling
- ARR action diagnostics (logging)
  - Logs now show
    - Resolved action: delete, unmonitor, or remove_if_empty
    - Source: matched rule or global fallback
    - Matched rule IDs
    - Configured fallback
- Implemented the complete request notification lifecycle
  - Admin notifications for new deletion/protection requests, cancellations, and deletion failures
  - Requester notifications for successful or failed deletions
  - Separate settings toggles and compact/standard formatting
  - Admin-only permission validation centralized
  - Alembic migration added (existing admin-message subscriptions carry over to new-request notifications)
  - Added notification mapping, preference, scope, and permission tests
- Rule field combobox; can now search for the field you want to utilize in your rule
- Arr tags rule operators **contains_substring** and **does not contain** substring (thanks @code-boar)
- Added a sort by deletion date for candidates

### Changed

- Dependencies
  - Updated Apprise to 1.12.0
  - Updated Granian to 2.7.9
- Requester watch evaluation now combines completed Plex, Jellyfin, and Emby watch snapshots with completed Tautulli history
- Jellyfin and Emby Playback Reporting remains available to playback activity rules but no longer treats partial sessions as completed requester watches
- Seerr request data now preserves the specific seasons and request timestamp for each season
- Playback snapshots now retain per-user, per-episode watch state instead of only series level activity
- Duplicate playback evidence is consolidated using the latest qualifying watch timestamp
- Added a database migration for persisted per-user episode watch snapshots
- Explicitly state for TMDB rating we use a 0-10 scale instead of a 0-100 in docs/rule node editor
- Preview for tmdb rating shows **TMDB Rating** instead of **Rating** in the reasons preview

### Fixed

- Season watch-completion rules now use Sonarr's complete known episode inventory, preventing missing or future episodes from being treated as already watched
- Metacritic count pill not styled the same as the others
- Plex episode history responses that expose series IDs through `grandparentKey` now populate series, season, and episode requester-watch rules correctly
- Plex watch history performs a one-time full rebuild after the TV parser upgrade so previously skipped episode plays are backfilled
- Seerr requester-watch rules now evaluate individual TV episodes, preserve per-season request dates, honor provider-native completion state, and require complete requester progress for season and series targets
- Partial movie and episode sessions no longer satisfy `Seerr requester has watched`
- Seerr requester identities are automatically enriched from the Seerr user directory before explicit watch user mappings are applied
- Seerr `requester has watched` now works correctly for Series, Season, and Episode rule targets
- Episode targets only match episodes actually watched by the requester after requesting that season
- Season targets require every local episode in that requested season to be watched
- Series targets require all regular episodes across the requester’s requested seasons to be watched
- Multiple requesters playback progress is no longer incorrectly combined
- Later season requests no longer reset playback progress for previously requested seasons
- Un-requested seasons and episodes no longer inherit the requested state of the entire series
- Seerr declined and failed requests are excluded from requested-state evaluation
- Season 0 specials are excluded from series completion requirements
- Seerr usernames, display names, and email identities are automatically resolved through Seerr’s user directory (manual mappings remain available as a fallback)
- Tautulli playback identities are treated as Plex identities for requester matching
- Plex episode history using grandparentKey is now correctly associated with its series
- Plex performs a one-time requester watch snapshot rebuild to recover episode history omitted by the previous parser

## [0.1.9] - 2026-07-02

### Added

- Detailed playback unknown logging

### Changed

- Rules
  - Cleaned up playback activity rules
    - Renamed field **Playback activity exists** to **Imported playback activity**
    - Editor now only offers is true and is false
    - Preview explains totals are calculated before library filtering
    - Unknown playback targets are explicitly shown as matching neither value
    - Documented that manually marking watched doesn’t create playback events
    - Existing saved rules remain compatible

### Fixes

- Docker: Granian now replaces the shell and runs as PID 1, ensuring Docker's SIGTERM reaches it directly during container shutdown

## [0.1.8] - 2026-07-01

### Added

- Rules
  - playback.usernames
    - Usernames are pulled straight from Jellyfin/Emby but Plex **requires** Tautulli for this rule to work properly
  - Added a username rule node/picker in the frontend

### Changed

- Improved verbiage for auto deletion in candidates page
- Updated backend dependencies
  - apscheduler to 3.11.3
  - fastapi to 0.139.0
  - pillow to 12.3.0

### Fixes

- Fixed misleading label **Playback users** it is now **Playback user count**

## [0.1.7] - 2026-06-30

### Added

- Information section in media server settings for some additional details on initial setup
- Descriptions for Radarr, Sonarr, Seerr, Tautulli, MDBlist, and OMDb service configurations
- Additional information for metadata tasks
- Rules
  - arr.days_since_file_added
    - Added nullable Radarr/Sonarr dates added on dates
    - Syncs Radarr movie files and Sonarr episode files with season/series roll-ups
    - Added API fields, sorting, UI labels, and arr.days_since_file_added rules
    - Added focused regression tests and documentation
  - seerr.last_requested_at
  - seerr.days_since_last_requested
- Auto delete delayed periods
  - Global defaults: movies 14 days, TV 7 days
  - Optional per-rule override; longest matched delay wins
  - Candidate API/UI shows delay, deadline, and countdown
  - Scheduled deletion reports waiting; manual actions bypass delays
  - Daily 2 AM default while preserving existing schedules
    - **Note: if you previously had this running on more than a 24 hour task I'd suggest dropping it down to 24 hours since it makes sense for this task to run once per day**

### Changed

- Add tests for file op jobs to mitigate sqlite lock/race issues
- Organized tasks for metadata
  - Split up MDBlist and OMDb into their own tasks
    - If you was using these before MDBlist will run on your existing schedule and OMDb will be set to a new default
  - Improved the verbiage around what each task is for
- Updated dependencies
  - Alembic to 1.18.5
  - Authlib to 1.7.2
  - Cryptography to 49.0.0
  - FastAPI to 0.138.2
  - Granian to 2.7.8
  - Niquests to 3.20.0
  - PyJWT to 2.12.1
  - Slowapi to 0.1.10
  - Sqlalchemy to 2.0.51
  - Basedpyright to 1.39.9
  - Pytest to 9.1.1
  - Ruff to 0.15.20
  - Uvicorn to 0.49.0
  - Pyinstaller to 6.21.0
  - Pystray to 00.19.5
  - Platformdirs to 4.10.0
  - Filelock to 3.29.4

### Fixed

- Propagate database errors instead of misclassifying them as provider failures
- SQL error that could happen with duplicates when inserting playback history

## [0.1.6] - 2026-06-25

### Added

- Dependency [python-iso639](https://github.com/jacksonllee/iso639)
- Dependency [svelte-dnd-action](https://github.com/isaacHagoel/svelte-dnd-action)
- Rule conditions and nested groups can be reordered or moved between groups with accessible drag handles
- Manual task to refresh durable playback history without running a full media sync
- MDBList and OMDb service configurations for provider-backed external ratings
- Scheduled task to refresh Rotten Tomatoes, Metacritic, Trakt, and Letterboxd ratings
- Per-user page access controls with a configurable default for newly created non-admin users
  - _Note: existing users will not be affected by this change - you will need to re-assign them to the new default if desired_
- Automated protection rule outcome:
  - Rules can create managed protections instead of deletion candidates
  - Managed protections reconcile during cleanup scans and take precedence over candidate rules
  - Manual protections remain unchanged
- Rules:
  - media.year
  - tmdb.original_language
  - tmdb.origin_country
  - tmdb.runtime_minutes
  - media.container
  - video.bitrate_kbps
  - video.bit_depth
  - audio.bitrate_kbps
  - subtitle.track_count
  - subtitle.has_forced
  - movie.version_count
  - series.tmdb_season_count
  - series.library_season_count
  - sonarr.latest_season_has_unaired_episodes
  - sonarr.latest_season_has_finale
  - playback.has_activity
  - playback.play_count
  - playback.total_duration_minutes
  - playback.longest_duration_minutes
  - playback.unique_user_count
  - playback.last_activity_at
  - playback.days_since_last_activity
  - rottentomatoes.tomato_meter
  - rottentomatoes.tomato_vote_count
  - rottentomatoes.popcorn_meter
  - rottentomatoes.popcorn_vote_count
  - metacritic.metascore
  - metacritic.vote_count
  - metacritic.user_score
  - metacritic.user_vote_count
  - trakt.rating
  - trakt.vote_count
  - letterboxd.score
  - letterboxd.vote_count
  - Rule Documentation:
    - Target scopes and condition groups
    - Operator and missing-metadata behavior
    - Field units and scope reference
    - Language/country normalization
    - Plex/Jellyfin/Emby bitrate handling
    - Movie version-count warning
    - TMDB versus library season counts
    - Sonarr latest-season episode-state rules
    - Durable Playback Reporting and Tautulli history rules
    - MDBList/OMDb external rating fields
    - Recommended preview workflow
    - Complete rule API endpoint list

### Changed

- Collection mutations are now executed in 100 item batches
- Sonarr episode-state rules inspect only the latest regular season, reuse per-scan results, and limit episode requests to eight concurrent calls per Sonarr instance
- Playback Reporting and Tautulli now feed one durable provider-neutral event ledger. Tautulli history is read in one paginated ungrouped pass, and unavailable provider data fails closed during cleanup scans.
- Media, candidates, and protected entries now display cached Rotten Tomatoes, Metacritic, Trakt, and Letterboxd ratings when available.
- MDBList parsing now uses the structured `ratings[]` provider sources and stores observed rate-limit headers in the refresh summary.
- MDBList and OMDb settings now appear under Metadata Providers with fixed API endpoints instead of editable base URLs.
- Metadata Provider settings now show per-refresh request usage and cached movie/series coverage for MDBList and OMDb.
- MDBList external rating refreshes are paced between requests, with a standard 1 second delay and optional supporter-mode 0.2 second delay.
- Membership queries paginate past 1000 items
- Missing Jellyfin IDs are skipped and logged
- HTTP failures now include status, method, endpoint, and response context
- Falsey 404 responses correctly trigger compatibility fallback
- Sonarr series metadata is fetched once per instance and reused across rule evaluation within each cleanup scan or preview
- Improved language handling:
  - Tags like `en`, `eng`, and case variants now normalize to `eng`
  - Regional tags like `en-US` and `fr-FR` now normalize to `fra`
  - Rule missing operator identifies unknown languages
  - Plex, Jellyfin, Emby, movie, season, audio, and subtitle ingestion now share normalization
  - Plex requests detailed metadata when lightweight stream metadata lacks languages
- Updated Granian to 2.7.7
- Metadata for media is now small pills instead of the large card. There was just too many to many to fit in a card cleanly throughout the UI.

### Fixed

- Playback-history provider refreshes now decrypt stored service API keys, use Tautulli's incremental history date filter, and redact API keys from provider HTTP errors.
- New Jellyfin/Emby media-login users now inherit admin role on first provisioning when the media server reports them as administrators.
- Dev
  - Ruff not targeting desktop/scripts

## [0.1.5] - 2026-06-19

### Changed

- Sonarr/Radarr, media servers, and Tautulli can now be deleted
  - Main media server still cannot be deleted without swapping it out for another main server first
  - Radarr/Sonarr deletion cleans ARR references, disables dependent rules, and removes scoped path mappings

### Fixed

- Unable to disable a no longer active service if Reclaimerr couldn't reach a connection to it

## [0.1.4] - 2026-06-19

### Changed

- Rule node editor now supports 10 groups total and up to 4 nesting
  - Substantially improved layout for the rule editor
  - Rules are now in ABC order on the rules page

## [0.1.3] - 2026-06-18

### Fixed

- Fixed Leaving Soon deletions and moves leaving stale linked collection items in Jellyfin, Emby, or Plex. Reclaimerr now prunes affected managed collections before destructive actions, blocks the action if pruning fails, and reconciles collection membership afterward.

## [0.1.2] - 2026-06-16

### Added

- Mypy tests

### Changed

- Updated docs
- Frontend dependencies updated (vite-plugin-svelte, vite)

### Fixed

- Desktop application not launching for the last few updates

## [0.1.1] - 2026-06-13

### Changed

- Plex SSO and OIDC now authenticate in a new window rather than inline to support iframe embedding

## [0.1.0] - 2026-06-12

### Added

- Rule for TMDB genres
  - Added a TMDB genre rule picker modal
- Rule for media server collections _(does require a full scan)_
  - Added a media server collection rule picker modal
- Additional metadata for candidates on all views
  - Library name
  - Watch count
  - Added date
  - Last viewed

### Changed

- Change 'Date Added` to 'Flagged' for candidates for clarity
- Updated Granian from 2.7.6 to 2.7.7

## [0.1.0-beta.30] - 2026-06-09

### Changed

- Updated dependency Niquests to v3.19.1

### Fixed

- Update HTTP status code from UNPROCESSABLE_ENTITY to UNPROCESSABLE_CONTENT
- Plex could fail when querying episodes with very large libraries/slow IO, this has been resolved with pagination for: Collections, Episodes, Movies, and Series where applicable

## [0.1.0-beta.29] - 2026-06-04

### Added

- Add documentation link to about page
- Implement pallette theme selector for indigo (default), ocean, ember, and slate

## [0.1.0-beta.28] - 2026-06-03

### Added

- Add **opt-in** automatic deletion task
  - Must be enabled in **Settings -> General** and in the **Tasks** page
- Ability to de-select arr instance in rule editor
- Add **Application URL** in **Settings -> General** for Plex and OIDC callback URL generation behind reverse proxies

### Changed

- Improve path resolution between arrs and Reclaimerr
- Update operator labels for clarity and enhance rule validation tests (existing rules don't need anything adjusted)
  - contains_any -> matches any
  - not_contains_any -> matches none
  - contains_all -> matches all
  - not_contains_all -> does not match all

### Fixed

- Filename regex matching would throw an error when there was no media to run against when creating a rule
- Plex and OIDC auth redirects now use the configured **Application URL** when present, preventing Plex login from landing on `localhost:3000` or an HTTP callback behind strict Docker/Granian reverse proxies
- Plex login button not being enabled on initial launch of application even if configured
- Issue sometimes with the UI hanging on certain browsers

## [0.1.0-beta.27] - 2026-06-01

### Added

- Added Plex 'favorite' handling
  - Plex favorites are actually handled via **watchlists**
  - Plex users **must** authenticate via Plex with Reclaimerr
- Rule preview now shows the count of active, favorited, and protected media to give the user more information on why their rule might not be showing a specific result

### Changed

- Rule `Arr tags` rule operator has been tightened up to only contain operators that make sense for it
- Improved tag detection for the arrs

### Fixed

- Rule `Arr tags` could be inaccurate when running rules against them
- Dashboard would show media count that had been soft deleted

## [0.1.0-beta.26] - 2026-05-30

### Added

- Rules
  - Movie collections (TMDb) rule
    - New inline collections rule picker so users can see what Collections are available, but they are also free to type the collections
      - API endpoint to parse collections from the backend
  - Added operators **contains all** and **does not contain all** for list based rules
- Collection name for movie in candidates and info

### Changed

- Improved error handling and logging substantially for all HTTP calls
- Settings > System is now organized alphabetically
- Sync now collections TMDb collection data

### Fixed

- Rule node editor could get slightly cramped on some screens
- Issue with Plex authentication

## [0.1.0-beta.25] - 2026-05-29

### Added

- Rule
  - **Seerr requester has watched**
    - Makes it possible for deletions when movies/episodes are watched by the requester so they can automatically be cleaned up after
  - **Season watch percentage**
  - **Season fully watched**
- Added new settings tab **User Signals**
  - Built inline compact favorites viewer to browse what titles your users have favorited
  - Can now map Seerr users to their media server usernames via a new mapping component
- Added the ability to support **Leaving Soon**
  - Works on Jellyfin, Emby, and Plex
    - Plex displays the titles in the collection based on the library where as the others put it in a single place
  - Automatically refreshes this during candidate syncs
  - Allows renaming the base (keeps track of it to update/clean up the old name)
  - Cleans up the collection when Leaving Soon is disabled
- Added session management
  - Added new house keeping task to trim old sessions
- Added generic OIDC support
  - Button in the login screen that will show up if it's been enabled by the administrator
  - Added new settings tab to setup OIDC
- Added media-server account sign-in and identity linking
  - Added login-time authentication for **Jellyfin/Emby** (username/password)
  - Added login-time authentication for **Plex** via PIN redirect/callback flow
  - Added persistent `media_user_identities` storage to track source identities per media server
  - Added automatic account resolution/linking at sign-in (existing link, email match, case-insensitive username match, or create user)
  - Added admin notice generation when a media identity matches multiple local users and requires manual linking
  - Added admin APIs for media identity management
    - List identities
    - Link identity to a local user
    - Unlink identity from a local user
  - Added media identity linking controls to **Settings -> Users**
  - Added media auth provider discovery endpoint for the login screen

### Changed

- Updated dep FastAPI
- Each media server now keeps a snapshot for who watched what
  - Snapshots are now gathered during syncs and as needed
- Rule validation now enforces field compatibility for the selected `target_scope` across create, preview, import, and update
- Rule editor field picker is now filtered by target scope (Movie Version, Series, Season, Episode) and shows incompatible legacy conditions inline
- Reworked login UI to use a compact method switcher instead of stacked auth sections
  - Local / Media / SSO modes now render one active flow at a time
  - Media provider selector now uses service SVGs and cleaner labels
- Updated account password behavior for media-auth users without local passwords
  - Users without a local password can set one without entering a current password
- Updated dependency Granian to v2.7.5
- Updated dependency apprise to v1.11.0

### Fixed

- Candidates and Protected mobile view had some visual bugs
- Rebuilt media detail modal to look much nicer on mobile
- Delete button in notification on mobile spilling over
- Log level validation from env could still sometimes not be set
- `watch.never_watched` advanced rules now evaluate correctly for Series and Season targets (including stale watch timestamps after re-adds)
- Invalid field/target-scope rule combinations no longer fail silently; API now returns clear 422 validation errors
- Path rule validation is now operator-aware for both `media.path` and `media.file_name`; literal operators no longer get treated as regex, and invalid scope criteria are pruned correctly in the rule editor
- `media.file_name` rule matching now falls back to path basename when explicit filename metadata is missing, so AND combinations like folder path + filename regex evaluate correctly
- `media.path` literal operators now treat folder values as path prefixes (not just exact file-path matches), and the path browser is only shown for regex mode to avoid operator/value mismatches
- Spacing between label/input in pattern picker for Path
- Path mapping for deletions/multi arr
  - Added mapped path comparison helpers for media-server paths vs Arr root paths
  - Movie version deletion now promotes to Radarr only when the selected version set covers the full Radarr movie entry
  - Multi-Radarr ambiguity now fails closed into media-server fallback instead of broad Arr deletion
  - Season and episode deletion now try all Sonarr refs ordered by path match, then fall back to the media server when enabled
  - Episode "not found in Sonarr" no longer hard skips when media-server fallback can delete it
- Logging in via email on local auth would fail

## [0.1.0-beta.24] - 2026-05-23

### Added

- IMDb ratings
  - IMDb vote count & rating to the rule engine
  - New task to refresh IMDb ratings daily (can be disabled if the user does not want IMDb)
    - This task daily will grab IMDb official rating data sets and update the database with the current ratings (these data sets are only refreshed once every 24 hours so running this task more than that is fruitless). There are guards that check the hash/304 not modified header that will prevent running if nothing has changed
- AniList anime ratings
  - Vote count, popularity, and favorites to the rule engine
  - New task to refresh AniList ratings daily (can be disabled if the user does not want AniList)
- Candidates view now shows date added metadata

### Changed

- Now shows IMDb rating data on candidates, protected pages, and movie/series information modals
- Now shows AniList rating data on candidates, protected pages, and movie/series information modals
- Border of posters have been themed based on media type
- Slightly increased the size for some of the posters
- Improved how candidates are scoped at the episode level, will now group if all episodes in a season or all seasons in a series are selected in the bulk selector to protect
- Bulk selector modal is now blocked during processing until it's completed

### Fixed

- Log level not being passed through from env
- Arr instance selector in mobile was too large
- Arr instance in mobile buttons was not centered vertically
- Bug protecting episode scoped candidates

### Removed

- Media type badge from Protected

## [0.1.0-beta.23] - 2026-05-21

### Added

- Support for Seerr requested by username based rules
  - During rule preview this will be accurate and cached TTL for 5 minutes, during live candidate scans this will be grabbed from Seerr every single run
  - If you have a rule utilizing this feature and it fails there will be a notice in the UI alerting you that there is an issue communicating with Seerr and the rule will be disregarded until this is resolved
  - Users are parsed upon opening a rule (if Seerr is enabled) and will be displayed via a "Seerr User Picker" modal
    - Internally the user IDs from Seerr are utilized but visually you'll be able to see them by name (this was needed in case users names changed on Seerr)
- New house keeping task to clean up admin notices older than 90 days automatically (read or unread)
- Option in **Settings -> General** to add exclusion to the **\*arr** that is enabled by default
  - With this option on Reclaimerr will now add to the exclusion list for the arr automatically to prevent lists/syncs automatically re-grabbing that title
- Support ignore **Jellyfin/Emby** user favorites _(currently this feature isn't supported on Plex)_
  - During preview user favorites are snapshot every 10 minutes to avoid hitting the server over and over again while users are testing rules but they will be up to date always during live candidate scans
  - Added a setting in **Settings -> General** to enable/disable this feature and a box to add the usernames you'd like to automatically ignore their favorites
    - Supports copy/paste for specific users or all users and displays which users currently has favorites

### Changed

- Rebuilt the admin notice system
  - Can now mark read/unread on notices
  - Notices can have context/links etc

### Fixed

- Side bar light mode text was barely visible for notices panel
- Radarr deletion logic when media deletion is disabled and the user is deleting a movie version. _(Reclaimerr now checks whether a version-scoped movie candidate actually represents the full Radarr movie entry. If it does, for example the movie only has one known version, Reclaimerr safely promotes it to a normal Radarr delete. If it is truly partial, for example one version selected but another version still exists, Reclaimerr will not use Radarr because that could delete files the user did not select)_

### Removed

- System alert banner _(this can be handled via the notices panel)_

## [0.1.0-beta.22] - 2026-05-19

### Added

- File operation queue system
  - Before when you moved/deleted a file it would be a **blocking** process - which means you'd have to wait until it was complete right on your screen. Now we queue moves/deletes to be done and keeps track of them providing some high level progress of what is being done
- Add history page - displays reclaimed media and clean up activities with filtering options
  - Add history page to sidebar (nav)
- Close button to all toasts
- Select all button in Candidates route for current page
- Requests now shows a notification dot if there are pending requests

### Changed

- Improve handling of jellyfin/emby playback reporting plugin data retrieval
- Improve grabbing episode data from all users on Emby/Jellyfin
- Improved error handling for testing notifications
- History has been moved to it's own dedicated route
- Improve deletion request handling
- Enhance user feedback for approved deletion requests
- Improved access control on navbar
- Rule editor keys are now grouped and organized in ABC order where needed for easier navigation
- Optimistically backfill Candidates as they are moved/protected/deleted if available
- Substantially enhanced the speed/efficiency of checking of status bar updates for notifications
- Updated numerous backend dependencies (alembic, apprise, argon2-cffi, cryptography, pillow, pydantic-settings, pyjwt, python-dotenv, sqlalchemy[asyncio], and tenacity)

### Fixed

- Candidates overflowing on mobile with long rule names
- Fix mobile menus not wrapping properly in Candidates route
- Fix bulk select buttons not wrapping properly on mobile in Candidates route
- About, Account, General, Notifications, Tasks, and Rule loading spinners was not consistent with the rest of the app
- Fix on about not showing header during loading like the other routes

### Removed

- Removed history from Settings
- Removed history from Candidates

## [0.1.0-beta.21] - 2026-05-17

### Added

- New task to check for updates (defaults to running once per hour - can also be disabled completely if desired)
  - Option to disable **optional** tasks
- New **Notices** modal that can be accessed via the bell icon on the sidebar
  - Will show up green if there is a notice (right now this is only hooked up to new updates)
- Added new api endpoint `info/update-status`
- General settings **\*Arr Default Behavior** options to either delete/unmonitor when deleting/moving media that is not a candidate + falls back for all other rules
- Dashboard now shows total size of movies/series on the 'Total' cards
- Added a **Auto** option to the dashboard size formatter - this intelligently selects the most appropriate size to show
- Now shows episode names when utilizing the scope **Episodes** in the rule previewer
- Env variable `LOG_RETENTION_DAYS` _(defaults to 30)_ to keep N daily rotated log files
- Candidates unified view with filters for movie/series
- Added a notification beside **Candidates** on the nav bar that will now be displayed if there is **any** candidates at all
- Can now clone rules
- Now remembers which tab was last used in Requests
- Now shows a 'DEV' badge when in dev on the top right hand corner of the screen

### Changed

- Add ability in the API to enforce enable/disabling tasks
- Rule preview system now sorts the results in an ABC-123-S01 order
- Improved alembic revisions internally
- Improved error handling of invalid season/episode combinations
- Move is only enabled for Series, Seasons, or Movie Versions (not episodes)
- **Series** cards now show episode count instead of season count (hovering the number will display the season/episode count in a tool tip)
- Candidates API now supports 'all'
- Poster sizes for candidates are all now the same and slightly larger
- Requests search/filter section now matches the rest of the program
- Media servers and services **Test** button now shows a green check instead of a toast on success
- All toast messages will now be colored based on their type (success, error, warning, etc.)

### Fixed

- Sometimes media could be left behind during a deletion request for episodes
- Several bugs for episode level protection/deletions
- Issue when calculating space in candidate views
- Issue when sorting candidates via row for Series - they are now grouped a lot more cleanly

## [0.1.0-beta.20] - 2026-05-15

### Changed

- Improve upsert on episodes to avoid any unique key constraints
- Only show count badge for movies if there is more than 1 movie version
- Only show count badge for series if there is more than 0 seasons

### Fixed

- Added_at field not being updated/valid during syncs/deletes of media
- Enhance media server removal logic with fallback checks in candidate deletion for sonarr/series
- During move the file would be deleted by the **\*arrs** BEFORE Reclaimerr could move it safely - now Reclaimerr moves the file, un-monitors/deletes (if enabled) and refreshes the arr so it has the updated information

## [0.1.0-beta.19] - 2026-05-14

### Changed

- Update macOS build configurations for ARM and Intel architectures (desktop)

### Fixed

- Now utilizes rescan instead of refresh for the **\*arrs**, this fixes an issue where when deletions happened it was not updated in the arr right away

## [0.1.0-beta.18] - 2026-05-14

### Added

- Added episode granularity
- Series candidates view now has collapsible season and episode level control
- New Rules
  - Series status (ended, continuing, etc)
  - **\*arr** monitored status
  - Free disk space
  - Seerr requested
- Now shows season counts and movie version counts on posters for movies/series tabs

### Changed

- Improved pulling from Tautulli and Jellyfin/Emby play back reporting plugin
- Substantially improved notification output with some customization on what is returned
  - Can now control a standard/compact message
  - Can now send N number of candidates found with a total of reclaimable space
  - New notifications are enabled by default on creation now

### Fixed

- Last viewed was in-accurate if a file was removed and re-added to a media server
- Fix wrapping issues on medium size screens for notification selection

## [0.1.0-beta.17] - 2026-05-11

### Added

- Can now initiate control **Candidate Sync Task** from the rules page
- Added option in General settings to enable/disable media server deletion/move fallback (enabled by default)
- Can now select **\*arr** action
  - Can delete completely
  - Can Unmonitor + Delete (i.e. removes the file but keeps the record in the arr unmonitored)

### Changed

- Add +2 pixels to top margin for all routes in mobile
- Nav bar customizations are now saved per user at the browser level (in case multiple users was to use the same browser)
- Improve arr instance handing and set tag to Disabled by default

### Fixed

- Inconsistent page widths/alignment on larger view ports
- Inconsistent vertical spacing throughout the pages
- Deletes via media server instead of arr after multi arr update
- Very rare edge case on determining the correct server during cleanup (wouldn't have actually caused any bugs on deletion)
- Nav bar customization not saved on refreshes

## [0.1.0-beta.16] - 2026-05-10

### Added

- In docker you can now pass in variables for timezone, PUID, PGID, and UMASK if desired
- New rules
  - TMDB release date
  - TMDB last air date
  - Season air date
  - Days since released
  - Days since first aired
  - Days since last aired
- Can now click the Reclaimerr logo/name to navigate to Dashboard
- Added a customizable menu (opened via the menu icon) for the side bar to hide unused tabs

### Changed

- arr instances are now enabled by default when creating new instances
- Now shows all arr instances even disabled ones
- TMDB fire icon is now filled/style a little better
- Re-position buttons in candidates view for move/delete
- Candidates view tables have been reworked to show more data at a glance
- Rules now lives in the sidebar instead of settings
- Reworked side bar visuals to be a bit more space efficient
- Updated niquests

### Fixed

- Sync issue that could happen in edge cases when a user still had old rules/candidates before the rule engine rework
- Edge case bug where count assignment would overwrite the version candidates count in very rare cases
- In some setups it was possible for Radarr to still monitor deleted movies that was a candidate from Reclaimerr
- TMDB section not visible in light mode
- Move button not visible in light mode for bulk select in candidates view
- Fixed candidates not showing the properly calculated resolution in some cases

## [0.1.0-beta.15] - 2026-05-08

### Fixed

- Multiple arr instances not showing on dashboard (UI bug only)
- Tautulli not enabling without a service restart

## [0.1.0-beta.14] - 2026-05-08

### Added

- Linked media sync now refreshes supplemental matches for movies, series, and seasons using stable path tails.
- Tautulli can now update movie, series, and season stats through mapped Plex IDs when Plex is a linked server instead of the main server
- Jellyfin/Emby Playback Reporting can now update movie, series, and season stats through mapped IDs when Jellyfin/Emby is linked instead of main

## [0.1.0-beta.15] - 2026-05-08

### Fixed

- Multiple arr instances not showing on dashboard (UI bug only)
- Tautulli not enabling without a service restart

## [0.1.0-beta.14] - 2026-05-08

### Added

- Now parses detailed mediainfo from media servers for movies and lightly gets what makes sense for series
- Candidates
  - Movie/Series & Season level media info (movies are more detailed)
  - Movie version control of deletions
  - Added TMDb section for a quick view of stats/link to the media (series will show current status as well)
- Multi \*arr multi instance
  - Added ability to name \*arr instance in frontend
  - Added ability to manage \*arr instances via API in backend
  - Support in ServiceManager
- Rule Engine
  - Rebuilt rule engine completely
  - Added support for complex logical rules via AND/OR and groups
  - Can now preview potential candidates based on the current rules selections
- Added rule importing/exporting to share rules with the new rule engine
- Now keeps history of reclaimed media (starting from **0.1.0-beta-14**)
- Dashboard
  - Reclaim history
    - Total space reclaimed
    - Total movies reclaimed
    - Total series reclaimed
- Added a section to **Candidates** API to view reclaimed history in a paginated format with filters/search
- Added path mapping toggle to General settings
- Added path mapping destination for movies & series
- Added api endpoint **/candidates/move** on the backend
- Added option to enable to move files instead of deleting in General setting
- Added move button that is visible _(when the option is enabled to move instead of delete)_ in settings to movies/series/seasons
- Added backend support to handle moving files
- Now cleans up related files and parent folder when deleting files where it makes sense (behaves similar to Sonarr/Radarr)
- Added \*arr tag rules
- **Jellyfin/Emby** will now pull watch data from the **Playback Reporting Plugin** if it's enabled/available for supplemental data
- Now supports **Tautulli** to supplement **Plex's** playback data
  - Added support in frontend to add it as service. If it's enabled it will automatically be used during all sync processes
- Desktop
  - Added a **Shutdown** button that will work for desktop mode in the **Settings -> General**. This allows users to easily shut Reclaimerr down if they lack a system tray _(This will not be functional for anything other than desktop)_
  - Now writes a **process ID** file _(reclaimerr.pid)_ in the **data** directory so users can kill this easily via scripting/terminal if needed
- Added useful information for each movie version/season that is requested to be protected in **Protected** requests for users such as filename, resolution, video codec, hdr flags, and file size
- Can now choose which version of files you'd like to protect for movies with multiple versions
- Added api/frontend controls for delete requests for users
- Add support for generic post action webhooks (Autopulse, etc.)
  - Added API support
  - Added frontend controls per arr instance (or all) in General Settings
- About
  - Added changelog viewer to break down release notes per version
  - Added a support section

### Changed

- When using Docker, see the compose example at `docker\compose.example.yml`. Add the media bind mount so Reclaimerr can remove extra files when items are deleted via your media server. Map the bind mount to the same path(s) your main media server uses to read media files; if you have multiple mounts, add them all and update the mappings in General Settings.
- Greatly improved resolution detection for ingested movies
- Upgraded niquests to 3.18.7
- Auto tagging configuration/tag suffix in general settings is now moved to per rule
- All switch elements should now use cursor-pointer
- Polished **Candidates** tab a little bit
- Candidates api endpoint **/candidates** now returns TMDB data
- Normalize all paths to be forward slashes internally when parsing from media servers
- Now parses season and episode paths on from the **main media server** _(episode granularity is still not in this update - but this is needed to ensure we're deleting/moving all the correct files)_
- Improved normalization of paths
- Improved style of action buttons for candidates
- Lock name for all services other than Sonarr/Radarr since we only will only have one instance for now
- Entire frontend now shows cleaner formatted file sizes (i.e. MB, GB, etc.)
- Info modal now sizes a bit better, cleaned up icons for buttons, changed 'Request' to 'Protect', and added 'Delete' request with hover tool tips
- Built an efficient fingerprint system to keep file signatures the same during name changes
- Movies & Series cards are now improved
  - Badges scale with the cards
  - Drop down menu to select requests/deletes quickly
  - Reworked lower buttons

### Removed

- \*Arr tagging in general settings (this is handled per rule now)

### Fixed

- Migration issue that could happen when jumping several version at once
- Arr tag requirements are now correctly set (A-Za-z0-9-) with a max of 50 that includes **-rec** for internal uses
- Media being parsed from other libraries that wasn't selected in the rule
- In rare cases posters could stretch
- Now deletes/un-monitors each season/series as all entries are removed
- Numerous loading spinners was not styled properly
- Username section in the side bar was not aligned properly
- Button not styled properly for Cancel Request in protection request
- A few nav items wasn't being styled for the full width correctly when selected

## [0.1.0-beta.13] - 2026-04-25

### Fixed

- Migration issue that could happen when jumping several version at once

## [0.1.0-beta.12] - 2026-04-24

### Added

- Rule Form
  - Path criteria for rules with optional regex filtering (@jeaboswell)
  - Series status to TMDB criteria for rules (@jeaboswell)
  - Notation about rule **Include Never Watched** stating how it can be unreliable when utilize Plex as a data point
  - Warning when a user sets up a rule that is only utilizing **Include Never Watched** that requires confirmation to continue
- Sonarr/Radarr
  - Retry on their GET routes (API lacks pagination for some reason)
  - Can now set timeout length from 30 - 3600 seconds to tune the length before it'll time out (in case of large libraries/slow systems/storage)

### Changed

- Unified Emby/Jellyfin to reduce duplicate code
- Refactor media sync for Emby/Jellyfin to use series creation date instead of earliest episode (@jeaboswell)
- Enhance media server deletion logic for cleanup candidates
- Updated FastAPI to v0.136.1
- Docker
  - Updated Granian to v2.7.4
- Loading spinners are now themed as the primary color

### Fixed

- Emby deletion fallback on cleanup
- Edge case on movie ingestion related to IMDb ID
- Fixed loading spinner in Rules page on loading (in production this will almost never be seen anyways)
- Logic related to never watched causing some candidates not to load up that should have

## [0.1.0-beta.11] - 2026-04-20

### Fixed

- Plex was not parsing all data correctly across all users/history
  - This will slightly increase the sync time
- Never watched false positives
- Test/Save button spacing on Radarr/Sonarr/Seerr settings pages

## [0.1.0-beta10] - 2026-04-19

### Added

- UserDataLastPlayedDate and UserDataPlayCount to emby api calls to improve accuracy (@phendryx)

### Changed

- Improve health check to prevent any potential false positives for Plex

### Fixed

- Ability to change host/port in the Docker release

## [0.1.0-beta9] - 2026-04-18

### Added

- Added support for Emby
- Dashboard
  - Added service url visible for each enabled service
  - Added icons for each available service

### Changed

- Dashboard
  - Service section in Dashboard will now only show services that are active
  - Services in Dashboard are properly capitalized
  - Now hides services that aren't enabled

## [0.1.0-beta8] - 2026-04-17

### Added

- Added the ability for desktop users to set **API_HOST, API_PORT, ADMIN_PASSWORD, and CORS_ORIGINS** via a **.env** file that is placed directly beside the executable
- Can now reset the **admin** password via `ADMIN_PASSWORD` env variable

### Changed

- Enhance Radarr and Sonarr ID resolution for movie and series candidates during tagging (if not yet cached from full scan)
- Improved accuracy of date time sort order for candidates
- Can now scan Plex items that are lacking TMDB data (usually due to legacy agents on Plex)

### Fixed

- A bug on desktop release showing wrong version in the logger
- Sidebar menu item not automatically scrolling out of the way when navigating on certain routes
- Plex's watch data was only being pulled from the user the token was generated from, this is now fixed and will display accurate watch history across all users (a full scan is needed to be ran to see these changes right away or wait for the scheduled run)
- Never watch filter returning false positives

## [0.1.0-beta7] - 2026-04-16

### Changed

- Improved false positives (for candidates where `added_at` is unknown they will now be skipped)
- Improved word wrap on the Reason column in candidates

### Fixed

- Add safe timestamp conversion method for invalid/out of range timestamps from Plex on Windows
- Plex false positives for **Never watched** and new items bypassing age filter
- Alignment of fields in rule form
- Failure on duplicate movie versions for initial ingestion

## [0.1.0-beta6] - 2026-04-15

### Changed

- Added a guardrail to prevent migration issues

### Fixed

- UI on initial setup page still implying there was strict password requirements

## [0.1.0-beta5] - 2026-04-15

### Added

- Alert system
- Now alerts when users switch their main server and they have stale library IDs for existing rules
- Resets "stale" jobs that was left over during a restart/shutdown during a running task

### Changed

- Improve Seerr API permission errors and log warnings a bit better
- Ensure old main server stays enabled during main server swap
- Relaxed password complexity, we'll let users be responsible for the complexity of their passwords
  - The only requirements are a min length of 3 and a max length of 64
- Increase time out for long running api calls for Plex, Jellyfin, Radarr, Seerr, and Sonarr

### Fixed

- Stale server entries after a main server swap
- Rules would not match with library IDs after a main server swap
- Added live lookup from Radarr/Sonarr if missing cached \*arr data (sync hasn't been ran since they was added)
- Don't scan library path after deletion if using media server to delete media directly
- Scan erroring out when invalid TMDB is parsed from a media server
- Fixed failure when migrating DB (table \_alembic_tmp_notification_settings already exists)
