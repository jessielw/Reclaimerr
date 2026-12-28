# Silo support in Reclaimerr

## Set up Silo

1. Open **Settings → Media Servers → Add Server** and choose **Silo**.
2. Enter Silo’s native URL, usually `http://silo:8090`, and an unscoped administrator API key. The account needs a primary Silo profile for TV file-version reads.
3. Select the movie and TV libraries to sync. If Silo and Reclaimerr see the same files at different paths, add a path mapping scoped to that Silo connection.

## What works

| Workflow | Behavior |
| --- | --- |
| Catalog sync | Use Silo as the main server or link it to an existing main server. Reclaimerr reads the real file paths and IDs, keeps individual versions distinct, and counts a single file that spans several episodes once. |
| Rules and playback | Preview rules against synced inventory and recorded playback. Recorded sessions retain separate account and profile IDs. The active-playback guard checks live sessions before a cleanup operation. |
| Favorites and watchlists | Favorites rules and protection use the movies and series returned by Silo's read-only admin profile catalog. Silo must advertise `profile_catalog` under `/api/v2/admin/users/capabilities`, and the connection needs an unscoped administrator API key. Reclaimerr combines profiles under each Silo account username. |
| Reviewed cleanup | Use the existing Radarr or Sonarr route when it can identify the file. With Silo as the main server, the Duplicates page can also remove an explicitly selected file when media-server fallback is enabled and Reclaimerr has write access to the file’s directory. It verifies the current Silo file ID, path and size, checks playback, requires a distinct surviving copy on disk, and requests a Silo rescan. |
| Leaving Soon and accounts | Reclaimerr manages Leaving Soon collections, membership and artwork. Media sign-in supports Silo password accounts, and administrators can import Silo accounts. |

## What is limited

| Limit | Why |
| --- | --- |
| Full household watch state | The admin playback log lists recorded sessions and omits imported watch history and manual watched marks. The admin watch summary returns totals. [Silo API key scopes](https://github.com/Silo-Server/silo-server/blob/main/docs/api-keys-api.md) · [Silo profile export](https://github.com/Silo-Server/silo-server/blob/main/docs/backups-api.md#profile-export-and-import) |
| Watchlist coverage | If someone watchlists a title before it enters a Silo library, the admin catalog can omit it until the profile opens the title or its watchlist. Silo can also hide fully watched series when the profile enables removal of watched titles from its watchlist. Omitted titles can still be eligible for cleanup. [Silo admin profile catalog](https://github.com/Silo-Server/silo-server/blob/main/docs/admin-users-api.md#catalog-and-libraries-profile_catalog-profile_libraries) |
| Scheduled cleanup with Silo as main | Reclaimerr pauses scheduled deletion and storage-pressure cleanup for a Silo main server. This is a Reclaimerr safety decision while household watch state is incomplete. Reviewed operations still use the verified routes above. |
| Silo-only source-file deletion | Silo exposes file paths and rescans, but the tested API has no original-library-file delete operation. When neither Arr nor a supported local operation can reach the file, Reclaimerr cannot remove it. A rescan can discover a removed file after another tool deletes it. [Silo admin catalog API](https://github.com/Silo-Server/silo-server/blob/main/docs/admin-catalog-api.md) |
| Shared episode files | A duplicate file spanning several episodes requires manual review. Deleting it as one episode could remove another episode’s only copy. Reviewed TV cleanup also requires compatible episode ordering where Sonarr routes by episode number. |

## Verification

The disposable WSL test ran Radarr 7.1.2 and Silo build [`fe7fb0e`](https://github.com/Silo-Server/silo-server/commit/fe7fb0e2a0cb6422f9e541c858598d67742c7107). Reclaimerr’s Radarr client deleted a generated movie file by its exact file ID. The file disappeared from disk, and Reclaimerr’s Silo client rescanned its folder. Silo dropped that file from its catalog and kept the control file.

Regression tests cover the local duplicate fallback, including rejection when the catalog changed, no distinct local copy can be kept, or a file spans several episodes. The live Radarr test exercised the clients directly. The queued Reclaimerr job and a live Sonarr deletion were outside that test.

## What can improve next

- Reclaimerr can enable scheduled cleanup for rules based on verified file metadata and routes once it can prove that the rule and its protections do not depend on missing profile data.
- Opt-in profile keys can provide more watch signals for the profiles that connect. A scoped admin endpoint for full per-title watched state would provide household coverage through one connection.
