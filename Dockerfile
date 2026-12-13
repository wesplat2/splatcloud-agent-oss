FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SPLATCLOUD_DATA_DIR=/data

# Apply available stable updates before installing the application lock.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get -y --no-install-recommends upgrade \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 splatcloud \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /data splatcloud \
    && install -d -m 0700 -o 10001 -g 10001 /data

WORKDIR /app
COPY --chmod=0644 requirements.txt ./
# Keep the installer and its vendored build tools out of the running application.
RUN python -m pip install --no-cache-dir --only-binary=:all: --upgrade pip==26.3.1 \
    && python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && python -m pip check \
    && python -m pip uninstall -y pip \
    && rm -rf /usr/local/lib/python3.12/ensurepip
COPY --chmod=0644 LICENSE THIRD_PARTY_NOTICES.md ./
COPY --chmod=0644 access.py agent_commands.py app.py briefing.py briefing_sources.py catalogue_matcher.py gemini_limits.py \
     health.py idea_review.py ideas.py jellyfin_catalogue.py jellyfin_health_relay.py nextcloud.py nextcloud_beta.py nextcloud_beta_reader.py \
     nextcloud_discord.py nextcloud_owner_service.py nextcloud_phase2_discord.py nextcloud_phase2_index.py nextcloud_phase2_reader.py \
     services.py uploads.py v3_commands.py \
     v3_store.py verify_upload_route.py routing.py ./

ARG SPLATCLOUD_VERSION=3.2.3
ENV SPLATCLOUD_VERSION=${SPLATCLOUD_VERSION}

USER 10001:10001
CMD ["python", "app.py"]
