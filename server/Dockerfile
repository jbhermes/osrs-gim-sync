FROM python:3.12-alpine

# Patch the base packages at build time. `python:3.12-alpine` ships a pinned Alpine snapshot
# whose krb5-libs / openssl / libffi carry published HIGH CVEs (18 at the time of writing),
# and `docker build --pull` does NOT clear them: the tag's digest is unchanged, so the same
# vulnerable layers come back. Only the apk repos have the patched builds, so upgrade here.
# Verified with Trivy against the built image (see tools/scan_image.sh).
RUN apk upgrade --no-cache && apk add --no-cache tzdata

WORKDIR /app
COPY app.py .
# The item id index is generated from RuneLite's ItemID class plus the wiki's live prices
# mapping (see build_item_ids.py). Without it every item added after the old osrsbox
# database was archived resolves to nothing, so the collection log renders blank slots.
COPY item_ids.json .
# This group's own settings (local_settings.json), if present. A glob rather than the
# file's name because the published tree has no such file, and COPY of a missing name
# fails; item_ids.json always matches, so the glob is never empty. Only whitelisted JSON
# gets this far: .dockerignore hides every other *.json from the build.
COPY *.json ./

ENV GIM_DATA_DIR=/data \
    GIM_PORT=8080 \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s \
    CMD wget -qO- "http://127.0.0.1:${GIM_PORT:-8080}/healthz" || exit 1

CMD ["python", "app.py"]
