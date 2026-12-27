# Download check

Download check looks over the albums and tracks that [aurral](https://github.com/lklynet/aurral) and deemix download into your music folder. It compares each folder with MusicBrainz, the same way `beet import` scores a match, to catch wrong releases, missing tracks and mismatched artist names.

Part of [MPD Music Tools](https://github.com/bonelifer/mpd-music-tools), a list of related tools for MPD, myMPD and music libraries.

Each folder gets a result (Pass, Review or Fail) and a score from 0 (perfect) up. Nothing is imported, retagged or moved. In hold mode, anything that does not pass is hidden from MPD with an `.mpdignore` file until you approve it, so a bad download does not end up in your library. aurral's own files and database are never changed.

## What you get

- A review page at http://127.0.0.1:18772/ with an overview, a "Needs a look" list, and every download with the reason it scored the way it did.
- Approve a held folder from the page, or from the command line.
- Optional Gotify alerts for Review and Fail results.
- A JSON and a Markdown report of the last pass in `data/reports/`.

## How the score works

| Result | Score |
|---|---|
| Pass | up to 0.15 |
| Review | up to 0.30, or an album with missing or extra tracks |
| Fail | above 0.30, or no match |

A folder with most of an album is matched as an album, against the exact MusicBrainz release aurral was after when it knows it. A folder with only a few tracks is matched track by track using the recording ID deemix writes into each file.

## Install

The stack expects to sit next to the aurral stack (`../aurral/data/config` holds aurral's database).

```bash
cd ~/Desktop/hl/dockhand/data/stacks/download-check
nano .env                                  # Gotify settings, optional
make up
```

Then open http://127.0.0.1:18772/. New downloads are checked every 30 minutes, after they have been left alone for 10 minutes.

## Settings

Set in `docker-compose.yml`:

| Variable | Meaning | Default |
|---|---|---|
| `CHECK_MODE` | `report` only reports; `hold` also hides non-passing downloads from MPD | `hold` |
| `CHECK_INTERVAL` | Minutes between passes | `30` |
| `SETTLE_MINUTES` | Skip folders changed more recently than this | `10` |
| `CHECK_WEB_PORT` | Port of the review page (`0` turns it off) | `18772` |
| `GOTIFY_URL`, `GOTIFY_TOKEN` | Alerts, set in `.env` | off |

## Command line

```bash
sudo docker exec download-check /scripts/check-downloads.py status
sudo docker exec download-check /scripts/check-downloads.py approve FOLDER
```

## Files

- `scripts/check-downloads.py` runs the checks.
- `scripts/check_web.py` serves the review page.
- `install-mympd-tile.py` adds a myMPD tile that opens the review page.
- `tools/review-screenshots.js` takes the screenshots in `review-screenshots/`.
- `data/` holds the beets config, state and reports. It is not committed.

## License

This project is licensed under the **GNU General Public License v3.0**.

See [LICENSE](../LICENSE) for more information.
