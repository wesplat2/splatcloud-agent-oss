# Operations

## State and recovery

Keep the SQLite databases and user workspace directory in private persistent storage. The main database is `memory.db`. If you enable the owner catalogue, its separate index database and rollback journal also need space. Stop the agent before taking a matched copy of databases and workspaces, or use SQLite's online backup API for each active database and account for workspace consistency. Copy SQLite through that API while the process is active.

Back up the matching configuration and runtime secret references using an encrypted repository accessible to a separate backup identity. Verify restores to a fresh directory, including SQLite integrity and representative workspace files. Before reconnecting a restored agent, reconcile any Discord access or path revocations, Nextcloud shares, and scheduled message claims made after the snapshot. Start one agent for the restored state.

## Backup status

The agent reads two optional timestamp files from `/run/splatcloud`. Use a dedicated host directory owned by root, with the bot's reader group and mode `2750`. The publisher creates or replaces the marker atomically with mode `0640`. The bot checks root ownership, safe permissions, a single hard link and a valid UTC-offset timestamp.

Run the publisher after your agent state backup succeeds. Replace the path with your dedicated status directory.

~~~bash
python3 ops/publish_backup_status.py /path/to/backup-status
~~~

For Compose, set `SPLATCLOUD_BACKUP_STATUS_DIR` to the directory's absolute path and add [the status overlay](../examples/compose.agent-backup-status.yaml). Keep the directory mount read-only. Keep the backup repository, credentials and Docker socket outside the agent.

~~~bash
docker compose -f compose.yaml -f examples/compose.agent-backup-status.yaml up -d
~~~

### Optional Jellyfin backups

Use [the Jellyfin backup helper](../ops/backup_jellyfin.py) with a configured Restic repository. Run it as a host-side job with private staging and repository access. Use an explicit allowlist of settings, library definitions and playlists. Keep media, caches, logs, TLS private keys and the live SQLite database and its sidecars out of the allowlist. Add narrowly scoped optional paths with `--include-if-present`.

~~~bash
python3 ops/backup_jellyfin.py \
  --state-dir /path/to/private-staging \
  --database /path/to/jellyfin/data/jellyfin.db \
  --include /path/to/jellyfin/config \
  --include /path/to/jellyfin/data/playlists \
  --status-dir /path/to/backup-status
~~~

The helper takes a locked, integrity-checked online SQLite copy and archives it with the requested paths under the `splatcloud-jellyfin` tag. It removes the staged database after the attempt. With `--status-dir`, a successful Restic snapshot attempts to publish its own Jellyfin marker. An unsuccessful marker write leaves the successful snapshot intact. `--restic` can select an executable or wrapper. Configure the repository and password through the Restic process environment or wrapper.

## Jellyfin monitoring

If you already operate Jellyfin, the app can poll a fixed `/health` endpoint on a private network. The optional [relay](../jellyfin_health_relay.py) passes only one bounded anonymous health observation. No Jellyfin user token is required. `!services` and briefings report cached observations. An outage requires two adjacent failures.

To use the Compose examples, build the local agent image first. Set `JELLYFIN_HEALTH_NETWORK` to a new dedicated bridge name and `SPLATCLOUD_HEALTH_RELAY_IMAGE` to the built image tag. Create that Docker network as internal. Merge [the Jellyfin overlay](../examples/compose.jellyfin-health.yaml) into your Jellyfin project, whose Jellyfin service must be named `jellyfin`. Merge both [the agent network overlay](../examples/compose.agent-jellyfin.yaml) and [the endpoint overlay](../examples/compose.agent-jellyfin-endpoint.yaml) into the agent project. Set these variables in the Compose shell or configuration, and include the overlays on subsequent Compose invocations. These examples use the Compose `gw_priority` setting.

~~~bash
export JELLYFIN_HEALTH_NETWORK=agent-jellyfin-health
export SPLATCLOUD_HEALTH_RELAY_IMAGE=splatcloud-agent:local
docker network create --internal "$JELLYFIN_HEALTH_NETWORK"
docker compose -f /path/to/jellyfin-compose.yaml -f "$PWD/examples/compose.jellyfin-health.yaml" up -d
docker compose -f compose.yaml \
  -f examples/compose.agent-jellyfin.yaml \
  -f examples/compose.agent-jellyfin-endpoint.yaml up -d
~~~

For a public Jellyfin web endpoint, [the Caddy template](../examples/Caddyfile.jellyfin) accepts a site value from `JELLYFIN_PUBLIC_SITE`, proxies to local Jellyfin on port 8096, checks sessions on protected routes, and returns 404 for public health requests. Adapt the upstream for your installation before using it. Validate the final configuration with Caddy and check sign-in and playback from your intended clients. The optional [stylesheet](../ops/jellyfin-branding.css) can be installed from Jellyfin's Branding settings.

The optional [Jellyfin catalogue module](../jellyfin_catalogue.py) provides bounded metadata lookups for callers that supply a fixed HTTPS origin and a matching regular user's session. It is a standalone Python library. Discord playback is outside its interface.
