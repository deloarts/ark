# syntax=docker/dockerfile:1
# Ark's image. Targets:
#   runtime  the shipped image: Ark, the Postgres 18 client and server from the PGDG
#            repository (the server runs the throwaway cluster of the restore test),
#            age and rclone, running as UID 1000.
#   test     runtime plus the dev dependencies and the tests; runs the whole suite,
#            integration tests included, against the services named by ARK_TEST_*.
# Every stage builds natively on amd64 and arm64; nothing here needs emulation.

# Both base stages name the image literally, tag and multi-arch index digest, so a
# build is reproducible and Dependabot can bump the digest in a pull request.

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS system
# The PGDG signing key, checked against its published fingerprint before apt trusts it.
ARG PGDG_FINGERPRINT=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8
ENV DEBIAN_FRONTEND=noninteractive
# The upgrade brings Debian security fixes that the pinned base image does not carry yet.
# pip is removed because nothing at runtime installs packages, and its vendored copies
# of other packages would otherwise show up in vulnerability scans of the image.
RUN set -eux; \
    python -m pip uninstall -y pip; \
    apt-get update; \
    apt-get upgrade -y; \
    apt-get install -y --no-install-recommends ca-certificates curl gnupg age rclone; \
    install -d /usr/share/postgresql-common/pgdg; \
    curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc \
        -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc; \
    gpg --show-keys --with-colons /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
        | grep -q "^fpr:::::::::${PGDG_FINGERPRINT}:"; \
    . /etc/os-release; \
    echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list; \
    install -d /etc/postgresql-common; \
    echo "create_main_cluster = false" > /etc/postgresql-common/createcluster.conf; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-18 postgresql-client-18; \
    apt-get purge -y --auto-remove curl gnupg; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --gid 1000 ark; \
    useradd --uid 1000 --gid 1000 --no-create-home --home-dir /state --shell /usr/sbin/nologin ark; \
    install -d -o 1000 -g 1000 /backups /state /sources /restore

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    POETRY_NO_INTERACTION=1 POETRY_VIRTUALENVS_CREATE=false VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH
# Poetry and every package it needs are installed by hash, as CI does. The venv that the
# runtime receives has no pip: Poetry installs into it with its own installer.
COPY docker/poetry-requirements.txt /tmp/poetry-requirements.txt
RUN pip install --require-hashes --no-deps -r /tmp/poetry-requirements.txt && python -m venv --without-pip /opt/venv
WORKDIR /app
COPY pyproject.toml poetry.lock README.md LICENSE.md ./
RUN poetry install --only main --no-root
COPY src ./src
RUN poetry install --only main

FROM builder AS builder-dev
RUN poetry install --with dev

FROM system AS runtime
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    ARK_BACKUP_DIR=/backups ARK_STATE_DIR=/state ARK_SOURCES_ROOT=/sources \
    ARK_PG_BIN=/usr/lib/postgresql/18/bin
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /app /app
WORKDIR /app
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import os, sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:' + (os.environ.get('ARK_PORT') or '8080') + '/v1/health', timeout=8).status == 200 else 1)"]
ENTRYPOINT ["ark"]
CMD ["serve"]

FROM system AS test
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    ARK_PG_BIN=/usr/lib/postgresql/18/bin
COPY --from=builder-dev /opt/venv /opt/venv
COPY --from=builder-dev /app /app
COPY tests /app/tests
COPY openapi /app/openapi
COPY scripts/export_openapi.py /app/scripts/export_openapi.py
WORKDIR /app
USER 1000:1000
ENV HOME=/tmp
# pyproject deselects integration tests by default; this target runs every test.
ENTRYPOINT ["pytest", "-m", "integration or not integration", "-p", "no:cacheprovider"]
CMD ["-q"]
