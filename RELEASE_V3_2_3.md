# Splatcloud Agent v3.2.3

Local release candidate for review. The previous published release is v3.2.2.

- Keep fresh precipitation amounts visible when the primary forecast fails
  and a cached snapshot supplies older probabilities. A recovered primary
  takes precedence on the next request.
- Handle coordinate-only forecasts, daylight saving transitions and briefing
  schedules in the configured time zone. Bound weather and AI cooldowns.
- Harden workspace isolation and upload verification. Verify Unix socket
  peer identity on macOS and Linux. Optional catalogue features stay disabled.
- Run the guarded test suite either directly or as a Python module.

The existing dependency lock and database schema are unchanged. Back up
persistent state before upgrading and keep the previous image. Review the
[installation guide](README.md) and [dependency notices](THIRD_PARTY_NOTICES.md).

## Image dependencies

A separate scan of the first amd64 build identified 57 Debian package
findings with fixes available and six findings in the base installer.
The Dockerfile applies available stable updates and pins pip to 26.3.1
before installing the unchanged application lock. The installer inventory
referenced an older vendored setuptools. After pip check the image removes
pip and ensurepip from the runtime filesystem. Use a separate Python 3.12
environment for development and release checks. Review remaining Debian
findings before approving distribution.
