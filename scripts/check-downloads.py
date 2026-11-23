#!/usr/bin/env python3
"""Check aurral/deemix downloads against MusicBrainz with beets' matcher.

Each album folder under the download root is scored the way `beet import`
scores a match (0.0 = perfect), but nothing is imported, tagged or moved:

* A folder that holds most of an album is matched as an album. When aurral
  recorded which MusicBrainz release it was after, the folder is compared
  with that exact release; otherwise beets searches by the files' tags.
* A folder with only a few tracks of an album (aurral's single-track
  downloads) is matched track by track, using the MusicBrainz recording ID
  deemix writes into each file.

Every result is pass, review or fail (thresholds below). Results go to a
JSON and a Markdown report; review and fail results can also go to Gotify.

In hold mode, anything that is not a pass is hidden from MPD by an
`.mpdignore` file in its folder (`*` for a whole album, file names for
single tracks), and MPD is told to rescan that folder. aurral's files and
database are never touched, so aurral keeps tracking them. `approve`
accepts a held folder for good; the hold is then removed.

Usage (inside the download-check container):
    check-downloads.py run              one pass
    check-downloads.py watch            a pass every CHECK_INTERVAL minutes,
                                        plus the review page (check_web.py)
    check-downloads.py status           print the last report
    check-downloads.py approve FOLDER   accept a held folder

Settings come from the environment (see docker-compose.yml):
    CHECK_MODE       report (default) or hold
    CHECK_INTERVAL   minutes between passes in watch mode (default 30)
    SETTLE_MINUTES   skip folders changed more recently (default 10)
    DOWNLOAD_ROOT    folder to check (default /home/william/Music/aurral)
    MPD_ROOT         MPD's music_directory (default /home/william/Music)
    MPD_HOST/PORT    MPD to rescan in hold mode (default 127.0.0.1:6600)
    AURRAL_DB        aurral.db to read release IDs from (optional)
    AURRAL_ROOT      the download root as aurral sees it
    GOTIFY_URL       e.g. http://127.0.0.1:8522 (optional)
    GOTIFY_TOKEN     Gotify application token (optional)
    CHECK_WEB_PORT   port for the review page in watch mode (0 = off)
    CHECK_WEB_LISTEN address for the review page (default 127.0.0.1)

Output (in BEETSDIR, the stack's data folder):
    state.json            what was checked, its result, and approvals
    reports/latest.json   every result of the last pass
    reports/latest.md     the same, for reading
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

AUDIO_SUFFIXES = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".aac", ".wav"}
IGNORE_FILE = ".mpdignore"
# First line of every .mpdignore this script writes; files without it
# belong to someone else and are left alone.
IGNORE_MARKER = "# held by beets check-downloads.py"

# Distance thresholds, on beets' 0.0 (perfect) to 1.0 scale. 0.15 is the
# limit cratedigger uses for an album to count as the right release.
PASS_MAX = 0.15
REVIEW_MAX = 0.30
# A folder with fewer than this share of its album's tracks is treated as
# single-track downloads rather than an incomplete album.
ALBUM_SHARE_MIN = 0.5

CONFIG_DIR = Path(os.environ.get("BEETSDIR", "/config/check"))
STATE_FILE = CONFIG_DIR / "state.json"
REPORT_DIR = CONFIG_DIR / "reports"

log = logging.getLogger("check-downloads")


@dataclass
class TrackResult:
    """Match result for one file in a single-track folder."""

    file: str
    status: str
    distance: float | None
    matched: str
    reason: str = ""


@dataclass
class FolderResult:
    """Match result for one download folder."""

    folder: str
    kind: str  # "album" or "tracks"
    status: str  # "pass", "review", "fail" or "approved"
    distance: float | None
    matched: str = ""
    matched_id: str = ""
    target_id: str = ""
    # "release" or "release-group": what kind of ID aurral stored.
    target_kind: str = ""
    reason: str = ""
    tracks: list[TrackResult] = field(default_factory=list)
    # Album matches: track titles on the release with no file, and files
    # that are not on the release.
    missing_tracks: list[str] = field(default_factory=list)
    extra_files: list[str] = field(default_factory=list)
    checked_at: str = ""


def env(name: str, default: str) -> str:
    """Return an environment setting, or its default when unset or empty."""
    return os.environ.get(name) or default


def now_iso() -> str:
    """Return the current time as an ISO 8601 UTC timestamp."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def human_time(iso: str) -> str:
    """Format an ISO UTC timestamp as MM/DD/YYYY h:mm AM/PM UTC."""
    stamp = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")
    return stamp.strftime("%m/%d/%Y %-I:%M %p UTC")


def status_for(distance: float | None) -> str:
    """Turn a match distance into pass, review or fail."""
    if distance is None:
        return "fail"
    if distance <= PASS_MAX:
        return "pass"
    if distance <= REVIEW_MAX:
        return "review"
    return "fail"


def write_atomic(path: Path, text: str) -> None:
    """Write a file through a temporary file so readers never see half."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def load_state() -> dict[str, Any]:
    """Load state.json, or start empty when it does not exist yet."""
    if not STATE_FILE.exists():
        return {"folders": {}, "approved": {}}
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    state.setdefault("folders", {})
    state.setdefault("approved", {})
    return state


def save_state(state: dict[str, Any]) -> None:
    """Save state.json atomically."""
    write_atomic(STATE_FILE, json.dumps(state, indent=2, sort_keys=True))


# --- Finding folders -------------------------------------------------------


def audio_files(folder: Path) -> list[Path]:
    """Return the audio files directly inside a folder, sorted."""
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES
    )


def album_folders(root: Path) -> list[Path]:
    """Return every folder under root that directly holds audio files."""
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        if any(Path(n).suffix.lower() in AUDIO_SUFFIXES for n in filenames):
            found.append(Path(dirpath))
    return sorted(found)


def signature(files: list[Path]) -> str:
    """Fingerprint a folder's audio files by name, size and mtime."""
    digest = hashlib.sha256()
    for path in files:
        info = path.stat()
        digest.update(f"{path.name}\0{info.st_size}\0{info.st_mtime_ns}\n"
                      .encode())
    return digest.hexdigest()


def settled(files: list[Path], minutes: float) -> bool:
    """True when no file in the folder changed in the last `minutes`."""
    newest = max(p.stat().st_mtime for p in files)
    return time.time() - newest >= minutes * 60


# --- aurral's intended releases --------------------------------------------


def aurral_release_ids(db_path: str, aurral_root: str,
                       host_root: Path) -> dict[str, set[str]]:
    """Map host folder paths to the release MBIDs aurral recorded for them.

    aurral's database is copied first (with its WAL file) and the copy is
    read, so aurral's live database is never opened or locked. Returns an
    empty map when the database is missing or unreadable.
    """
    source = Path(db_path)
    if not source.exists():
        return {}
    result: dict[str, set[str]] = {}
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "aurral.db"
        try:
            shutil.copy2(source, copy)
            wal = source.with_name(source.name + "-wal")
            if wal.exists():
                shutil.copy2(wal, copy.with_name(copy.name + "-wal"))
            conn = sqlite3.connect(copy)
            rows = conn.execute(
                "SELECT f.path, a.mbid FROM library_media_files f "
                "JOIN library_albums a ON a.id = f.album_id "
                "WHERE f.source = 'aurral' AND f.available = 1 "
                "AND a.mbid IS NOT NULL AND a.mbid <> ''"
            ).fetchall()
            conn.close()
        except (OSError, sqlite3.Error) as error:
            log.warning("could not read aurral's database: %s", error)
            return {}
    prefix = aurral_root.rstrip("/") + "/"
    for path, mbid in rows:
        if not path.startswith(prefix):
            continue
        host = host_root / path[len(prefix):]
        result.setdefault(str(host.parent), set()).add(mbid)
    return result


# --- Matching with beets ---------------------------------------------------


def setup_beets() -> None:
    """Read the check's own beets config and load its plugins."""
    from beets import config, plugins

    config.read()
    plugins.load_plugins()


def describe(info: Any) -> str:
    """Return 'Artist - Title' for a beets AlbumInfo or TrackInfo."""
    title = getattr(info, "album", None) or getattr(info, "title", "")
    return f"{info.artist} - {title}"


def album_track_total(items: list[Any]) -> int:
    """Best guess at the album's track count from the files' tags."""
    per_disc: dict[int, int] = {}
    for item in items:
        disc = item.disc or 1
        per_disc[disc] = max(per_disc.get(disc, 0), item.tracktotal or 0)
    disctotal = max((item.disctotal or 0) for item in items)
    total = sum(per_disc.values())
    if disctotal > len(per_disc) and per_disc:
        # Discs with no files here: assume they are the size of the others.
        total += (disctotal - len(per_disc)) * max(per_disc.values())
    return total


def check_album(folder: Path, items: list[Any],
                target_ids: set[str]) -> FolderResult:
    """Match a folder as one album, against aurral's release if known."""
    from beets.autotag import Source, tag_album

    source = Source.from_items(items)
    target = next(iter(target_ids)) if len(target_ids) == 1 else ""
    result = FolderResult(folder=str(folder), kind="album", status="fail",
                          distance=None, target_id=target)
    candidates = list(tag_album(source, search_ids=[target]).candidates
                      if target else [])
    if target and candidates:
        result.target_kind = "release"
    if target and not candidates:
        # aurral sometimes stores a release-group ID instead of a release
        # ID: search normally and keep only releases from that group.
        result.target_kind = "release-group"
        found = tag_album(source).candidates
        candidates = [c for c in found
                      if getattr(c.info, "releasegroup_id", None) == target]
        if found and not candidates:
            best = found[0]
            result.matched = describe(best.info)
            result.matched_id = best.info.album_id or ""
            result.reason = ("closest match is not the album aurral "
                             "wanted (release or release group)")
            return result
    elif not target:
        candidates = list(tag_album(source).candidates)
    if not candidates:
        result.reason = "no MusicBrainz match"
        return result
    best = candidates[0]
    result.distance = round(float(best.distance), 3)
    result.status = status_for(result.distance)
    result.matched = describe(best.info)
    result.matched_id = best.info.album_id or ""
    result.missing_tracks = [t.title or "" for t in best.extra_tracks]
    result.extra_files = [Path(os.fsdecode(i.path)).name
                          for i in best.extra_items]
    notes = []
    if best.extra_tracks:
        notes.append(f"{len(best.extra_tracks)} track(s) missing")
    if best.extra_items:
        notes.append(f"{len(best.extra_items)} file(s) not on the release")
    # beets barely penalizes missing tracks (5 of 14 gone still scored
    # 0.145), so an incomplete or padded album is never a plain pass.
    if result.status == "pass" and (best.extra_tracks or best.extra_items):
        result.status = "review"
    # Name the main reason, unless it is the missing or extra tracks
    # already counted above.
    top = best.distance.items()[0][0] if best.distance.items() else ""
    if result.status != "pass" and not (
            top in ("missing_tracks", "unmatched_tracks")
            and (best.extra_tracks or best.extra_items)):
        notes.append(f"mostly because {worst_penalty(best.distance)}")
    result.reason = "; ".join(notes)
    return result


# beets' names for the parts of a match score, in plain words.
PENALTY_TEXT = {
    "album": "the album title is different",
    "album_id": "the MusicBrainz release ID is different",
    "albumdisambig": "the edition note is different",
    "artist": "the artist name is different",
    "catalognum": "the catalog number is different",
    "country": "the release country is different",
    "data_source": "it matched from another data source",
    "label": "the record label is different",
    "media": "the format (CD, digital, vinyl) is different",
    "medium": "the disc numbers are different",
    "mediums": "the number of discs is different",
    "missing_tracks": "tracks are missing",
    "track_artist": "a track's artist is different",
    "track_id": "the MusicBrainz recording ID is different",
    "track_index": "track numbers are different",
    "track_length": "track lengths are different",
    "track_title": "track titles are different",
    "tracks": "track titles or lengths are different",
    "unmatched_tracks": "some files do not match any track",
    "year": "the year is different",
}


def worst_penalty(distance: Any) -> str:
    """Describe the largest part of a beets match score in plain words."""
    try:
        items = distance.items()
    except AttributeError:
        return "the reason is unknown"
    if not items:
        return "the reason is unknown"
    name = items[0][0]
    return PENALTY_TEXT.get(name, name.replace("_", " "))


def check_tracks(folder: Path, items: list[Any]) -> FolderResult:
    """Match each file in a single-track folder on its own."""
    from beets.autotag import Source, tag_item

    result = FolderResult(folder=str(folder), kind="tracks", status="pass",
                          distance=None)
    order = {"pass": 0, "review": 1, "fail": 2}
    worst = 0.0
    for item in items:
        name = Path(os.fsdecode(item.path)).name
        proposal = tag_item(Source.from_item(item))
        if not proposal.candidates:
            track = TrackResult(name, "fail", None, "",
                                "no MusicBrainz match")
        else:
            best = proposal.candidates[0]
            dist = round(float(best.distance), 3)
            track = TrackResult(name, status_for(dist), dist,
                                describe(best.info))
            if track.status != "pass":
                track.reason = f"mostly because {worst_penalty(best.distance)}"
            worst = max(worst, dist)
        result.tracks.append(track)
        if order[track.status] > order[result.status]:
            result.status = track.status
    result.distance = round(worst, 3)
    return result


def check_folder(folder: Path, files: list[Path],
                 target_ids: set[str]) -> FolderResult:
    """Read a folder's files and match it as an album or as tracks."""
    from beets.library import Item

    items = []
    for path in files:
        try:
            items.append(Item.from_path(str(path)))
        except Exception as error:  # beets raises several reader errors
            log.warning("cannot read %s: %s", path, error)
    if not items:
        return FolderResult(folder=str(folder), kind="album", status="fail",
                            distance=None, reason="no readable audio files")
    # aurral records an album's release even for a single-track download,
    # so the share of the album present decides, not the release ID.
    total = album_track_total(items)
    if total and len(items) >= total * ALBUM_SHARE_MIN:
        return check_album(folder, items, target_ids)
    if not total and target_ids:
        return check_album(folder, items, target_ids)
    return check_tracks(folder, items)


# --- Holding in MPD --------------------------------------------------------


def held_patterns(result: FolderResult) -> list[str]:
    """Return the .mpdignore patterns a result needs (empty = no hold)."""
    if result.status in ("pass", "approved"):
        return []
    if result.kind == "album":
        return ["*"]
    return [t.file for t in result.tracks if t.status != "pass"]


def apply_hold(folder: Path, patterns: list[str]) -> bool:
    """Write or remove this script's .mpdignore. Returns True on change.

    An .mpdignore written by someone else (no marker line) is never
    changed or removed.
    """
    ignore = folder / IGNORE_FILE
    existing = ignore.read_text(encoding="utf-8") if ignore.exists() else None
    if existing is not None and not existing.startswith(IGNORE_MARKER):
        log.warning("%s has its own %s; not changing it", folder, IGNORE_FILE)
        return False
    if not patterns:
        if existing is None:
            return False
        ignore.unlink()
        return True
    # Escape glob characters so a file name only ever matches itself.
    escaped = [p if p == "*" else glob_escape(p) for p in patterns]
    text = "\n".join([IGNORE_MARKER, *escaped]) + "\n"
    if existing == text:
        return False
    write_atomic(ignore, text)
    return True


def glob_escape(name: str) -> str:
    """Escape a file name for MPD's fnmatch-style .mpdignore patterns."""
    return "".join(f"[{c}]" if c in "*?[" else c for c in name)


def mpd_rescan(folders: list[Path], mpd_root: Path) -> None:
    """Ask MPD to rescan the given folders so holds take effect now."""
    if not folders:
        return
    try:
        import mpd
    except ImportError:
        log.warning("python-mpd2 is missing; run an MPD update by hand")
        return
    client = mpd.MPDClient()
    client.timeout = 30
    try:
        client.connect(env("MPD_HOST", "127.0.0.1"),
                       int(env("MPD_PORT", "6600")))
        for folder in folders:
            client.update(str(folder.relative_to(mpd_root)))
        client.disconnect()
    except (OSError, mpd.base.MPDError, ValueError) as error:
        log.warning("MPD rescan failed: %s", error)


# --- Reporting -------------------------------------------------------------


def notify(results: list[FolderResult], mode: str) -> None:
    """Send one Gotify message listing new review and fail results."""
    url = os.environ.get("GOTIFY_URL")
    token = os.environ.get("GOTIFY_TOKEN")
    flagged = [r for r in results if r.status in ("review", "fail")]
    if not (url and token and flagged):
        return
    held = " (hidden from MPD)" if mode == "hold" else ""
    lines = [f"{r.status.upper()}: {Path(r.folder).name}{held}"
             f" — {r.reason or r.matched or 'no match'}" for r in flagged]
    body = urllib.parse.urlencode({
        "title": f"Download check: {len(flagged)} to look at",
        "message": "\n".join(lines),
        "priority": "4",
    }).encode()
    request = urllib.request.Request(
        f"{url.rstrip('/')}/message", data=body,
        headers={"X-Gotify-Key": token})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    except OSError as error:
        log.warning("Gotify message failed: %s", error)


def write_reports(state: dict[str, Any], mode: str) -> None:
    """Write reports/latest.json and reports/latest.md from the state."""
    results = sorted(state["folders"].values(),
                     key=lambda r: ({"fail": 0, "review": 1}.get(
                         r["status"], 2), r["folder"]))
    write_atomic(REPORT_DIR / "latest.json", json.dumps(
        {"generated": now_iso(), "mode": mode, "results": results},
        indent=2))
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    lines = [
        "# Download check",
        "",
        f"Generated {human_time(now_iso())}, mode: {mode}. "
        + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())),
        "",
        f"Pass: distance up to {PASS_MAX}. Review: up to {REVIEW_MAX}. "
        "Fail: above that, or no match.",
        "",
    ]
    for r in results:
        dist = "—" if r["distance"] is None else f"{r['distance']:.3f}"
        lines.append(f"## {r['status'].upper()} {dist}  {r['folder']}")
        lines.append("")
        if r["matched"]:
            lines.append(f"- Matched: {r['matched']} ({r['matched_id']})")
        if r["target_id"] and r["target_id"] != r["matched_id"]:
            lines.append(f"- aurral wanted: {r['target_id']}")
        if r["reason"]:
            lines.append(f"- {r['reason']}")
        for t in r["tracks"]:
            if t["status"] != "pass":
                tdist = "—" if t["distance"] is None else f"{t['distance']}"
                lines.append(f"- {t['status']} {tdist} {t['file']}: "
                             f"{t['matched'] or t['reason']}")
        lines.append("")
    write_atomic(REPORT_DIR / "latest.md", "\n".join(lines))


# --- Commands --------------------------------------------------------------


class Checker:
    """Runs passes, re-checks and approvals against one shared state.

    The watch loop and the review web page run in one process; every
    change to state.json, holds and reports happens under `lock`, so a
    web action never collides with a pass.
    """

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.root = Path(env("DOWNLOAD_ROOT", "/home/william/Music/aurral"))
        self.mpd_root = Path(env("MPD_ROOT", "/home/william/Music"))
        self.settle = float(env("SETTLE_MINUTES", "10"))
        self.lock = threading.RLock()
        self._beets_ready = False

    def _setup(self) -> None:
        """Load beets' config and plugins once per process."""
        if not self._beets_ready:
            setup_beets()
            self._beets_ready = True

    def _targets(self) -> dict[str, set[str]]:
        """aurral's intended release IDs, keyed by host folder path."""
        if not os.environ.get("AURRAL_DB"):
            return {}
        return aurral_release_ids(
            os.environ["AURRAL_DB"],
            env("AURRAL_ROOT", "/data/downloads/aurral"), self.root)

    def _sync_hold(self, folder: Path, result: dict[str, Any]) -> bool:
        """Make a folder's .mpdignore match its result and the mode."""
        if self.mode != "hold":
            # Report mode (or switched from hold): lift earlier holds.
            return apply_hold(folder, [])
        res = FolderResult(**{k: v for k, v in result.items()
                              if k != "signature"})
        res.tracks = [TrackResult(**t) for t in result["tracks"]]
        return apply_hold(folder, held_patterns(res))

    def _check(self, folder: Path, files: list[Path], sig: str,
               targets: dict[str, set[str]]) -> tuple[FolderResult,
                                                      dict[str, Any]]:
        """Match one folder and return its result and stored form."""
        log.info("checking %s", folder)
        checked = check_folder(folder, files, targets.get(str(folder), set()))
        checked.checked_at = now_iso()
        return checked, asdict(checked) | {"signature": sig}

    def _finish(self, state: dict[str, Any], rescan: list[Path],
                new_results: list[FolderResult]) -> None:
        """Save state and reports, rescan MPD and send alerts."""
        save_state(state)
        write_reports(state, self.mode)
        mpd_rescan(rescan, self.mpd_root)
        notify(new_results, self.mode)

    def resolve(self, folder_arg: str) -> Path | None:
        """Turn a folder argument into a real folder under the root.

        Accepts an absolute path or one relative to the root. Returns
        None for anything outside the root or without audio files.
        """
        folder = Path(folder_arg)
        if not folder.is_absolute():
            folder = self.root / folder
        try:
            folder = folder.resolve(strict=True)
        except OSError:
            return None
        if self.root.resolve() not in folder.parents or not folder.is_dir():
            return None
        return folder if audio_files(folder) else None

    def run_pass(self) -> int:
        """Check every new or changed folder once. Returns an exit code."""
        if not self.root.is_dir():
            log.error("download root %s does not exist", self.root)
            return 1
        with self.lock:
            self._setup()
            state = load_state()
            targets = self._targets()
            new_results: list[FolderResult] = []
            rescan: list[Path] = []
            seen = set()
            for folder in album_folders(self.root):
                key = str(folder)
                seen.add(key)
                files = audio_files(folder)
                sig = signature(files)
                previous = state["folders"].get(key)
                if state["approved"].get(key) == sig:
                    result = previous or asdict(FolderResult(
                        key, "album", "approved", None))
                    result["status"] = "approved"
                    state["folders"][key] = result
                    if apply_hold(folder, []):
                        rescan.append(folder)
                    continue
                if previous and previous.get("signature") == sig:
                    result = previous
                elif not settled(files, self.settle):
                    log.info("still changing, skipped for now: %s", folder)
                    continue
                else:
                    checked, result = self._check(folder, files, sig, targets)
                    new_results.append(checked)
                    state["folders"][key] = result
                if self._sync_hold(folder, result):
                    rescan.append(folder)

            # Forget folders that no longer exist.
            for key in list(state["folders"]):
                if key not in seen:
                    del state["folders"][key]
                    state["approved"].pop(key, None)

            state["last_pass"] = now_iso()
            self._finish(state, rescan, new_results)
        log.info("checked %d folder(s), %d hold change(s)",
                 len(new_results), len(rescan))
        return 0

    def recheck(self, folder: Path) -> dict[str, Any]:
        """Check one folder now, dropping any approval it had."""
        with self.lock:
            self._setup()
            state = load_state()
            state["approved"].pop(str(folder), None)
            files = audio_files(folder)
            _, result = self._check(folder, files, signature(files),
                                    self._targets())
            state["folders"][str(folder)] = result
            rescan = [folder] if self._sync_hold(folder, result) else []
            # No Gotify alert: the person asking is looking at the result.
            self._finish(state, rescan, [])
            return result

    def snapshot(self) -> dict[str, Any]:
        """A copy of the current state, for the review page."""
        with self.lock:
            return load_state()

    def set_setting(self, key: str, value: str) -> None:
        """Save one review-page setting (such as the theme) in state."""
        with self.lock:
            state = load_state()
            state.setdefault("settings", {})[key] = value
            save_state(state)

    def approve(self, folder: Path) -> None:
        """Accept a folder as it is now and lift its hold."""
        with self.lock:
            state = load_state()
            state["approved"][str(folder)] = signature(audio_files(folder))
            if str(folder) in state["folders"]:
                state["folders"][str(folder)]["status"] = "approved"
            rescan = [folder] if apply_hold(folder, []) else []
            self._finish(state, rescan, [])

    def is_held(self, folder: Path) -> bool:
        """True when this script's .mpdignore is in the folder."""
        ignore = folder / IGNORE_FILE
        try:
            return ignore.read_text(encoding="utf-8").startswith(
                IGNORE_MARKER)
        except OSError:
            return False


def cmd_watch(checker: Checker) -> int:
    """Run a pass every CHECK_INTERVAL minutes, with the review page."""
    interval = float(env("CHECK_INTERVAL", "30")) * 60
    stop = threading.Event()

    def handle_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)
    port = int(env("CHECK_WEB_PORT", "0"))
    if port:
        import check_web

        check_web.start(checker, env("CHECK_WEB_LISTEN", "127.0.0.1"), port)
    while not stop.is_set():
        try:
            checker.run_pass()
        except Exception:  # keep watching after a failed pass
            log.exception("pass failed")
        stop.wait(interval)
    return 0


def cmd_status() -> int:
    """Print the last Markdown report."""
    report = REPORT_DIR / "latest.md"
    if not report.exists():
        print("No report yet; run a pass first.")
        return 1
    print(report.read_text(encoding="utf-8"))
    return 0


def cmd_approve(checker: Checker, folder_arg: str) -> int:
    """Accept a folder as it is now and lift its hold."""
    folder = checker.resolve(folder_arg)
    if folder is None:
        print(f"{folder_arg} is not a folder with audio files under "
              f"{checker.root}", file=sys.stderr)
        return 2
    checker.approve(folder)
    print(f"Approved {folder}. If its files change it is checked again.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(
        description="Check aurral/deemix downloads against MusicBrainz.")
    parser.add_argument(
        "-m", "--mode", choices=("report", "hold"),
        default=env("CHECK_MODE", "report"),
        help="report only, or also hide non-passing downloads from MPD "
             "(default: CHECK_MODE or report)")
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="log every step, including beets' own debug output")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.add_parser("run", help="check new and changed folders once")
    sub.add_parser("watch", help="run a check every CHECK_INTERVAL minutes "
                   "and serve the review page when CHECK_WEB_PORT is set")
    sub.add_parser("status", help="print the last report")
    approve = sub.add_parser(
        "approve", help="accept a held folder as it is and lift its hold")
    approve.add_argument(
        "folder", help="album folder, absolute or relative to DOWNLOAD_ROOT")
    return parser


def main() -> int:
    """Parse arguments and run the chosen command."""
    parser = build_parser()
    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return 0
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s")
    if not args.verbose:
        logging.getLogger("beets").setLevel(logging.WARNING)
        logging.getLogger("mpd").setLevel(logging.WARNING)
    checker = Checker(args.mode)
    if args.command == "run":
        return checker.run_pass()
    if args.command == "watch":
        return cmd_watch(checker)
    if args.command == "status":
        return cmd_status()
    return cmd_approve(checker, args.folder)


if __name__ == "__main__":
    sys.exit(main())
