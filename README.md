# Splatcloud Agent

Splatcloud Agent is a self-hosted Discord bot for small teams and personal infrastructure. It organizes commands into Discord channels, uses SQLite for durable state, and integrates with Gemini, Nextcloud and Jellyfin.

- **Discord** — Route commands by department, manage member permissions, review ideas and publish maintenance notices.
- **Gemini** — Run rate-limited AI conversations and create files in per-user workspaces.
- **Nextcloud** — Browse and download authorized files, verify Discord attachment uploads byte for byte, and approve public read-only links from the owner's DM.
- **Briefings and monitoring** — Schedule weather and technology briefings, archive editions, and receive private outage and recovery alerts.
- **Jellyfin and Restic** — Monitor Jellyfin through a private health relay and display timestamps from host-managed backups.

## Quick start

Create a Discord bot with Message Content Intent and add it to a server you own. Copy [.env.example](.env.example) to a private `.env` and set the Discord token, your user ID, six distinct channel IDs, and a Gemini API key and tool-capable model. Nextcloud, scheduling, weather, the owner catalogue, and Jellyfin are optional.

With Python 3.12 on Linux, run these commands from the checkout after setting up the environment file.

~~~bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py
~~~

In the headquarters channel, try `!whoami` and `!help`. The bot delivers those replies by DM. Try `!status` in administration.

- [Installation and configuration](docs/installation.md) covers Discord permissions, native Python and Docker Compose.
- [Commands and permissions](docs/commands.md) covers Discord workflows and access boundaries.
- [Nextcloud owner catalogue](docs/owner-catalogue.md) covers the optional metadata reader and synthetic demos.
- [Operations](docs/operations.md) covers Jellyfin, Restic, backup markers and recovery.
- [Offline catalogue matcher](docs/catalogue-matcher.md) covers the standalone synthetic track lookup tool.

## Tests

With dependencies installed, run the full suite from the checkout root.

~~~bash
.venv/bin/python -B -m ops.offline_tests
~~~

The suite uses synthetic data, temporary SQLite state, and mocked providers. The runner permits numeric loopback and private test sockets for the relay and reader fixtures.

## Data handling

Keep environment files, state and backups private. Discord members with channel access can see AI conversations and attachment messages when posted. Gemini receives relevant conversation text and selected tool results. Anyone holding an approved public Nextcloud link can access and forward it until Nextcloud expires or revokes the link.

## License

Splatcloud Agent is licensed under the [Apache License 2.0](LICENSE). See [Third-party notices](THIRD_PARTY_NOTICES.md) for dependency licenses and provider attribution.
