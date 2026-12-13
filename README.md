# Splatcloud Agent

![Release](https://img.shields.io/github/v/release/wesplat2/splatcloud-agent-oss)
![License](https://img.shields.io/badge/license-Apache%202.0-blue)
![Python](https://img.shields.io/badge/Python-3.12-blue)
![Tests](https://img.shields.io/badge/v3.2.3%20tests-314%20passed-brightgreen)

An open-source, self-hosted Discord automation and infrastructure management platform developed by **Splat Enterprises**.

Splatcloud Agent brings private cloud storage, AI assistance, service monitoring and administrative workflows into a single Discord interface. It is designed for individuals, small teams and self-hosting enthusiasts who want practical automation without unnecessary infrastructure complexity.

Originally developed for private production use, Splatcloud Agent is now available under the Apache 2.0 license.

## Features

| Integration | Capabilities |
|---|---|
| Discord | Department-based commands, member permissions, suggestions and maintenance notices |
| Gemini | Rate-limited AI conversations and isolated per-user file workspaces |
| Nextcloud | Authorized file browsing, downloads, verified uploads and owner-approved public sharing |
| Briefings | Scheduled weather and technology briefings with archived editions |
| Monitoring | Private outage alerts and recovery notifications |
| Jellyfin | Service monitoring through a private health relay |
| Restic | Monitoring of host-managed backup timestamps |
| SQLite | Persistent application state |

## Quick start

### Requirements

- Python 3.12 on Linux or Docker Compose
- A Discord bot with Message Content Intent enabled
- A Discord server you administer
- A Gemini API key and tool-capable model

Nextcloud, weather, scheduling, the owner catalogue and Jellyfin integrations are optional.

### Installation

Clone the repository:

~~~bash
git clone https://github.com/wesplat2/splatcloud-agent-oss.git
cd splatcloud-agent-oss
~~~

Create your private environment configuration:

~~~bash
cp .env.example .env
~~~

Configure your Discord token, owner user ID, six distinct channel IDs and Gemini credentials.

Install dependencies and start the agent:

~~~bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py
~~~

Try `!whoami` and `!help` in the headquarters channel. These commands deliver their replies by DM. Use `!status` in the administration channel to inspect service status.

For Docker deployment, consult the installation documentation.

## Documentation

- [Installation and configuration](docs/installation.md)
- [Commands and permissions](docs/commands.md)
- [Nextcloud owner catalogue](docs/owner-catalogue.md)
- [Operations, backups and recovery](docs/operations.md)
- [Offline catalogue matcher](docs/catalogue-matcher.md)

## Testing

Run the offline regression suite from the repository root:

~~~bash
.venv/bin/python -s -B ops/offline_tests.py
.venv/bin/python -s -B -m ops.offline_tests
~~~

The suite uses synthetic data, temporary SQLite state and mocked providers. Numeric loopback and private test sockets are permitted for relay and reader fixtures.

The initial open-source release, v3.2.2, passed all 301 regression tests in two isolated testing environments.

## Security and privacy

- Keep environment files, credentials, application state and backups private.
- Discord members with channel access can see AI conversations and attachment messages posted there.
- Gemini receives relevant conversation text and selected tool results.
- Approved public Nextcloud links can be accessed and forwarded until they expire or are revoked.

Production credentials, private infrastructure identifiers and historical production data are not included in the public distribution.

## Releases

[v3.2.3 candidate notes](RELEASE_V3_2_3.md)

**Previous release** [v3.2.2](https://github.com/wesplat2/splatcloud-agent-oss/releases/tag/v3.2.2)

The public distribution is maintained separately from the original private production repository.

## Contributing

Contributions, bug reports and feature suggestions are welcome.

When reporting an issue, please include the affected version, reproduction steps and relevant sanitized logs.

For pull requests:

- Keep changes focused and documented.
- Include regression tests where appropriate.
- Run the offline test suite before submitting.
- Never include credentials or private infrastructure information.

## License

Splatcloud Agent is licensed under the [Apache License 2.0](LICENSE).

See [Third-party notices](THIRD_PARTY_NOTICES.md) for dependency licenses and provider attribution.

---

Developed and maintained by **Splat Enterprises**.
