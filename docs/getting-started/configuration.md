# Configuration

Reclaimerr is configured through General Settings, service settings, and a small set of environment variables for the runtime container or desktop process.

## Core Settings Areas

- **Media servers** - connect Plex, Jellyfin, Emby, Silo, Radarr, and Sonarr
- **Authentication** - choose allowed Local, Media, and SSO login methods, configure OpenID Connect, and customize SSO labels
- **General Settings** - path mappings, move destinations, public application URL, fallback deletion, Leaving Soon, and default auto-delete review periods
- **Tasks** - schedule scans, tagging, syncs, and optional auto-deletion
- **Notifications** - configure Apprise destinations, and an instance-wide SMTP server so users can be notified at their account email address. Non-admin users can use Discord, Telegram, Slack, Pushover, Pushbullet, and ntfy.sh right away; any other destination needs an admin to approve it first

## Silo

Add Silo in **Settings → Media Servers**. Use the native server URL, typically `http://silo:8090`, and an unscoped Silo administrator API key whose account has a primary profile. Select movie and TV libraries after the first library sync. If the containers see the media at different paths, set a path mapping for the Silo connection.

Silo accounts with an enabled password can sign in using **Media** authentication. Administrators can import Silo accounts from the media-user import dialog. Silo household profiles remain distinct in recorded playback.

Reclaimerr reads Silo's recorded playback, protects live sessions, and manages Leaving Soon collections through the native API. When Silo advertises `profile_catalog`, Reclaimerr also syncs the favorites and watchlist entries available in the admin profile catalog. Automatic cleanup pauses when Silo is the main server because its server-wide playback log omits imported watch history and manual watched marks. Reviewed deletion requires a compatible Arr or filesystem workflow. Silo's native API can rescan a path after removal.

See [Silo support in Reclaimerr](../usage/silo.md) for cleanup requirements and the features that depend on Silo's API.

## Sonarr versions and episode ordering

Reclaimerr uses Sonarr's `/api/v3` API for Sonarr v3, v4, and the v5 beta. Sonarr v5 retains this API but marks it deprecated. Read-only checks against v5.0.0.2569 verified series, episode inventory, files, and import dates; mutation contracts are covered by offline tests rather than live deletion tests.

Set Sonarr and your media servers to the same episode order. Reclaimerr recognizes aired/official, DVD, and absolute ordering. Plex show overrides take precedence over library defaults; Jellyfin and Emby use the series display order. Matching supported orders are allowed, including DVD. Other streaming or alternate order identifiers are treated as unknown until their numbering equivalence is supported.

Number-based cleanup is blocked when orders differ or cannot be verified. This includes season and episode actions, plus whole-show actions whose rules depend on watch data, episode inventory, or Sonarr import dates. The candidate's error identifies the affected instance. Correct the ordering, run **Sync Media**, and retry. Reclaimerr does not change server settings or translate historical episode numbers. Independent whole-series rules, such as title or year conditions, remain available.

## Environment Variables

See the [environment variable reference](../reference/environment-variables.md) for the complete list, defaults, and behavior across backend, Docker, desktop, and script settings.

`LOG_LEVEL` is read once at startup and there is no in-app switch for it, so raising it means setting the variable and restarting the container. Confirm it took effect by looking for the `Log level: LogLevel.DEBUG` line the API logs on boot - if that line says `LogLevel.INFO`, the variable did not reach the container and debug lines will be missing no matter what else is configured.

Email notifications are configured under Settings - Notifications, in the **Email server (SMTP)** panel, which only administrators see. Enter the host, port, encryption mode (STARTTLS, SSL/TLS or none), optional credentials and a from address, then use **Send Test Email** to confirm it works. The password is encrypted at rest with `ENCRYPTION_KEY` and is never returned to the browser; leaving the field blank on a later save keeps the stored one. Once it is enabled, each user can add an **Email** destination from the same page, and it is delivered to the address on their account unless they enter a different one.

### Custom email templates

By default an email is the same short text as the other notification channels. To send your own HTML instead, put a file named after the event in `<data dir>/templates/email/`, for example `delete_request_execution_succeeded.html`. The event's detail dropdown on an **Email** destination then offers a **Template** choice alongside the built-in detail modes (for **New Cleanup Candidates**, the `max items` setting still limits how many grouped titles are included, including when **Use for everyone** is enabled). Nothing changes for destinations that keep a non-template mode, and only **Email** destinations are affected.

To use a template for everyone without asking each person to change their dropdown, turn on **Use for everyone** for the event in the editor. Every Email destination then receives the template for that event, whatever its dropdown says, and the dropdown shows **Template (set by admin)**. The choice is stored in `settings.json` next to the templates.

Templates are plain HTML with `{{token}}` placeholders. Values are HTML-escaped, a token with no value renders as nothing, `{{#if token}}...{{/if}}` keeps its content only when the token has a value, and `{{#each items}}...{{/each}}` repeats its content for each entry in a batch notification such as **New Cleanup Candidates** (blocks of the same kind cannot be nested, while `{{#if}}` can be used inside or around `{{#each}}`). The text of the `<title>` element is the subject line, and it can use tokens too. There is no scripting, so a template can only use the values below.

| Token | Value |
| --- | --- |
| `actor` | Who made the request, in the emails sent to administrators |
| `recipient_name` | Display name (or username) of the person receiving the email |
| `media_title`, `media_year`, `media_type` | Title, year and "Movie" or "TV show" |
| `request_type`, `is_deletion`, `is_protection` | "Deletion" or "Protection". The approved and declined emails are also sent for protection requests, so use `{{#if is_protection}}` and `{{#if is_deletion}}` to word both |
| `scope` | What was removed, such as the whole movie or a season |
| `poster_url` | Poster image URL, from TMDB (see below) |
| `size`, `size_bytes` | Size of the title, formatted or in bytes |
| `genres`, `overview`, `tmdb_id`, `imdb_id` | Media details |
| `reason`, `admin_notes` | The reason on the request, and the note an administrator added |
| `error` | What went wrong, for failed deletions |
| `requested_date`, `scheduled_date`, `deleted_date` | Dates like `8 Nov 2026`. `scheduled_date` is when an approved request will be deleted |
| `total_reclaimed` | Space reclaimed so far, as on the dashboard |
| `app_url` | Your Reclaimerr URL, when one is set |
| `request_id`, `event` | The delete request ID and the event name |
| `headline`, `subline`, `voice_subject` | One entry from `voices.json`, see below |
| `created_count`, `created_noun` | Number of newly matched cleanup candidates and singular/plural label (`cleanup candidate` or `cleanup candidates`) |
| `reclaimable_size` | Formatted total reclaimable space across the newly matched candidates |
| `shown_count`, `extra_count`, `extra_noun` | Number of grouped titles rendered in `items`, and the remaining count beyond `max_items` (empty when zero) with `title` or `titles` |

Inside `{{#each items}}...{{/each}}`, each entry also provides `title`, `year`, `media_type`, `scope`, `size`, `size_bytes`, `poster_url`, `reason`, and `file_name`. Outer tokens such as `app_url` remain available inside the loop, while matching item keys (`media_type`, `scope`, `size`, `size_bytes`, `poster_url`, `reason`) shadow the outer values.

Images must be reachable by the recipient, so use public `https://` URLs. Email clients do not load images from a private address. `poster_url` always points at TMDB's image CDN, which works even when Reclaimerr itself is not reachable from the internet; set `EMAIL_POSTER_BASE_URL` to use your own image proxy instead. A media server URL on a private network is never used, and the poster is left out.

There is a starter template for each supported event (new cleanup candidates, deletion completed, deletion failed, request approved, request declined, and the administrator emails for new delete requests, new protection requests, cancellations and failed deletions) in `backend/email_examples/` in the repository, and the editor offers them as a starting point.

#### Varied wording

Wording is optional. The starter templates use fixed text, so nothing here is needed to get a working email. If you would rather not send the same sentence every time, you can keep a list of alternatives and let each email pick one.

1. In **Settings - Notifications - Email templates**, open **Varied wording (optional)**, edit the list and save it. It is stored as `voices.json` next to the templates, and each entry has a `headline`, a `subline` and a `subject`:

   ```json
   [
     {
       "headline": "{{media_title}} is gone",
       "subline": "Hi {{recipient_name}}, {{size}} is free again.",
       "subject": "Deleted"
     },
     {
       "headline": "All done, {{recipient_name}}",
       "subline": "{{media_title}} was removed.",
       "subject": "Done"
     }
   ]
   ```

2. In a template, replace the fixed text with `{{headline}}` and `{{subline}}`, and use `{{voice_subject}}` in the title, for example `<title>{{voice_subject}}: {{media_title}}</title>`.

Each request always gets the same entry, chosen by its request ID, so a resent email does not change. Entries can use any of the other tokens. The list is shared by every template, so a failure email that uses `{{headline}}` would pick up the same cheerful lines. Keep fixed text in templates where that would read badly. Without a saved list, `{{headline}}` uses the same example list the editor offers.

As an administrator you can check a template with sample data at `GET /api/settings/notifications/email-template/<event>/preview`, which returns the rendered page.

### Webhook payload

An Apprise destination that uses the `json://` or `jsons://` scheme receives its usual `title` and `message`, plus a structured `reclaimerr` object, so a receiver can build its own message without parsing the text. Other destinations are unchanged, and existing `json://` receivers keep working because the field is additive.

```json
{
  "version": "1.0",
  "title": "Deletion Completed",
  "message": "Deletion completed for Perfect Crown",
  "type": "success",
  "reclaimerr": {
    "version": 1,
    "event": "delete_request_execution_succeeded",
    "url": "https://reclaimerr.example.com/#/requests",
    "recipient": {
      "username": "alex",
      "display_name": "Alex",
      "email": "alex@example.com"
    },
    "context": {
      "request_id": 4,
      "request_type": "Deletion",
      "media_title": "Perfect Crown",
      "media_year": 2026,
      "media_type": "series",
      "scope": "Series",
      "reason": "Requested by Alex",
      "admin_notes": null,
      "error": null,
      "poster_path": "/ocXkHSslrSWMz2ZJGl5MjF6dQr3.jpg",
      "media_size_bytes": 29291190541,
      "tmdb_id": 123456,
      "imdb_id": "tt1234567",
      "genres": ["Comedy", "Drama"],
      "overview": "A short synopsis.",
      "requested_at": "2026-11-18T19:07:21",
      "executed_at": "2026-11-18T21:25:52"
    }
  }
}
```

`event` is the notification type, and `recipient` is the account the destination belongs to. `context` holds whatever Reclaimerr knows about the event, so the fields differ by event type; `poster_path` is a TMDB image path and `media_size_bytes` is the size of the whole title. `url` is the matching page in Reclaimerr and is `null` when no Application URL is set. Non-admin users still need an administrator to approve a `json://` destination before anything is sent to it.

Application URL is configured in General Settings. It is used for Plex and OIDC callback generation behind a reverse proxy, and it is what lets notifications link back into Reclaimerr. When it is unset, notifications are still delivered but contain no links.

## Login Background

Administrators can customize the instance-wide sign-in screen under **Settings → General → Login background**:

- **Default rotating backgrounds** keeps the existing media backdrops.
- **Uploaded image** uses one static JPEG, PNG, or WebP. Uploads can be up to 10 MB and 25 million pixels; they are resized to fit within 3840 × 2160 and stored under the configured static directory in `login-backgrounds/`.
- **Custom image URLs** replaces the default rotation with up to 50 direct HTTP or HTTPS image URLs, one per line. A single URL stays static; multiple URLs rotate in the listed order.

The rotation interval can be set from 5 to 300 seconds. Click **Save login background** to apply the selected source, URLs, and interval. Uploading or replacing a file stores it immediately; removing an active uploaded image restores the default backgrounds.

The dark overlay remains in place. Images that fail to load are skipped, and the default backgrounds are used if no custom image loads. URL images load directly in visitors' browsers, so their hosts must allow image embedding. Use HTTPS image URLs when Reclaimerr is served over HTTPS. Login artwork and configured URLs are available before sign-in.

## Login Methods and Recovery

Administrators can choose **Local**, **Media**, and **SSO** under **Settings → Authentication → Login Methods**. All are allowed by default; Media and SSO only appear on the login page when their providers are configured. Disabled methods reject new sign-ins through the API as well as disappearing from the page. Existing sessions stay signed in. These controls do not change API-token access or trusted proxy authentication.

At least one configured method must remain allowed. Reclaimerr rejects settings that would remove every usable method, including disabling the last SSO provider or disabling/deleting the last media server when it is the only allowed method. **Restore defaults** selects all three methods; click **Save** to apply. Before disabling Local, test that your administrator account can sign in through an allowed provider.

If an external provider fails or your admin identity cannot sign in:

1. Set `AUTH_FORCE_LOCAL_LOGIN=true` in the process environment or the `.env` file loaded by Reclaimerr. For Docker Compose, add it to the service's `environment` or `env_file`, then recreate the container with `docker compose up -d --force-recreate reclaimerr`.
2. Restart Reclaimerr if running outside Docker and sign in with an existing local admin username and password. The override enables Local without changing saved methods or resetting credentials. If the password is lost, use the existing `ADMIN_PASSWORD` startup reset.
3. Under **Settings → Authentication**, restore Local or fix another method and click **Save**.
4. Remove `AUTH_FORCE_LOCAL_LOGIN` and restart/recreate again. A recovery notice remains visible while the override is active.

A trusted proxy that rejects requests before they reach Reclaimerr still needs its own recovery path. For an unrecognized proxy username, see `FORWARD_AUTH_ALLOW_LOCAL_FALLBACK` below; `AUTH_FORCE_LOCAL_LOGIN` does not bypass proxy identity checks.

### SSO Auto-Login

`AUTH_SSO_AUTO_LOGIN=true` skips the login page and signs in with SSO when it is configured and allowed. The login page still appears after signing out, after a failed SSO sign-in, and at `/?auto_login=0`. `AUTH_FORCE_LOCAL_LOGIN` disables it.

## Import Users from a Media Server

Users with **Manage users** permission can import accounts under **Settings → Users → Import from media server**.

1. Select an enabled Jellyfin, Emby, or Plex server and choose **Preview users**.
2. Review the proposed local usernames. New accounts are selected by default; already linked identities, disabled server users, and unsupported Plex profiles are skipped.
3. Check any suggested existing-account links you want to confirm. For a conflict, choose **Add to identity links**, close the dialog, and select its local account in **Sign-In Identity Links**. Refresh the import preview after resolving it.
4. Expand **Access for new accounts** to change the role, permissions, or page access. Choose **Review selection** to check the selected users and open a confirmation screen showing each account action and the access new accounts will receive. **Back to selection** preserves your choices.
5. Choose **Confirm import** to apply the selected changes together. Reviewing does not change any accounts. If any selected user has changed or a write fails, none of the selected changes are applied; refresh the preview before retrying.

New accounts default to the **User** role, **Request** permission, and configured default page access. They have no local password and are linked to their media-server identity immediately. Enable media sign-in to let users log in through their server. Trusted proxy sign-in requires the exact displayed local username, which may differ from the media-server username. Email is optional for Jellyfin and Emby and is never invented from a username. Plex import requires a sign-in-capable account with an email; managed profiles are not supported.

Existing accounts keep their password, profile, role, permissions, page access, and enabled/disabled state. Matching ignores case and checks both email and username. A match is a suggestion, not an automatic link. Multiple matches, or a username belonging to an account with a different email, require manual resolution. Media-server administrator status does not automatically grant administrator access in Reclaimerr.

User managers can only grant access they hold, except for administrator-configured default page access, and cannot link accounts with access exceeding their own. Only administrators can provision or link administrator accounts. Import supports directories of up to 1,000 users. Repeating an import skips identities that are already linked.

Import establishes accounts and identity attribution; it does not acquire user tokens, backfill ownership, send invitations, or change login settings. Plex features that require a user's token still require that user to sign in. Integrations can use the scoped [External API](../reference/api.md#user-import).

## Import Users from CSV

Users with **Manage users** permission can bulk-create accounts under **Settings → Users → Import CSV**.

1. Choose **Download CSV Template**.
2. Add one user per row, keeping the four columns in this exact order.
3. Upload the file and choose **Preview CSV**.
4. Correct any errors, upload the corrected file, and preview again.
5. Choose **Import Users** to create the accounts marked ready.

```csv
username,email,display_name,password
jane_doe,jane@example.com,Jane Doe,
localuser,local@example.com,Local User,temporary-password
```

| Column | Rules |
| --- | --- |
| `username` | Required; 5–32 letters, numbers, underscores, or hyphens. |
| `email` | Valid email address; required if password is blank. |
| `display_name` | Optional; 3–32 characters when supplied. Defaults to username. |
| `password` | Optional; 3–64 characters when supplied. Users must change it at first local login. |

Use UTF-8, comma-separated CSV, up to 1 MB and 1,000 users. Blank rows are ignored. Surround values containing commas with double quotes. Leading and trailing whitespace in values is trimmed.

New accounts have the **User** role, **Request** permission, and configured default page access. Roles and permissions cannot be supplied in this CSV.

Matching uses email first, ignoring case, then username. Existing accounts are skipped without changing their password, profile, or access. Duplicate usernames or emails within the CSV, ambiguous existing matches, and usernames belonging to a different email are errors. Any error blocks the entire import. The server checks matches again when importing.

A blank password creates an account without local password sign-in. The user must sign in through an enabled external method that matches that account, or an administrator must set a local password later. Media sign-in retains its existing email/username matching and identity linking behavior; CSV import itself does not verify or link external identities.

Passwords are hashed on import and omitted from preview responses. If you supply temporary passwords, the CSV contains them in plain text; distribute them securely and remove the file when finished.

## Trusted Proxy Authentication

Reclaimerr can trust a username asserted by Authelia or another forward-auth reverse proxy instead of requiring a local sign-in. This is disabled by default, and it never creates accounts or grants roles: it only maps an asserted username onto an existing, active Reclaimerr user. When Local login is allowed in Authentication settings (or AUTH_FORCE_LOCAL_LOGIN recovery is enabled), local sign-in works for requests where the trusted proxy does not assert an identity.

```env
FORWARD_AUTH_ENABLED=true
FORWARD_AUTH_USER_HEADER=Remote-User
FORWARD_AUTH_TRUSTED_PROXIES=172.18.0.4
# Optional: identity provider sign-out endpoint
FORWARD_AUTH_LOGOUT_URL=https://auth.example.com/logout
```

!!! warning "Configure the proxy to strip the header, not just overwrite it"

    Reclaimerr rejects any request that carries two values of the identity
    header, so a proxy that *appends* its own header to a client-supplied one
    already fails safely: the duplicate is refused. The dangerous case is a
    proxy that passes the client's header straight through unchanged on
    requests where the auth step did not set one. Strip the header before the
    auth step runs, not after it, so there is nothing left for the auth step
    to accidentally pass through.

    Caddy example using `forward_auth` with Authelia:

    ```caddy
    reclaimerr.example.com {
        route {
            # Strip any client-supplied identity header before authentication runs,
            # so it can never survive into the upstream request.
            request_header -Remote-User

            forward_auth authelia:9091 {
                uri /api/authz/forward-auth
                copy_headers Remote-User
            }
        }

        reverse_proxy reclaimerr:8000
    }
    ```

    The `route` block matters here: Caddy's built-in directive order runs
    `forward_auth` before `request_header` by default, regardless of the
    order they are written. Without `route`, the header would not actually be
    stripped before the auth step runs.

    `Remote-User` here is the default. If `FORWARD_AUTH_USER_HEADER` is set to
    something else, strip that header name instead of `Remote-User`.

Create the Reclaimerr user first, then enable the feature. The asserted username must match an existing Reclaimerr username exactly, including case. A mismatch produces a 401 on every request, plus a log line naming the asserted username.

You do not need a second account to line the two names up. An administrator can rename any existing user, including the initial `admin`, from **Settings -> Users** by editing the user and changing the Username field. Renaming does not sign the user out and keeps their reclaim history, since accounts are tracked by ID internally. If the renamed user signs in through the proxy, update the proxy to assert the new username as well.

If you get locked out, for example the feature was enabled before the matching user existed, set `FORWARD_AUTH_ALLOW_LOCAL_FALLBACK=true` and restart. Sign in locally, create the matching user, then remove the variable and restart again. While the variable is set, an admin notice stays visible in the sidebar as a reminder to turn it back off.

`FORWARD_AUTH_TRUSTED_PROXIES` takes a comma-separated list of direct proxy IPs and CIDRs: the address of the reverse proxy container or host itself, not the client behind it. It rejects both `*` and all-address ranges such as `0.0.0.0/0` or `::/0`.

For a trusted-proxy session, the sidebar logout control only appears when `FORWARD_AUTH_LOGOUT_URL` is set, since signing out of the identity provider is the proxy's job, not Reclaimerr's. When it is unset, the logout control is replaced by a "Managed by SSO" label. This does not apply to a local session started through `FORWARD_AUTH_ALLOW_LOCAL_FALLBACK` recovery mode: that session gets the normal logout button regardless of `FORWARD_AUTH_LOGOUT_URL`.

## Multi-Server Setup

- Pick exactly one media server as the main server.
- Keep all connected servers pointed at the same physical media library.
- Use path mappings if the media server paths do not match local paths.

The main server is the only source of library and file-version rows. Every other configured server is linked: it contributes watch state and same-media matches, but never library contents.

In **Settings -> Media Servers**, pick a type from the **Server type** list and choose **Add server**. Each server is configured in its own dialog -- name, base URL, API key or token -- and joins the list below once it saves, so a server is either fully configured or not there at all. The first server added becomes the main server automatically. Every server of the same type needs its own name, since a name identifies that server's libraries everywhere they are shown.

Changing which server is main is the **Set as main** action on any linked server's card, confirmed first because it starts a full resync. **Edit** reopens the same dialog for an existing server, and a linked server can be deleted from its card; the main server cannot be deleted or disabled while it holds that role.

Every library records the server it came from, and with more than one media server configured that server's name is shown beside it -- in a rule's Library picker, on candidate and media views, and in the reason a rule gives for matching. Two servers can each hold a library called `Movies`, and the provider logo alone does not say whose. With a single media server the name is left off, since there is nothing to tell apart.

Changing which server is main replaces the library list with the new server's. Rules scoped to a library the new server does not have are reported as stale in the sidebar rather than silently retargeted -- which matters most for Jellyfin and Emby, where a library's id is derived from its path and two servers holding a library at the same path report the same id.

Each media server card in **Settings -> Media Servers** has its own **Sync** button and reports when that server was last synced. Syncing the main server runs the full media sync (libraries, movies, series, then every linked server). Syncing a linked server refreshes only that server's watch data and supplemental matches, so it neither waits on nor blocks the others. The dashboard shows each server's own last-sync time, labelled main or linked.

### Multiple Seerr Instances

Radarr, Sonarr and Seerr each support several named instances, added from the **Instance** selector at the top of their settings tab. A request frontend usually sits beside each media server, so an Overseerr and a Jellyseerr can be configured side by side.

Every Seerr instance is queried for the same question and the answers are combined: a title counts as requested if any instance holds a request for it, and its request age is that of the newest live request on any instance.

Movie cleanup preserves Seerr request history, including requests for any remaining HD or 4K copy. Retained completed requests still count for title-level requester conditions. After the media server and Radarr reflect the removal, Seerr's Media Availability Sync can make the removed quality requestable again. To refresh sooner, run **Media Availability Sync** under **Settings → Jobs & Cache** in Seerr. Availability may need to be refreshed manually on request servers without this job. Series deletion clears the series and its requests on each configured instance.

Requesters are identified per instance, because a Seerr user ID only names a person within the Seerr that issued it. Rules and requester watch mappings therefore record `instanceId:userId` rather than a bare number, and the same person with an account on two Seerrs counts as two requesters. See [Rules](../usage/rules.md#seerr-requester-watch-state).

## Disabling Or Deleting Offline Services

Service configuration changes do not require the external service to be online. An existing Radarr, Sonarr, Seerr, Tautulli, Tracearr, Jellyfin, Emby, or Plex configuration can be disabled or deleted while that service is unreachable.

## Tracearr Playback History

Tracearr requires its stable public API v2, available in Tracearr 2.0.0 and newer. Add the Tracearr base URL and a public API key, choose **Discover servers**, then confirm the Tracearr server that belongs to each configured Plex, Jellyfin, or Emby server. One Tracearr instance can cover multiple media servers.

A binding selects the single durable history provider for that media server: Tracearr replaces Tautulli for a bound Plex server and Playback Reporting for a bound Jellyfin or Emby server. Reclaimerr never combines those durable event streams or silently falls back when the selected Tracearr source is offline. Jellyfin and Emby native current-watch snapshots remain complementary and are still used where applicable. Remove a binding to return to the prior durable provider; retained events are remapped without double-counting.

- **Disable** keeps the saved URL, credentials, and related configuration for later use.
- **Delete** permanently removes the service configuration without contacting the external service.
- Enabling a service or saving a new enabled configuration still requires a successful connection test.
- The active main media server cannot be disabled or deleted. Assign another configured media server as main first.

Deleting a Radarr or Sonarr instance also performs local dependency cleanup:

- stored media references for that instance are removed;
- the instance is removed from explicitly assigned rules; a rule is disabled only when that removal leaves it with no selected ARR instances;
- path mappings scoped only to that instance are removed.

The Settings page reports when dependent rules or path mappings were changed. Review any disabled rules before enabling them again and select the intended ARR instances.

## Safety Settings Worth Reviewing

- `Allow Media Server Fallback Deletion` - controls whether Reclaimerr may delete _through_ the media server. It does not stop Reclaimerr keeping the library in step: after Radarr, Sonarr, or Reclaimerr itself removes files, the media server is always told to re-check the affected path, which is a read-only scan and deletes nothing. See [Deletion Flow](../usage/deletion-flow.md).
- `Default ARR Delete Behavior`
- `Add Arr Import List Exclusions on Delete`
- `Default Auto-Delete Review Periods`
- `Warn requesters before deletion`
- `Move Destination Folders`

## Resetting The Admin Password

Set `ADMIN_PASSWORD` in the environment, start Reclaimerr, sign in with the new password, then remove `ADMIN_PASSWORD` again.

If an admin account already exists, Reclaimerr resets that account's password on startup. If no admin account exists yet, Reclaimerr creates the initial admin account with that password.
