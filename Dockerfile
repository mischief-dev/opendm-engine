# Local stdio MCP server for the OpenDM Rules Engine (Glama sandbox & container runs).
# Transport is stdio only (no network listener, no EXPOSE).
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN addgroup --system --gid 10001 opendm \
    && adduser --system --uid 10001 --ingroup opendm --home /app --no-create-home opendm

WORKDIR /app

# Explicit copy allowlist: never ship bin/srd-with-gemini-key, tests, or git metadata.
COPY --chown=opendm:opendm LICENSE NOTICE pyproject.toml /app/
COPY --chown=opendm:opendm src/ /app/src/
COPY --chown=opendm:opendm bin/srd-engine-mcp bin/srd-mcp bin/srd /app/bin/
COPY --chown=opendm:opendm dist/srd2024.sqlite dist/rules.json dist/manifest.json /app/dist/

USER opendm

ENTRYPOINT ["./bin/srd-engine-mcp"]
