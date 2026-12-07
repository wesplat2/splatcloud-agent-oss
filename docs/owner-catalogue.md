# Nextcloud owner catalogue

## Synthetic metadata demo

`SPLATCLOUD_NC_BETA_SYNTHETIC=true` enables a fixture-only demo for the configured `OWNER_ID` in a verified one-to-one DM. It defaults off. Use `!nc-beta` to see the commands.

| Command | Result |
| --- | --- |
| `!nc-beta ls` | List the fixture Files root, including an incoming share and a Team folder. |
| `!nc-beta ls "/Reports" 2` | Show the second page of the example folder. A page holds up to eight entries. |
| `!nc-beta find "Design"` | Match filenames throughout the fixture Files tree. Append a quoted directory to narrow scope. |
| `!nc-beta stat "/Team folder/Design notes.txt"` | Show the item type, size in bytes and last-modified day in UTC when available. |

Search shows up to eight inline entries and labels partial results. Use a narrower filename or folder to continue. Browse reports the next page when available. A response beyond the reader's byte or entry limit asks for a narrower request. Long display paths end in an ellipsis.

The demo uses synthetic WebDAV responses. It requires no Nextcloud credentials. Disable it by setting the flag to `false`.

## Synthetic index and attachments

`SPLATCLOUD_NC_PHASE2_SYNTHETIC=true` adds four commands to the owner-DM beta. Both modes default off. Phase 2 saves its synthetic scan checkpoint in `rd008-fixture-index.db` under the data directory and resumes after a restart with the same owner.

| Command | Result |
| --- | --- |
| `!nc-beta index refresh` | Scan up to two folders per call. Repeat to resume a partial scan. |
| `!nc-beta index` | Show whether the scan is complete, paused, stale, partial, or capped. |
| `!nc-beta lookup "Design" ["/Team folder"]` | Look up a filename fragment. Each page rechecks visibility and read access for up to five candidates. Visible, readable files with denied or unverified download access show “Attachment unavailable.” |
| `!nc-beta more <page ID>` | Advance through the ordered candidates from that lookup. |
| `!nc-beta attach <result ID>` | Select a file version. A successful upload gives Discord a separate copy. An oversized file gets a freshly verified same-origin account sign-in URL. |

The scan covers the fixture Files root and folders mounted beneath it. It processes up to two folder or cleanup work units per refresh and marks a scan stale ten minutes after the last complete pass. Cleanup advances at most 256 paths per unit. Lookups scan up to 256 ordered keys and recheck up to five matches per page. An incomplete folder response cannot establish that an omitted item disappeared. Confirmed removals and revocations are purged. Page and result IDs expire in two minutes, are bound to the DM, and can be used once.

The attachment flow issues a result ID only after verifying download access. It rechecks visibility, read and download access, file ID, strong ETag, and exact size before issuing a conditional DAV download or offering the oversized file's account sign-in URL. It checks the policy, file version and Discord destination again before sending a copy. Copying uses one private temporary file, an 8 MiB cap, a 25-second deadline, and a neutral spoiler filename. If Discord delivery is ambiguous, check the DM before requesting a new result.

The synthetic startup flag wires the fixture reader and index. Tests use a mocked Discord attachment transport.

Disable phase 2 by removing its flag or setting it to `false`. Set `SPLATCLOUD_NC_BETA_SYNTHETIC=true` to retain the original metadata demo. The phase 2 checkpoint is a separate fixture database.

## Isolated owner catalogue

This mode is off by default. It uses the designated account's authenticated Files DAV root. `!nc-beta ls` and `stat` read metadata, and `lookup` or `find` search the SQLite catalogue. The owner and a verified one-to-one DM are required. Stock DAV listing and file properties establish which metadata the account can see. Effective download permission for incoming shares and Team folders requires a separate authorization check. The socket serves metadata only. Live commands withhold attachment IDs and links. The HTTPS conditional GET and authenticated one-attempt Discord POST are exercised offline. [Nextcloud DAV operations](https://docs.nextcloud.com/server/stable/developer_manual/client_apis/WebDAV/basic.html)

The main SQLite file defaults to 32 MiB, configurable from 4 to 512 MiB with `SPLATCLOUD_NC_CATALOGUE_MIB`. The rollback journal can require another main-file budget plus journal overhead. Allow at least twice the configured budget plus 2 MiB for the database and journal and 8 MiB for the single anonymous attachment staging file if testing attachments. SQLite pauses on a full database and retains its checkpoint. The settings apply to the catalogue, independent of the application's main database.

Each DAV folder request has a 4 MiB response budget and a 4,096-row parsing budget. An oversized response is explicitly incomplete. The reader does not infer an offset or completeness for a server whose DAV folder listing exceeds those budgets. A fresh lookup rechecks the permission and identity of every shown file. Optional automatic refresh starts after Discord readiness, advances the same checkpoint, and backs off on outages or budget exhaustion. It checks an idle, fresh catalogue once a minute without calling DAV.

Use separate Linux service users for the reader and bot. The bot needs membership in the shared socket group, and the reader needs a reader-owned `0600` credential file provisioned outside the checkout and bot environment. The example uses reader account `nc-reader`, bot account `splatcloud` and shared group `splatcloud-ipc`. Substitute your own server, Nextcloud account and installation paths.

```sh
cd /path/to/splatcloud-agent-oss
sudo install -d -m 2750 -o nc-reader -g splatcloud-ipc /run/splatcloud-catalogue
BINDING=$(python -m nextcloud_owner_service --base-url https://nextcloud.example --account OWNER_ACCOUNT --print-binding)
sudo -u nc-reader -- /path/to/venv/bin/python -m nextcloud_owner_service \
  --base-url https://nextcloud.example --account OWNER_ACCOUNT \
  --secret-file /run/credentials/nc-reader/owner-dav-password \
  --socket /run/splatcloud-catalogue/reader.sock --bot-uid "$(id -u splatcloud)"
```

Run the reader command from the checkout as its own supervised Linux process. Configure the bot with the numeric UID reported by `id -u nc-reader`, the printed binding and the shared socket path. For containers, expose the socket directory with the required access and verify both peer UIDs as seen by their respective processes.

```sh
export SPLATCLOUD_NC_OWNER_CATALOGUE=true
export SPLATCLOUD_NC_READER_SOCKET=/run/splatcloud-catalogue/reader.sock
export SPLATCLOUD_NC_READER_UID="$(id -u nc-reader)"
export SPLATCLOUD_NC_READER_BINDING="$BINDING"
export SPLATCLOUD_NC_AUTO_REFRESH=true
```

Leave `SPLATCLOUD_NC_AUTO_REFRESH=false` for manual `!nc-beta index refresh` only. Select either the isolated owner catalogue or the synthetic flags for a bot process. Roll back by unsetting the integration and auto-refresh flags and stopping the reader. A separately named `rd008-owner-index.db` holds the checkpoint. Preserve it if the same account will resume. Verify metadata visibility with your own mounted shares before using this mode. Enabling live attachments would additionally require a verified, documented source of effective download authorization and a separately reviewed bounded content channel from the reader.

If you configure `NEXTCLOUD_BACKUP_DIR_NAME`, supply the same basename to the reader process. Keep backup data outside the DAV account’s accessible tree.
