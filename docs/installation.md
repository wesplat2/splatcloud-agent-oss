# Installation

Use Linux with Python 3.12 and pip, or Docker Engine with Docker Compose. The lockfile uses exact pins and the container runs as UID/GID `10001:10001`. Use one agent process per data directory.

## Discord and Gemini

1. Create a Discord application and its bot. Enable **Message Content Intent**. Invite the bot with the `bot` scope. Enable Developer Mode in Discord to copy user and channel IDs.
2. Create six distinct ordinary text channels in the guild owned by the account in `OWNER_ID`. Channel names are examples. Configure channel overrides for the bot using the table below.
3. Allow DMs from the server so the bot can deliver private replies. Give the bot access to the optional idea review channel only if you configure it. Keep administration, private alerts and idea review channels owner-only.
4. Set `GEMINI_API_KEY` and `GEMINI_MODEL` to a key and a model that supports function calling on your Gemini Developer API account. The bot uses the `v1beta` endpoint. Check account quotas and billing before making live AI requests.

| Setting | Typical channel | Bot permissions |
| --- | --- | --- |
| `HEADQUARTERS_CHANNEL_ID` | #headquarters | View Channel, Send Messages, Read Message History, Manage Messages |
| `ADMINISTRATION_CHANNEL_ID` | #administration | View Channel, Manage Messages |
| `UPLOAD_CHANNEL_ID` | #uploads | View Channel, Send Messages, Read Message History, Embed Links, Manage Messages |
| `IDEAS_CHANNEL_ID` | #ideas | View Channel, Manage Messages |
| `BRIEFING_CHANNEL_ID` | #briefing | View Channel, Send Messages, Read Message History, Embed Links, Manage Messages |
| `ANNOUNCEMENTS_CHANNEL_ID` | #announcements | View Channel, Send Messages, Embed Links |
| `IDEA_REVIEW_CHANNEL_ID` | #idea-review | View Channel, Send Messages, Read Message History, Embed Links |

The six department channels are validated at startup. See [Discord gateway intents](https://docs.discord.com/developers/events/gateway#gateway-intents) and [Gemini models](https://ai.google.dev/gemini-api/docs/models).

## Configure the checkout

~~~bash
install -m 0600 .env.example .env
~~~

Edit `.env` and fill in the required credentials, model and channel IDs. Keep this file local. With a native Python launch, `app.py` loads it from the current directory and existing process environment variables take precedence.

| Integration | Configuration |
| --- | --- |
| Nextcloud availability | Set `NEXTCLOUD_URL`, including the installation subpath if applicable. |
| Authenticated WebDAV and public shares | Use an HTTPS base URL without credentials, query or fragment and provide `NEXTCLOUD_USERNAME` and `NEXTCLOUD_APP_PASSWORD`. Use an application account with access limited to the intended files. For upload verification and share handling, see [Commands and permissions](commands.md). |
| Weather and news | Enable scheduled posts with `BRIEFING_ENABLED=true`. Configure the timezone and times. Set `WEATHER_CITY` and optionally a country code for geocoding. Set both coordinates to bypass geocoding. MET Norway needs coordinates and a public contact. A WeatherAPI key enables its fallback. |
| Private alerts | Set `ALERT_CHANNEL_ID` to an owner DM or a qualifying owner-only server channel. The briefing channel is the fallback only when it qualifies as owner-only. |
| Jellyfin | Set `JELLYFIN_HEALTH_URL` to the fixed, private health endpoint. See [Jellyfin monitoring](operations.md#jellyfin-monitoring). |
| Nextcloud owner catalogue | Leave disabled for a standard installation. See [Nextcloud owner catalogue](owner-catalogue.md) to enable either synthetic mode or the isolated metadata service. |
| Persistence | The example uses `./data` for Python. Compose uses a named volume at `/data`. SQLite databases and user workspaces require private persistent storage. |

Check [Gemini API terms](https://ai.google.dev/gemini-api/terms), [Open-Meteo API terms](https://open-meteo.com/en/terms) and [MET Norway API terms](https://api.met.no/doc/TermsOfService) before enabling those services.

## Run with Python

~~~bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python app.py
~~~

For the upload route verifier on a native install, export the three Nextcloud environment variables into the verifier's process. The verifier takes them from its environment. With Docker Compose, the service passes them from `.env`.

## Run with Docker Compose

~~~bash
docker compose build
docker compose up -d
docker compose logs -f agent
~~~

The service has a read-only root filesystem, a writable state volume and temporary scratch space. It publishes no host ports. Retain the named state volume across updates and avoid `down -v` when you want to keep it. Use [Operations](operations.md) to stage a backup or restore. If your network or storage requires a custom bind mount for `/data`, make it writable by UID/GID `10001:10001`.

## Verify the installation

In #headquarters, run `!whoami` and check the owner response in DM. In #administration, run `!status`. With Nextcloud configured, `!health` checks its status endpoint, while `!nc ls` in #headquarters checks authenticated WebDAV.

To check code without credentials, run `.venv/bin/python -B -m ops.offline_tests` in a network-isolated environment. Loopback and private Unix sockets within that environment are used by integration fixtures.
