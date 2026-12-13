# Commands and permissions

## Discord commands

Commands use the configured channel IDs. `!help [command]` and `!whoami` work in every command department under that department’s access rules.

| Department | Use |
| --- | --- |
| #headquarters | AI, Nextcloud file operations, private feedback, cached services and changelog reading. |
| #administration | Owner diagnostics, quota, user management, share review, AI memory reset, maintenance, changelog publishing and feedback inbox. |
| #uploads | Upload attachments and inspect upload history. |
| #ideas | Submit, view and manage ideas. |
| #briefing | Request manual previews or archived editions. Scheduled editions also appear here. |
| #announcements | Receive published maintenance notices and changelogs. |

Nextcloud health monitoring, incident notifications and infrastructure reporting make zero Gemini calls. The `!status`, `!health`, `!reset`, and `!nc` commands also make zero Gemini calls. Each `!ai` turn sends up to 6,000 UTF-8 bytes of recent history and makes at most five Gemini requests including tool follow-ups. The SDK uses one HTTP attempt per request. An HTTP 429 starts a cooldown of at least 60 seconds.

## Users and permissions

`OWNER_ID` is the sole administrator. The owner manages access from #administration and follows the same command routing as other users. Commands accept numeric Discord user IDs and user mentions. New users start without Nextcloud directories. Unauthorized accounts receive no command results.

| Command | Behavior |
| --- | --- |
| `!whoami` | Show your role and granted permissions. |
| `!help [command]` | Show commands available under your grants and examples for one command. |
| `!users [page]` | List the owner and authorized users. |
| `!user add <ID or mention>` | Authorize a user with the defaults below. |
| `!user remove <ID or mention>` | Revoke access and clear that user’s overrides, directory grants, and upload default. |
| `!user info <user> [path page]` | Show role, permissions, and authorized directories. |
| `!user grant <user> <permission>` | Enable an individual permission. |
| `!user revoke <user> <permission>` | Disable an individual permission. |
| `!user geminirpm <user> <limit>` | Set a user’s Gemini requests per minute. Use `--clear` to restore the configured default. |
| `!user allowpath <user> "/Documents"` | Authorize an existing directory and its descendants. |
| `!user denypath <user> "/Documents"` | Remove that grant. Any separate grant on an ancestor still covers its descendants. |
| `!user uploadpath <user> "/Documents/Incoming"` | Set an existing, authorized upload default. Use `--clear` to clear it. |

From #administration, authorize a member with `!user add` and their ID or mention. Use the same ID or mention with `!user allowpath` to grant a directory. Set a default with `!user uploadpath` after verifying the route. Use `!user remove` to revoke authorization. Reauthorization starts with default grants. Earlier memory, workspace files, and ideas remain associated with their author’s Discord ID.

| Permission | Default | Scope |
| --- | --- | --- |
| `ai` | Allow | Gemini and create-only writes to the user’s isolated workspace. Other grants govern coarse AI availability checks. |
| `status`, `health` | Allow | Agent and Nextcloud availability for regular users. Detailed metrics are reserved for the owner. |
| `briefing`, `briefing_archive` | Allow | Manual previews and archived editions, respectively. |
| `nc_browse`, `nc_search`, `nc_metadata`, `nc_link` | Allow | Browse, recursive search, metadata, and authenticated links for granted directories. |
| `nc_share` | Allow | Request a public read-only share. The owner confirms creation. |
| `upload` | Allow | Upload attachments to an authorized, verified directory from #uploads. |
| `idea_submit`, `idea_view` | Allow | Submit and view your suggestions. |
| `reset` | Owner only | Request a private confirmation to reset one user’s public headquarters history. |
| `nc_quota` | Deny | The quota command is owner-only in #administration. Existing stored grants are retained. |
| `nc_download` | Deny | Retrieve files from explicitly authorized directories. Grant only to users who should receive file contents. |
| `upload_history`, `services`, `feedback` | Allow | Read your upload records, view service information and updates, and submit private feedback. |
| `manage_users`, `manage_ideas`, `confirm_shares` | Owner only | Manage access, administer suggestions, and confirm public shares in the owner’s DM. |
| `manage_service` | Owner only | Manage planned maintenance and the changelog, view feedback, and read administrative statistics. |

For recognized non-AI server commands the bot attempts to delete the message and sends responses and errors privately. If deletion fails, the bot still delivers the response privately. A failed DM withholds the response. Wrong-channel commands receive private directions when the requester has permission. Department commands run in the server. Private confirmation buttons are used for public shares, AI memory resets and idea deletion.

AI prompts and replies stay in #headquarters. Public AI uses only the invoking user's public history in that channel, and can check coarse availability or create a new file in the user's isolated workspace. Private historical turns, private file reads, authenticated Nextcloud tools and owner diagnostics stay outside the public AI context. Keep secrets out of Discord prompts. `!reset [Discord ID or mention]` in #administration defaults to the owner’s own public headquarters history. A private confirmation expires in two minutes and clears only the scope it displays.

Uploads show progress and basic confirmations in #uploads. Detailed receipts are private. The bot removes the attachment message after the entire batch is verified and durably recorded. Failed, partial, rejected and interrupted batches keep the original message. Scheduled briefings, incident alerts, and recovery notifications use their configured destinations.

Each AI workspace admits new files up to a total of 32 MiB and 200 regular files. Nested files count, including files from older releases. The total uses each file's logical byte length, including UTF-8 encoding for new text, and excludes other users' workspaces. Existing files and ordinary read access are preserved when a workspace exceeds either limit. New writes wait for a workspace-local lock before counting and publishing, so concurrent bot writes share the same quota. Quota refusals end the turn and go only to the requester’s DM. The existing 100,000-byte limit per new file still applies.

Permission changes take effect without a restart and invalidate affected confirmations. The bot rechecks access before external actions and before releasing sensitive results. An already-dispatched read or Gemini request can finish, and a local write can complete in the user’s isolated workspace. An active upload stops at its next check. If Nextcloud has already received a write or share request, it may commit the action. Inspect Nextcloud before retrying an uncertain operation. Nextcloud controls revocation of public links that already exist.

## Nextcloud WebDAV

Use #headquarters for file operations and #administration for quota. Paths are relative to the application account’s files root. The owner can use the root. Regular users must specify a path covered by an explicit grant. Quote names and paths that contain spaces. The `!health` command and periodic monitor work with `NEXTCLOUD_URL` alone.

| Command | Behavior |
| --- | --- |
| `!nc ls "/Reports"` | Browse a directory. Omit the path for the root. Append a page number, such as `!nc ls "/Reports" 2`, to continue. |
| `!nc find "budget" "/Reports"` | Search recursively for a file name fragment using Nextcloud's WebDAV `SEARCH` method. Omit the directory to search from the root. The command shows up to 20 matches and reports when results are truncated. |
| `!nc stat "/Reports/budget.xlsx"` | Show size in bytes, modification and creation times in UTC, MIME type, file ID, and ETag where available. |
| `!nc quota` | Show available and used bytes for the configured account, including the quota status when Nextcloud reports an unlimited, unknown, or uncomputed value. |
| `!nc link "/Reports/budget.xlsx"` | Generate a sign-in link. Recipients need a Nextcloud account with access to the item. |
| `!nc share "/Reports/budget.xlsx"` | Request a public read-only link for a file or folder from #headquarters. |
| `!search "budget" ["/Reports"]` | Search your granted folders for a name. With no path, searches non-overlapping authorized roots and displays up to 20 matches. |
| `!quota` | Alias for `!nc quota`. |
| `!download "/Reports/budget.xlsx"` | Send the file by DM. Also accepts a verified upload reference whose history you may view. Requires `nc_download` and a current path grant. |

Owners see the exact path and scope immediately. A regular user’s request appears in `!shares` in #administration for ten minutes. Run `!shares <request ID>` to review it. Click **Create read-only public link** in the owner’s DM within two minutes. The bot checks the Discord user and channel and consumes the confirmation once. It stages a password-protected link and activates it by share ID only after verifying its target and the current grant. The link goes to the owner and, for a user request, to the requester’s DM while their grant is still valid. Nextcloud controls password policy, link expiration and revocation. If the bot reports an uncertain result, look up the generated share label in Nextcloud before retrying. [WebDAV operations](https://docs.nextcloud.com/server/stable/developer_manual/client_apis/WebDAV/basic.html) · [WebDAV search](https://docs.nextcloud.com/server/stable/developer_manual/client_apis/WebDAV/search.html) · [OCS Share API](https://docs.nextcloud.com/server/stable/developer_manual/client_apis/OCS/ocs-share-api.html)

Use the private Nextcloud commands for metadata, file contents and sign-in links. Direct downloads handle up to 8 MiB with a single active buffered transfer and a 25-second deadline. The bot checks the file version and exact length, and checks SHA-256 for reference downloads. For a larger file or unknown length, it uses an authenticated sign-in link if the user also has `nc_link`. A sign-in link requires the recipient’s own Nextcloud access.

### Directory and account boundaries

The bot checks exact path segments before use and filters returned WebDAV metadata to the requested directory or search subtree. Use paths as displayed in Nextcloud and quote names containing spaces. Encoded-looking segments, traversal, and ambiguous separators are rejected. Authenticated links require the recipient’s own Nextcloud sign-in and access. Keep the application account separate from the backup account. Keep backup storage outside the application account’s shares, mounts, and aliases. The `.splatcloud-backups` segment is hidden and rejected anywhere in a path. Set `NEXTCLOUD_BACKUP_DIR_NAME` to protect an additional backup directory basename, including in the separate owner reader service if used. Directory rules supplement Nextcloud account and mount permissions.

See [Owner catalogue](owner-catalogue.md) for private owner-DM Nextcloud catalogue modes.

## Upload Discord attachments

Attach one to ten files and send `!upload` or `!upload "/Documents"` in #uploads. People with channel access may see attachment messages before deletion. The channel shows progress and basic outcomes. The bot sends validation errors and detailed receipts privately. After Discord confirms the terminal channel receipt, the bot tries to remove its processing message for successful, failed and mixed batches. It removes the source message only after every attachment has been verified and durably recorded. If receipt delivery is unconfirmed, both messages are kept. Check `!myuploads` before retrying an upload without a receipt.

The owner’s default is `/Uploads`. Regular users can specify an authorized directory or use a default set by the owner. In the configured channel, `/Uploads` is the fallback for regular users with a grant to that directory. The directory must exist and pass the WebDAV route check. Each message saves its files in one new random subdirectory. Original filenames are preserved. Duplicate filenames and malformed CDN redirects fail the affected attachment. Other attachments can still succeed.

The channel shows progress and a compact batch receipt with each attachment’s verified, failed, uncertain, or unattempted outcome, filename, size, elapsed time, and reference. The requester receives detailed receipts in DMs with the recorded destination and an authenticated sign-in link when authorized. A closed DM still allows the channel confirmation. If access changes mid-batch, the bot can send the numbered outcomes. Uploads make zero Gemini calls.

`!myuploads [page]` shows your upload history. `!recent [page]` shows your own history, or all tracked uploads for the owner. `!uploadinfo <reference>` shows the recorded destination, time, size, verification outcome, and hash when available. A fresh metadata check needs a current path grant. Historical verification still appears if the file was later moved or deleted. The live availability field reports the result of comparing the recorded path and file identity. Upload history begins when the bot records a transfer. The bot commits an uncertain checkpoint before each write and promotes it only after verified readback.

| Setting | Default | Bounds or meaning |
| --- | --- | --- |
| `UPLOAD_CHANNEL_ID` | Required | Numeric ID of the #uploads text channel. |
| `SPLATCLOUD_OWNER_UPLOAD_DIR` | `/Uploads` | Specific default directory for the owner. |
| `SPLATCLOUD_UPLOAD_VERIFIED_DIRS` | `[]` | JSON array of exact verified parent directories selected by users. Each selectable parent needs its own entry. |
| `SPLATCLOUD_UPLOAD_FILE_MIB` | `20` | 1–20 MiB per file. |
| `SPLATCLOUD_UPLOAD_BATCH_MIB` | `24` | 1–80 MiB per message, at least the per-file limit. |
| `SPLATCLOUD_UPLOAD_CONCURRENT` | `2` | 1–3 concurrent messages globally. |
| `SPLATCLOUD_UPLOAD_PER_USER` | `1` | 1–3 concurrent messages per user, up to the global limit. |
| `SPLATCLOUD_UPLOAD_TIMEOUT` | `90` | 10–300 seconds for the batch. The Discord CDN connection timeout is five seconds. HTTP inactivity is limited to 15 seconds. |

The bot streams the original CDN bytes into one anonymous `/tmp` file per active batch before it writes to Nextcloud. This includes HEIC and HEIF. The default two concurrent batches use up to 40 MiB for attachment contents. Three can use 60 MiB of the 64 MiB `/tmp` tmpfs. Scratch files use host memory, are released at the end of each transfer and stay outside Restic’s data paths. Scratch exhaustion fails the affected file before a Nextcloud write. The bot follows at most two redirects per CDN attempt and validates the hostname and attachment path at each hop. It retries a short or eligible transient CDN read once within the original batch deadline and byte budget. Every attempt must match the advertised size exactly. Rejection logs include advertised bytes, received bytes and the numeric CDN Content-Length when available. [Discord attachment metadata](https://docs.discord.com/developers/resources/message#attachment-object)

The bot reserves a single cryptographically random 128-bit directory with WebDAV `MKCOL` and proceeds only on HTTP 201. It checks the path grant and file absence, then sends `PUT` with `If-None-Match: *`. Success requires the same strong ETag on the `PUT`, Nextcloud metadata and streamed readback, plus exact size and SHA-256. Plan for an upload and a readback per successful file. [WebDAV collection creation](https://www.rfc-editor.org/rfc/rfc4918.html#section-9.3) · [Nextcloud WebDAV methods and checksum headers](https://docs.nextcloud.com/server/stable/developer_manual/client_apis/WebDAV/basic.html)

Before enabling uploads, run the route verifier against the exact parent with the application account. The operator check races two `MKCOL` requests on a synthetic collection, requires exactly one HTTP 201, checks rejection of a second reservation and an existing-file `PUT`, interrupts a transfer, and verifies the surviving bytes. The verifier removes its own verified canary file using a matching ETag, then confirms the collection is empty and has the same Nextcloud ID before removing it. Apply `--exclusive-canary` only when other clients can leave the synthetic collection untouched through cleanup. Nextcloud rejects matching ETag conditions on collection deletion, and its collection lock can allow child creation. The verifier reports the canary basename so an operator can inspect any state it cannot safely remove.

```sh
docker compose run --rm --no-deps --entrypoint python agent \
  -m verify_upload_route --exclusive-canary "/Uploads"
```

Add a parent to `SPLATCLOUD_UPLOAD_VERIFIED_DIRS` only after its route check passes and the operator approves enabling uploads. Repeat verification after changing the server, proxy, or storage backend. The reservation prevents competing bot requests from sharing a destination. Other Nextcloud clients with write access can discover, write to, move, or remove the collection. Use narrowly scoped Nextcloud permissions on the parent. Conditional PUT and integrity readback provide safeguards on the tested route, and file changes remain possible after verification. The test does not establish atomic creation for arbitrary filenames across external clients. Responses that indicate unsupported WebDAV behavior can pause uploads to the parent for that process. Inspect Nextcloud before retrying an uncertain write. The bot makes no automatic write retries or cleanup deletes.

## Suggestions

| Command | Behavior |
| --- | --- |
| `!idea <description>` | Save up to 1,500 characters with initial status Submitted. Use `!idea submit <description>` to start with a command keyword. |
| `!ideas [page]` | List your suggestions, five per page. |
| `!idea status <ID>` · `!idea view <ID>` | Show the author, creation time, last update, status, and any owner response. Regular users can view their own suggestions. |
| `!ideas all [page]` | List all suggestions from #ideas. Requires the owner. |
| `!idea set <ID> <state> [response]` | From #ideas the owner can choose `submitted`, `review`, `accept`, `develop`, `complete`, or `decline` and optionally add up to 500 characters. `approve` and `reject` remain aliases for `accept` and `decline`. |
| `!idea delete <ID>` | Request a single-use, two-minute deletion confirmation in the owner’s DM. |

Run all idea commands in #ideas. People with access to that channel can see the submitted command text. Responses, existing suggestions and decisions remain private. Ideas stay in SQLite and its backups. Commands make zero Gemini requests. The deletion confirmation becomes invalid if the idea changes after the owner opens it.

Set `IDEA_REVIEW_CHANNEL_ID` to a dedicated, owner-only #idea-review channel to queue new ideas for private review. The Accept and Reject buttons persist across restarts. Both buttons and the existing owner state commands use the same stored decision and private notification workflow. Give the bot View Channel, Send Messages, Embed Links and Read Message History there.

## Services and announcements

| Command | Behavior |
| --- | --- |
| `!services` | Shows the responding Discord agent, cached Nextcloud and private Jellyfin health, and public playback verification status. |
| `!uptime` | Shows the last 24 hours, 7 days, and 30 days of Nextcloud monitoring, plus the latest confirmed incident and its current state. Incomplete coverage produces an availability range. |
| `!maintenance start "Reason" [YYYY-MM-DDThh:mm+01:00]` | Owner-only. Records planned Nextcloud service maintenance and sends an announcement to the configured channel. The optional completion time includes a UTC offset. |
| `!maintenance status` · `!maintenance end` | Owner-only. Inspect or clear the persisted maintenance state. Ending it announces completion. The estimate does not end maintenance automatically. |
| `!changelog [page]` | Shows recent published versions and dates. |
| `!changelog publish [--announce] <version> "Title" "Description"` | Owner-only. Persists an entry and optionally posts it to the announcements channel. |
| `!feedback <message>` | From #headquarters, submit up to 800 characters with private delivery. The bot returns a reference and forwards the feedback to the owner's DM. The rolling limits are 3 per user and 30 overall per ten minutes. |
| `!feedback inbox [page]` | Owner-only. Reads persisted feedback, including items that Discord could not deliver. |
| `!stats` | Owner-only. Shows process uptime, release, authorized users, upload totals, storage, monitoring, SQLite usage, resources, and last confirmed backup when available. |

Set `ANNOUNCEMENTS_CHANNEL_ID` to the server text channel that should receive planned maintenance and opted-in changelog announcements. Maintenance remains active across restarts, and monitoring and backups continue during maintenance. A Discord delivery failure is reported privately. `!changelog` can still show the saved entry.

Set `JELLYFIN_HEALTH_URL` to a private relay endpoint. `!services` uses cached five-minute health observations. A first failure is Degraded, two adjacent failures confirm Unavailable, and a successful check clears the incident. Missing or stale observations show Unknown. Public playback shows Not verified. If Jellyfin responds while Nextcloud reports problems, the playback field identifies Nextcloud as a possible dependency. [Jellyfin monitoring](operations.md#jellyfin-monitoring)

Set `SPLATCLOUD_VERSION` to the installed release or public commit for `!stats`. Agent and Jellyfin backup timestamps come from independent markers written by host backup jobs. See [Backup status](operations.md#backup-status).

## Gemini limits and audit logging

`SPLATCLOUD_GEMINI_PER_USER_RPM` defaults to `12` and `SPLATCLOUD_GEMINI_GLOBAL_RPM` defaults to `30`. Both accept 1–600 requests per rolling minute, with the default per-user limit at or below the global limit. The owner can set an individual limit with `!user geminirpm`. The global cap continues to apply. Every SDK request counts, including tool follow-ups and manual briefing news summarization. Scheduled news summarization counts against the global limit and falls back to excerpts when needed. One interactive turn runs at a time. The five-request turn budget and HTTP 429 cooldown still apply. Rate windows reset at restart.

Audit records include action labels, Discord IDs, permissions, and outcomes. Upload records include the generated reservation basename before `MKCOL`, per-file outcomes, and the ordered batch outcomes. Operators can match the basename against the approved upload parent when reconciling an interrupted request. Upload records omit filenames, full paths, sign-in links, and signed CDN URLs. Keep audit log access private.

## Daily Briefing

Set the following values through the host's runtime settings or a private `.env`. The [.env.example](../.env.example) template contains schedule defaults and blank placeholders for the channel and location. Give the bot permission to send messages and embed links in the target channel.

| Setting | Behavior |
| --- | --- |
| `BRIEFING_ENABLED` | `false` by default. Set `true` for scheduled posts. The owner can run `!briefing` with scheduling disabled. |
| `BRIEFING_CHANNEL_ID` | Required #briefing command channel and scheduled edition destination. A shared text channel receives the shared edition. |
| `ALERT_CHANNEL_ID` | Optional separate destination for incident and recovery messages. Use an owner DM or a verified owner-only text channel. Leave blank to use the briefing destination for alerts when it qualifies as owner-only. |
| `BRIEFING_TIMEZONE` | IANA timezone used for scheduled briefings, quiet hours and overnight monitoring checkpoints. Defaults to `Europe/Rome` in code (`UTC` in `.env.example`) and follows daylight saving time. |
| `BRIEFING_TIME` | Monday through Saturday at `07:00` by default. Use 24-hour `HH:MM`. |
| `BRIEFING_SUNDAY_TIME` | Sunday at `09:00` by default. Use 24-hour `HH:MM`. |
| `WEATHER_CITY` | Private city name for Open-Meteo geocoding. Leave blank only when setting paired `WEATHER_LATITUDE` and `WEATHER_LONGITUDE`, or to omit the forecast. |
| `WEATHER_COUNTRY` | Optional two-letter ISO country code for disambiguation, such as `IT`. |

For a shared #briefing, use its ID as `BRIEFING_CHANNEL_ID` and preserve the verified private `ALERT_CHANNEL_ID`. When both are set they must be different. The shared edition includes local forecast values, clothing recommendations, technology news, and one Splatcloud availability indicator. Weather displays omit location names, coordinates, and time-zone labels. The owner’s edition retains the detailed infrastructure report. Incident mentions and delivery status stay private. If `ALERT_CHANNEL_ID` points to a shared or unavailable destination, the bot keeps incident records locally and sends no alerts to the briefing channel.

An owner-only text channel must belong to a Discord server owned by `OWNER_ID`, explicitly deny `View Channel` to `@everyone`, and limit visibility grants to the owner and the bot. Guild Administrator roles other than the bot’s own managed role prevent owner-only classification because they bypass channel denies. Before sending, the bot refreshes channel overwrites and checks the current guild owner and roles via Discord REST. An owner DM avoids exposure from later channel ACL changes.

The scheduler catches up for one hour after the configured time, within the notification window. It saves the owner and shared editions together in SQLite before claiming delivery or sending to Discord. If the configured channel is unavailable, the edition stays pending and the scheduler can reuse the saved embed within the catch-up window. Discord acknowledgment marks delivery confirmed. An interrupted or unacknowledged send stays uncertain, and its persisted claim prevents an automatic duplicate.

The archive keeps 30 days of scheduled editions, including those whose delivery could not be confirmed. The two lookup commands use SQLite alone and deliver only to DMs with mentions disabled. The owner receives the full archived edition and its delivery status. Regular users receive the same shared edition used for publication. Older archives without a stored shared edition remain owner-only. Regular-user manual previews use the shared information boundary as well. Retrieval leaves delivery and incident records unchanged. Editions sent before archiving was introduced are unavailable. `!briefing` still builds a fresh preview without saving it or claiming delivery. `!reset` clears conversation memory and preserves the archive, delivery claims and health history. Archival uses the existing SQLite database and requires no new configuration.

Technology news uses one continuous section with a blank line between articles. If long links use most of the available description, weather appears in its own field and headlines or summaries may show an ellipsis. Every article retains its link, category, reporting classification and publisher. Stored editions retain their original formatting. [Discord embed limits](https://docs.discord.com/developers/resources/message#embed-object-embed-limits)

Weather uses Open-Meteo geocoding and forecasts, with MET Norway and WeatherAPI fallbacks when configured. Partial forecasts label the source and age of cached data. The briefing keeps the city and coordinates out of Discord, logs, and Gemini requests. Clothing and umbrella guidance uses the forecast readings and rules in Python. Check the applicable terms and quotas for the hosted weather APIs before enabling them. [Open-Meteo weather API](https://open-meteo.com/en/docs) · [Open-Meteo pricing](https://open-meteo.com/en/pricing)

Technology news prioritizes publication dates in the past 24 hours from Apple Newsroom, MacRumors, OpenAI, NVIDIA, the Windows Blog, Windows Central, and Ars Technica. Some feeds provide only an update date, which the embed labels. Older items are labelled and limited to three days. Links come from the publisher feeds and are checked against their expected domains. Official announcements, independent reporting, and rumours have distinct labels. Gemini receives only the selected headlines and excerpts, with at most one request per edition and a short cache for repeat previews. The bot verifies summaries against the source text and falls back to the feed excerpts if Gemini is unavailable.

### Health monitoring and incident reports

- With `NEXTCLOUD_URL` configured, the bot checks `status.php` once per five-minute slot. SQLite records UTC timestamps, check results and observed latency. Two failed checks in adjacent slots confirm an outage. The first verified success closes it. Missing slots and unverified replies, such as an access-denied page or an invalid status response, break the confirmation streak. Recorded downtime is an estimate from the bot's viewpoint. [Nextcloud status endpoint](https://github.com/nextcloud/server/blob/master/status.php)
- Automatic alerts run in `BRIEFING_TIMEZONE` from 07:00 Monday–Saturday and 09:00 Sunday until 22:00, with daylight saving time applied. A later configured morning briefing on the same local date delays the opening. Quiet-hour incidents are recorded silently. With a separate alert destination, an unnotified outage that persists into daytime can trigger one owner mention on the next confirmed failed check. With the private legacy fallback, the morning briefing can carry that mention. Daytime recovery messages carry no mention.
- The compact briefing shows observations nearest 22:00, 03:00, 05:00 and the morning cutoff, within four minutes of each checkpoint. The overnight window starts at 22:00 on the preceding evening and ends when the morning report is built, including catch-up briefings. Coverage is the share of expected slots with a verified success or failure. Estimates count only time between adjacent failed checks within the reporting window. Missing coverage and stale current readings appear as unknown.
- Monitoring measurements and completed incidents expire after 30 days. An open incident retains its state until recovery. A notification claimed before an interrupted or uncertain Discord send may be skipped to avoid a repeat mention.

The briefing includes Jellyfin status when monitoring is enabled. Shared editions include availability and a coarse outage or recovery summary. The owner edition can include incident times.
