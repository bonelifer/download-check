# Download check: beets' MusicBrainz matcher plus the check scripts.
#
# Only beets and python-mpd2 (hold mode asks MPD to rescan a folder) are
# needed, so this stays small and apart from the beets stack's image.

FROM python:3.12-slim-trixie

ARG BEETS_VERSION=2.14.1

ENV BEETSDIR=/config/check \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir "beets==${BEETS_VERSION}" python-mpd2 \
 && python -c "import mpd" \
 && beet version

USER 1000:1000
CMD ["/scripts/check-downloads.py", "watch"]
