# Third-party notices

The [Apache License 2.0](LICENSE) applies to Splatcloud Agent source. The Python packages below are installed separately. Source releases contain the dependency pins and leave package code, binaries and wheels to their upstream distributions.

Each installed package retains its own terms. In particular, Certifi's CA bundle stays under the Mozilla Public License 2.0. aiohttp includes MIT-licensed llhttp. Requests, propcache and yarl include NOTICE files. Retain the package LICENSE and NOTICE files when redistributing their contents. Review package, platform and system obligations separately if distributing built images or binaries.

The container build uses [pip 26.3.1](https://pypi.org/project/pip/26.3.1/) (MIT) and removes the installer after checking dependencies. Retain its license and the notices for its vendored components when redistributing images.

## Pinned Python dependencies

The full set is listed in [requirements.txt](requirements.txt). Environment markers select the dependencies needed by the running Python and platform.

| Package | Version | Upstream license |
| --- | --- | --- |
| [aiohappyeyeballs](https://pypi.org/project/aiohappyeyeballs/2.7.1/) | 2.7.1 | PSF-2.0 |
| [aiohttp](https://pypi.org/project/aiohttp/3.14.5/) | 3.14.5 | Apache-2.0 AND MIT |
| [aiosignal](https://pypi.org/project/aiosignal/1.4.0/) | 1.4.0 | Apache-2.0 |
| [annotated-types](https://pypi.org/project/annotated-types/0.8.0/) | 0.8.0 | MIT |
| [anyio](https://pypi.org/project/anyio/4.16.0/) | 4.16.0 | MIT |
| [attrs](https://pypi.org/project/attrs/26.1.0/) | 26.1.0 | MIT |
| [audioop-lts](https://pypi.org/project/audioop-lts/0.2.2/) (conditional) | 0.2.2 | PSF-2.0 |
| [certifi](https://pypi.org/project/certifi/2026.11.20/) | 2026.11.20 | MPL-2.0 |
| [cffi](https://pypi.org/project/cffi/2.1.1/) (conditional) | 2.1.1 | MIT-0 |
| [charset-normalizer](https://pypi.org/project/charset-normalizer/3.5.3/) | 3.5.3 | MIT |
| [cryptography](https://pypi.org/project/cryptography/50.0.2/) | 50.0.2 | Apache-2.0 OR BSD-3-Clause |
| [discord-py](https://pypi.org/project/discord-py/2.7.1/) | 2.7.1 | MIT |
| [distro](https://pypi.org/project/distro/1.9.0/) | 1.9.0 | Apache-2.0 |
| [frozenlist](https://pypi.org/project/frozenlist/1.8.0/) | 1.8.0 | Apache-2.0 |
| [google-auth](https://pypi.org/project/google-auth/2.63.1/) | 2.63.1 | Apache-2.0 |
| [google-genai](https://pypi.org/project/google-genai/3.6.1/) | 3.6.1 | Apache-2.0 |
| [h11](https://pypi.org/project/h11/0.16.0/) | 0.16.0 | MIT |
| [httpcore](https://pypi.org/project/httpcore/1.0.9/) | 1.0.9 | BSD-3-Clause |
| [httpcore2](https://pypi.org/project/httpcore2/2.16.2/) (conditional) | 2.16.2 | BSD-3-Clause |
| [httpx](https://pypi.org/project/httpx/0.28.1/) | 0.28.1 | BSD-3-Clause |
| [httpx2](https://pypi.org/project/httpx2/2.16.2/) | 2.16.2 | BSD-3-Clause |
| [httpx2-jsfetch](https://pypi.org/project/httpx2-jsfetch/1.0/) (conditional) | 1.0 | BSD-3-Clause |
| [idna](https://pypi.org/project/idna/3.20/) | 3.20 | BSD-3-Clause |
| [multidict](https://pypi.org/project/multidict/7.2.1/) | 7.2.1 | Apache-2.0 |
| [propcache](https://pypi.org/project/propcache/0.5.4/) | 0.5.4 | Apache-2.0 |
| [psutil](https://pypi.org/project/psutil/7.2.2/) | 7.2.2 | BSD-3-Clause |
| [pyasn1](https://pypi.org/project/pyasn1/0.6.5/) | 0.6.5 | BSD-2-Clause |
| [pyasn1-modules](https://pypi.org/project/pyasn1-modules/0.4.2/) | 0.4.2 | BSD-2-Clause |
| [pycparser](https://pypi.org/project/pycparser/3.12/) (conditional) | 3.12 | BSD-3-Clause |
| [pydantic](https://pypi.org/project/pydantic/2.14.4/) | 2.14.4 | MIT |
| [pydantic-core](https://pypi.org/project/pydantic-core/2.50.5/) | 2.50.5 | MIT |
| [python-dotenv](https://pypi.org/project/python-dotenv/1.2.4/) | 1.2.4 | BSD-3-Clause |
| [requests](https://pypi.org/project/requests/2.34.2/) | 2.34.2 | Apache-2.0 |
| [sniffio](https://pypi.org/project/sniffio/1.3.1/) | 1.3.1 | MIT OR Apache-2.0 |
| [tenacity](https://pypi.org/project/tenacity/9.1.4/) | 9.1.4 | Apache-2.0 |
| [truststore](https://pypi.org/project/truststore/0.10.5/) (conditional) | 0.10.5 | MIT |
| [typing-extensions](https://pypi.org/project/typing-extensions/4.16.0/) | 4.16.0 | PSF-2.0 |
| [typing-inspection](https://pypi.org/project/typing-inspection/0.4.5/) | 0.4.5 | MIT |
| [urllib3](https://pypi.org/project/urllib3/2.8.0/) | 2.8.0 | MIT |
| [websockets](https://pypi.org/project/websockets/17.4/) | 17.4 | BSD-3-Clause |
| [yarl](https://pypi.org/project/yarl/1.25.1/) | 1.25.1 | Apache-2.0 |

## External services and data

The briefing credits its weather providers. MET Norway weather information is attributed under CC BY 4.0 when used. Open-Meteo and WeatherAPI have their own hosted API terms. News links and any excerpts come from the original publishers. The repository bundles no provider data or media.

Discord, Gemini, Nextcloud, Jellyfin, Caddy and Restic have their own terms or licenses. Optional external services and host programs are configured separately by the operator.
