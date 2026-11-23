"""Review web page for check-downloads.py (plain HTML forms).

Served by the download-check container's watch loop when CHECK_WEB_PORT is
set. It shows each download folder's pass/review/fail result and offers
two actions: Approve (accept the folder and show it in MPD again) and
Re-check now, plus Play/Stop and forward 15 seconds buttons for each
file, so a download can be heard before it is approved. It never deletes
or moves music; that stays aurral's job.

Everything except the player buttons works without JavaScript. The look
matches music-librarian's review page: myMPD's gray panels and
green highlight, and the same round half-white, half-black theme button.
Every page works with a keyboard and a screen reader: real headings,
labelled controls, a skip link and visible focus. Forms carry a
per-process token so other sites cannot submit them.

Inputs: the Checker object from check-downloads.py. Output: HTML pages on
CHECK_WEB_LISTEN:CHECK_WEB_PORT (127.0.0.1:18772 in docker-compose.yml).
"""

from __future__ import annotations

import html
import logging
import secrets
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

# Audio types the page can stream, by file suffix.
AUDIO_TYPES = {".mp3": "audio/mpeg", ".flac": "audio/flac",
               ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
               ".opus": "audio/ogg", ".wav": "audio/wav"}
CHUNK = 64 * 1024

# Player buttons: one Play/Stop button and a forward 15 seconds button per
# track. Served as /player.js so the page's security policy can keep
# inline scripts off. Without JavaScript the browser's own player shows.
PLAYER_JS = """'use strict';
(function () {
  var SKIP = 15;
  function fmt(seconds) {
    if (!isFinite(seconds)) { return '-:--'; }
    var s = Math.floor(seconds);
    return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  }
  var rows = document.querySelectorAll('.listen li');
  var audios = [];
  rows.forEach(function (row) {
    var audio = row.querySelector('audio');
    var controls = row.querySelector('.controls');
    var play = row.querySelector('.play');
    var fwd = row.querySelector('.fwd');
    var time = row.querySelector('.time');
    if (!audio || !controls) { return; }
    audios.push(audio);
    audio.removeAttribute('controls');
    controls.hidden = false;
    function show() {
      var playing = !audio.paused;
      play.querySelector('.icon').textContent = playing ? '\u25A0' : '\u25B6';
      play.querySelector('.label').textContent = playing ? 'Stop' : 'Play';
      play.setAttribute('aria-pressed', playing ? 'true' : 'false');
      row.classList.toggle('playing', playing);
      time.textContent = fmt(audio.currentTime) + ' / ' + fmt(audio.duration);
    }
    function stop() { audio.pause(); audio.currentTime = 0; show(); }
    play.addEventListener('click', function () {
      if (!audio.paused) { stop(); return; }
      audios.forEach(function (other) {
        if (other !== audio && !other.paused) {
          other.pause(); other.currentTime = 0;
        }
      });
      audio.play();
    });
    fwd.addEventListener('click', function () {
      if (audio.paused) { audio.play(); }
      var target = audio.currentTime + SKIP;
      audio.currentTime = isFinite(audio.duration) ?
        Math.min(target, audio.duration - 0.25) : target;
    });
    ['play', 'pause', 'timeupdate', 'loadedmetadata', 'ended'].forEach(
      function (name) { audio.addEventListener(name, show); });
    audio.addEventListener('ended', function () { audio.currentTime = 0; });
    show();
  });
}());
"""

log = logging.getLogger("check-downloads")

# List filters: key -> (heading, test on a stored result plus held flag).
FILTERS = {
    "flagged": "Needs a look",
    "held": "Hidden from MPD",
    "review": "Review",
    "fail": "Fail",
    "approved": "Approved",
    "pass": "Pass",
    "all": "All downloads",
}
STATUS_TEXT = {"pass": "Pass", "review": "Review", "fail": "Fail",
               "approved": "Approved"}
# Theme choices: "auto" follows the system's light/dark setting.
THEMES = {"auto": "Auto", "light": "Light", "dark": "Dark"}
THEME_TEXT = {"auto": "Auto (follows your system)", "light": "Light",
              "dark": "Dark"}
NEXT_THEME = {"auto": "light", "light": "dark", "dark": "auto"}

# Copied from music-librarian's web.py so both pages look the same.
# Colors follow myMPD's look: its gray panels and the green highlight
# (#28a745). Links use a lighter or darker green so text stays readable,
# and solid buttons use #198754 so white text on them is readable too.
DARK_COLORS = """color-scheme: dark;
  --bg: #212529; --surface: #343a40; --stripe: #2b3035; --fg: #f8f9fa;
  --muted: #adb5bd; --line: #495057; --accent: #28a745; --link: #45c867;
  --button: #198754; --on-button: #fff; --header: #343a40;
  --picked: #1e3a2a; --warn: #ea868f; --ok: #75b798; --ok-bg: #051b11;
  --warn-bg: #2c0b0e; --info-bg: #2b3035;"""

STYLE = """
:root { color-scheme: light;
  --bg: #f8f9fa; --surface: #e9ecef; --stripe: #f1f3f5; --fg: #212529;
  --muted: #495057; --line: #ced4da; --accent: #198754; --link: #157347;
  --button: #198754; --on-button: #fff; --header: #dee2e6;
  --picked: #d1e7dd; --warn: #a52834; --ok: #0f5132; --ok-bg: #d1e7dd;
  --warn-bg: #f8d7da; --info-bg: #e9ecef; --radius: 8px; }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme=light]) { """ + DARK_COLORS + """ } }
:root[data-theme=dark] { """ + DARK_COLORS + """ }
* { box-sizing: border-box; }
body { background: var(--bg); color: var(--fg); margin: 0;
  font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
a { color: var(--link); text-underline-offset: .15em; }
:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
.skip { position: absolute; left: -999px; }
.skip:focus { left: 1rem; top: .5rem; z-index: 10; background: var(--bg);
  padding: .5rem .75rem; border-radius: var(--radius); }
header { border-bottom: 1px solid var(--line); background: var(--header); }
header nav, main { max-width: 64rem; margin: 0 auto; padding: 0 1rem; }
nav ul { list-style: none; margin: 0; padding: 0; display: flex;
  flex-wrap: wrap; gap: .25rem; align-items: center; }
nav .brand { font-weight: 700; margin-right: auto; padding: .7rem 0; }
nav a { display: inline-block; padding: .7rem .75rem; text-decoration: none;
  border-bottom: 3px solid transparent; color: var(--fg); }
nav a:hover { border-bottom-color: var(--line); }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden;
  clip-path: inset(50%); white-space: nowrap; }
/* Theme button: a half white, half black circle. The tooltip shows on
   hover and on keyboard focus (CSS only; the page has no JavaScript). */
.theme { position: relative; margin: 0; padding: .3rem 0 .3rem .25rem; }
.theme button { width: 2.5rem; height: 2.5rem; min-height: 0; padding: 0;
  justify-content: center; border-radius: 50%; background: transparent;
  border-color: transparent; }
.theme button:hover { border-color: var(--line); }
.theme-icon { width: 1.5rem; height: 1.5rem; border-radius: 50%;
  border: 2px solid var(--fg);
  background: linear-gradient(90deg, #fff 50%, #000 50%); }
.theme .tip { position: absolute; right: 0; top: calc(100% + .1rem);
  z-index: 5; width: max-content; max-width: 16rem; padding: .3rem .6rem;
  border-radius: var(--radius); background: var(--fg); color: var(--bg);
  font-size: .85rem; line-height: 1.3; visibility: hidden; }
.theme:hover .tip, .theme button:focus-visible + .tip { visibility: visible; }
nav a[aria-current=page] { border-bottom-color: var(--accent);
  color: var(--fg); font-weight: 600; }
main { padding-bottom: 3rem; }
h1 { font-size: 1.6rem; line-height: 1.25; margin: 1.5rem 0 .75rem; }
h2 { font-size: 1.15rem; margin: 1.75rem 0 .5rem; }
.muted { color: var(--muted); }
.error { color: var(--warn); }
.notice { background: var(--info-bg); padding: .75rem 1rem;
  border-radius: var(--radius); border-left: 4px solid var(--accent); }
.panel { background: var(--surface); border: 1px solid var(--line);
  border-radius: var(--radius); padding: .75rem 1rem; }
.panel ul { margin: .25rem 0; padding-left: 1.25rem; }
.cards { list-style: none; padding: 0; margin: 1rem 0; display: grid;
  gap: .75rem; grid-template-columns: repeat(auto-fill, minmax(11rem, 1fr)); }
.card { display: flex; flex-direction: column; gap: .15rem; height: 100%;
  padding: .85rem 1rem; border: 1px solid var(--line);
  border-radius: var(--radius); background: var(--surface);
  text-decoration: none; color: var(--fg); }
.card:hover { border-color: var(--accent); }
.card .count { font-size: 1.75rem; font-weight: 700; line-height: 1.1; }
.card .label { color: var(--muted); }
.btn, button { font: inherit; display: inline-flex; align-items: center;
  gap: .4rem; min-height: 2.5rem; padding: .45rem 1rem; cursor: pointer;
  border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--surface); color: var(--fg); text-decoration: none; }
.btn:hover, button:hover { border-color: var(--accent); }
.primary { background: var(--button); border-color: var(--button);
  color: var(--on-button); font-weight: 600; }
.primary:hover { filter: brightness(1.08); }
.toolbar { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center;
  margin: 1rem 0; }
.toolbar form { margin: 0; }
.badge { display: inline-block; padding: .1rem .6rem; border-radius: 999px;
  font-size: .85rem; font-weight: 600; background: var(--surface);
  border: 1px solid var(--line); }
.badge.applied { background: var(--ok-bg); color: var(--ok);
  border-color: transparent; }
.badge.changed, .badge.missing { background: var(--warn-bg);
  color: var(--warn); border-color: transparent; }
.badge.pending { background: var(--info-bg); border-color: transparent; }
code { font-size: .9em; overflow-wrap: anywhere; }
fieldset { border: 1px solid var(--line); border-radius: var(--radius);
  margin: 1rem 0; padding: .75rem 1rem 1rem; }
legend { font-weight: 600; padding: 0 .35rem; }
input[type=text] { font: inherit; width: min(32rem, 100%); padding: .45rem .6rem;
  border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--bg); color: var(--fg); }
input[type=checkbox] { width: 1.3rem; height: 1.3rem; margin: 0;
  accent-color: var(--accent); cursor: pointer; vertical-align: middle; }
label { cursor: pointer; }
.chips { list-style: none; padding: 0; margin: .25rem 0 .75rem;
  display: flex; flex-wrap: wrap; gap: .5rem; }
.chip { display: inline-flex; align-items: center; gap: .5rem;
  padding: .4rem .8rem .4rem .6rem; border: 1px solid var(--line);
  border-radius: 999px; background: var(--bg); }
.chip:has(input:checked) { background: var(--picked);
  border-color: var(--accent); }
.chip .score { color: var(--muted); font-size: .85rem; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; padding: .5rem .6rem; vertical-align: top;
  border-bottom: 1px solid var(--line); }
/* Long unbroken values (M4A field names, AcoustID fingerprints) wrap
   instead of pushing the table wider than the window. */
.list td { overflow-wrap: anywhere; }
.list tbody tr:nth-child(even) { background: var(--stripe); }
.list tbody tr:hover { background: var(--surface); }
.list tbody tr:has(input:checked) { background: var(--picked); }
.list thead th { position: sticky; top: 0; z-index: 1; background: var(--bg);
  box-shadow: inset 0 -2px var(--line); border-bottom: 0; }
.list td.pick, .list th.pick { width: 3rem; text-align: center; }
.list td.pick { padding: 0; }
.list .fill { display: block; margin: -.5rem -.6rem; padding: .5rem .6rem;
  min-height: 100%; }
.list td.pick .fill { margin: 0; padding: .65rem .6rem; }
.actions { position: sticky; bottom: 0; z-index: 2; background: var(--bg);
  display: flex; flex-wrap: wrap; gap: .5rem 1rem; align-items: center;
  padding: .75rem 0; border-top: 1px solid var(--line); margin-top: .5rem; }
.pager { display: flex; gap: 1rem; margin: 1rem 0; }
details { margin: 1rem 0; }
summary { cursor: pointer; font-weight: 600; padding: .25rem 0; }
@media (max-width: 40rem) {
  h1 { font-size: 1.35rem; }
  .list thead { position: absolute; width: 1px; height: 1px; overflow: hidden;
    clip-path: inset(50%); }
  .list, .list tbody { display: block; }
  .list tr { display: grid; grid-template-columns: 1fr; gap: .15rem;
    padding: .6rem .5rem; border-bottom: 1px solid var(--line); }
  .list.pickable tr { grid-template-columns: 2.75rem 1fr; }
  .list td { display: block; border: 0; padding: 0; }
  .list.pickable td:not(.pick) { grid-column: 2; }
  .list td.pick { grid-row: 1 / span 3; width: auto; }
  .list td[data-label]::before { content: attr(data-label) ": ";
    color: var(--muted); font-size: .85rem; }
  .list .fill { display: inline; margin: 0; padding: 0; }
  nav .brand { flex-basis: 100%; padding-bottom: 0; }
  nav a { padding: .45rem .55rem; }
}
"""

# Additions for this page: result badges and the score column.
STYLE += """
.badge.pass { background: var(--ok-bg); color: var(--ok);
  border-color: transparent; }
.badge.review { background: var(--info-bg); border-color: var(--accent); }
.badge.fail { background: var(--warn-bg); color: var(--warn);
  border-color: transparent; }
.badge.approved { background: var(--picked); border-color: transparent; }
.badge.held { background: transparent; }
.listen { list-style: none; padding: 0; margin: .5rem 0; }
.listen li { display: flex; flex-wrap: wrap; align-items: center;
  gap: .25rem 1rem; padding: .5rem 0; border-bottom: 1px solid var(--line); }
.listen .name { flex: 1 1 14rem; overflow-wrap: anywhere; }
.listen audio { flex: 1 1 18rem; max-width: 100%; height: 2.5rem; }
.listen .controls { display: inline-flex; align-items: center; gap: .5rem; }
.listen .controls[hidden] { display: none; }
.listen .play { min-width: 6rem; justify-content: center; }
.listen .icon { width: 1em; text-align: center; }
.listen .time { color: var(--muted); font-variant-numeric: tabular-nums;
  min-width: 6.5rem; }
.listen li.playing .name { font-weight: 600; }
/* music-librarian's table lets text break anywhere; keep badges and the
   reason readable here, and let only the folder name wrap. */
.list .badge { white-space: nowrap; overflow-wrap: normal; }
.list td.result { width: 1%; white-space: nowrap; }
.list td.why { min-width: 12rem; overflow-wrap: break-word; }
.list td.score { white-space: nowrap; font-variant-numeric: tabular-nums; }
dl.facts { display: grid; grid-template-columns: max-content 1fr;
  gap: .35rem 1rem; margin: 0; }
dl.facts dt { color: var(--muted); }
dl.facts dd { margin: 0; overflow-wrap: anywhere; }
@media (max-width: 40rem) { dl.facts { grid-template-columns: 1fr; }
  dl.facts dd { margin-bottom: .4rem; } }
"""


def esc(value: Any) -> str:
    """HTML-escape any value."""
    return html.escape(str(value), quote=True)


def human_time(stamp: str | None) -> str:
    """Stored ISO UTC time shown in local time: 'MM/DD/YYYY h:mm AM CST'.

    The local zone comes from the TZ environment variable, like
    music-librarian. Returns '' when there is no time.
    """
    if not stamp:
        return ""
    try:
        moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return esc(stamp)
    local = moment.replace(tzinfo=timezone.utc).astimezone()
    hour = local.hour % 12 or 12
    return (f"{local:%m/%d/%Y} {hour}:{local:%M} "
            f"{'AM' if local.hour < 12 else 'PM'} {local.tzname() or 'UTC'}")


def score_text(distance: float | None) -> str:
    """A match distance as text; a dash when there was no match."""
    return "—" if distance is None else f"{distance:.3f}"


def mb_link(mbid: str, kind: str = "release") -> str:
    """Link to a MusicBrainz release or release group."""
    path = "release-group" if kind == "release-group" else "release"
    return (f"<a href=\"https://musicbrainz.org/{path}/{esc(mbid)}\" "
            f"rel=\"noreferrer\">{esc(mbid)}</a>")


class ReviewServer(ThreadingHTTPServer):
    """HTTP server that carries the Checker and the form token."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], checker: Any) -> None:
        super().__init__(address, Handler)
        self.checker = checker
        self.token = secrets.token_urlsafe(24)


def start(checker: Any, listen: str, port: int) -> None:
    """Serve the review page in a background thread."""
    server = ReviewServer((listen, port), checker)
    thread = threading.Thread(target=server.serve_forever, daemon=True,
                              name="review-page")
    thread.start()
    log.info("review page on http://%s:%d/", listen, port)


class Handler(BaseHTTPRequestHandler):
    """Pages and form actions for the review page."""

    server: ReviewServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Keep routine page requests out of the container log."""

    # --- helpers ---------------------------------------------------------

    @property
    def checker(self) -> Any:
        """The shared Checker."""
        return self.server.checker

    def rel(self, folder: str) -> str:
        """A folder path relative to the download root, for display."""
        try:
            return str(Path(folder).relative_to(self.checker.root))
        except ValueError:
            return folder

    def folder_href(self, folder: str) -> str:
        """URL of a folder's detail page."""
        return "/folder?" + urlencode({"f": self.rel(folder)})

    def send_page(self, title: str, body: str,
                  status: HTTPStatus = HTTPStatus.OK) -> None:
        """Wrap body in the page layout and send it."""
        theme = self.checker.snapshot().get("settings", {}).get(
            "theme", "auto")
        if theme not in THEMES:
            theme = "auto"
        # "auto" leaves data-theme off so the system setting decides.
        theme_attr = "" if theme == "auto" else f' data-theme="{theme}"'
        page = (
            f"<!doctype html><html lang=\"en\"{theme_attr}><head>"
            "<meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, "
            f"initial-scale=1\"><title>{esc(title)} - Download check</title>"
            f"<style>{STYLE}</style></head><body>"
            "<a class=\"skip\" href=\"#main\">Skip to content</a>"
            f"<header><nav aria-label=\"Main\"><ul>{self.nav_links()}"
            f"<li>{self.theme_form(theme)}</li></ul></nav></header>"
            f"<main id=\"main\">{body}</main></body></html>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'self'; "
                         "media-src 'self'; form-action 'self'; "
                         "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(page)

    def nav_links(self) -> str:
        """Main navigation, marking the current page for screen readers."""
        url = urlsplit(self.path)
        current_filter = parse_qs(url.query).get("filter", ["flagged"])[0]
        links = [("/", "Overview", url.path == "/"),
                 ("/list?filter=flagged", "Needs a look",
                  url.path == "/list" and current_filter == "flagged"),
                 ("/list?filter=all", "All downloads",
                  url.path == "/list" and current_filter == "all")]
        items = ["<li class=\"brand\">Download check</li>"]
        for href, label, current in links:
            mark = ' aria-current="page"' if current else ""
            items.append(f"<li><a href=\"{href}\"{mark}>{label}</a></li>")
        return "".join(items)

    def theme_form(self, theme: str) -> str:
        """Header button that steps through Auto, Light and Dark colors.

        Same control as music-librarian's: screen readers hear the
        current choice and what the click does; the tooltip shows the
        same to mouse and keyboard users.
        """
        current = THEME_TEXT[theme]
        following = NEXT_THEME[theme]
        action = f"Click for {THEMES[following]}."
        return (f"<form class=\"theme\" method=\"post\" action=\"/theme\">"
                f"{self.token_field()}<input type=\"hidden\" name=\"back\" "
                f"value=\"{esc(self.path)}\"><button type=\"submit\" "
                f"name=\"theme\" value=\"{following}\">"
                "<span class=\"theme-icon\" aria-hidden=\"true\"></span>"
                f"<span class=\"sr-only\">Theme: {current}. {action}</span>"
                f"</button><span class=\"tip\" aria-hidden=\"true\">Theme: "
                f"{current}. {action}</span></form>")

    def token_field(self) -> str:
        """Hidden form token."""
        return (f"<input type=\"hidden\" name=\"token\" "
                f"value=\"{esc(self.server.token)}\">")

    def read_form(self) -> dict[str, list[str]] | None:
        """Parse a POSTed form; None if it is too big or the token is wrong."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length > 100_000:
            return None
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"),
                        keep_blank_values=True)
        token = form.get("token", [""])[0]
        if not secrets.compare_digest(token, self.server.token):
            return None
        return form

    def redirect(self, location: str) -> None:
        """303 redirect after a form post."""
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def not_found(self) -> None:
        """404 page."""
        self.send_page("Not found", "<h1>Not found</h1><p>That folder is "
                       "gone or was never checked. <a href=\"/\">Back to "
                       "the overview</a>.</p>", HTTPStatus.NOT_FOUND)

    def notice(self, message: str) -> str:
        """A status message from the last action, if any."""
        return (f"<p class=\"notice\" role=\"status\">{esc(message)}</p>"
                if message else "")

    def rows(self) -> list[tuple[dict[str, Any], bool]]:
        """Every stored result with its held flag."""
        state = self.checker.snapshot()
        return [(result, self.checker.is_held(Path(result["folder"])))
                for result in state["folders"].values()]

    @staticmethod
    def matches(name: str, result: dict[str, Any], held: bool) -> bool:
        """True when a result belongs in the named list."""
        status = result["status"]
        if name == "flagged":
            return status in ("review", "fail")
        if name == "held":
            return held
        if name == "all":
            return True
        return status == name

    # --- routing ---------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (stdlib name)
        """Read-only pages."""
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        message = query.get("msg", [""])[0]
        if url.path == "/":
            return self.overview(message)
        if url.path == "/list":
            return self.list_page(query.get("filter", ["flagged"])[0],
                                  message)
        if url.path == "/player.js":
            return self.send_script()
        if url.path == "/audio":
            return self.send_audio(query.get("f", [""])[0],
                                   query.get("n", [""])[0])
        if url.path == "/folder":
            return self.folder_page(query.get("f", [""])[0], message)
        return self.not_found()

    def do_POST(self) -> None:  # noqa: N802 (stdlib name)
        """Theme, approve and re-check."""
        form = self.read_form()
        if form is None:
            return self.send_page(
                "Expired form", "<h1>That form has expired</h1><p>Reload the "
                "page and try again.</p>", HTTPStatus.FORBIDDEN)
        path = urlsplit(self.path).path
        if path == "/theme":
            theme = form.get("theme", [""])[0]
            self.checker.set_setting(
                "theme", theme if theme in THEMES else "auto")
            back = form.get("back", ["/"])[0]
            # Only return to a page on this site.
            if not back.startswith("/") or back.startswith("//"):
                back = "/"
            return self.redirect(back)
        if path in ("/approve", "/recheck"):
            return self.folder_action(path[1:], form.get("f", [""])[0])
        return self.not_found()

    # --- pages -----------------------------------------------------------

    def overview(self, message: str) -> None:
        """Counts per list, the last pass and the mode."""
        rows = self.rows()
        cards = "".join(
            f"<li><a class=\"card\" href=\"/list?filter={key}\">"
            f"<span class=\"count\">"
            f"{sum(self.matches(key, r, h) for r, h in rows)}</span>"
            f"<span class=\"label\">{esc(label)}</span></a></li>"
            for key, label in FILTERS.items())
        state = self.checker.snapshot()
        mode = ("Hold: anything that does not pass is hidden from MPD until "
                "you approve it." if self.checker.mode == "hold" else
                "Report only: nothing is hidden from MPD.")
        self.send_page("Overview", (
            f"<h1>Overview</h1>{self.notice(message)}"
            "<p>Download check looks over the albums and tracks that aurral "
            "and deemix download into your music folder. It compares each "
            "folder with MusicBrainz, the same way <code>beet import</code> "
            "scores a match, to catch wrong releases, missing tracks and "
            "mismatched artist names. Each folder gets a result (Pass, "
            "Review or Fail) and a score. Nothing is imported, retagged or "
            "moved. In hold mode, anything that does not pass is hidden from "
            "MPD until you approve it, so a bad download does not end up in "
            "your library.</p>"
            "<h2 id=\"by-list\">Downloads by result</h2>"
            f"<ul class=\"cards\" aria-labelledby=\"by-list\">{cards}</ul>"
            "<div class=\"toolbar\"><a class=\"btn primary\" "
            "href=\"/list?filter=flagged\">Review what needs a look</a>"
            "</div><h2>How it works</h2><div class=\"panel\"><ul>"
            "<li>Last check: "
            f"{human_time(state.get('last_pass')) or 'not yet'}"
            "</li><li>New downloads are checked every "
            f"{esc(self.checker_interval())} minutes.</li>"
            f"<li>{esc(mode)}</li>"
            "<li>Pass: score up to 0.15. Review: up to 0.30, or an album "
            "with missing or extra tracks. Fail: above 0.30, or no match. "
            "0 is a perfect match.</li></ul></div>"))

    @staticmethod
    def checker_interval() -> str:
        """The watch interval in minutes, as set in the environment."""
        import os

        return os.environ.get("CHECK_INTERVAL") or "30"

    def list_page(self, name: str, message: str) -> None:
        """A table of the results in one list."""
        if name not in FILTERS:
            name = "flagged"
        order = {"fail": 0, "review": 1, "approved": 2, "pass": 3}
        rows = sorted(((r, h) for r, h in self.rows()
                       if self.matches(name, r, h)),
                      key=lambda row: (order.get(row[0]["status"], 4),
                                       self.rel(row[0]["folder"]).lower()))
        tabs = " ".join(
            (f'<a class="btn primary" href="/list?filter={key}" '
             f'aria-current="page">{esc(label)}</a>') if key == name else
            f'<a class="btn" href="/list?filter={key}">{esc(label)}</a>'
            for key, label in FILTERS.items())
        if not rows:
            table = "<p class=\"muted\">Nothing here.</p>"
        else:
            body = "".join(self.list_row(r, h) for r, h in rows)
            table = (
                "<table class=\"list\"><caption class=\"sr-only\">"
                f"{esc(FILTERS[name])}</caption><thead><tr>"
                "<th scope=\"col\">Result</th><th scope=\"col\">Folder</th>"
                "<th scope=\"col\">Score</th><th scope=\"col\">Why</th>"
                f"</tr></thead><tbody>{body}</tbody></table>")
        self.send_page(FILTERS[name], (
            f"<h1>{esc(FILTERS[name])}</h1>{self.notice(message)}"
            f"<nav class=\"toolbar\" aria-label=\"Lists\">{tabs}</nav>"
            f"<p class=\"muted\">{len(rows)} folder(s).</p>{table}"))

    def list_row(self, result: dict[str, Any], held: bool) -> str:
        """One table row for a result."""
        status = result["status"]
        badges = (f"<span class=\"badge {esc(status)}\">"
                  f"{esc(STATUS_TEXT.get(status, status))}</span>")
        if held:
            badges += " <span class=\"badge held\">Hidden</span>"
        reason = result.get("reason") or ""
        if not reason and result.get("kind") == "tracks":
            bad = [t for t in result.get("tracks", [])
                   if t["status"] != "pass"]
            reason = (f"{len(bad)} of {len(result.get('tracks', []))} "
                      "track(s) need a look" if bad else "")
        return (
            f"<tr><td class=\"result\" data-label=\"Result\">{badges}</td>"
            f"<td data-label=\"Folder\"><a href=\""
            f"{esc(self.folder_href(result['folder']))}\">"
            f"{esc(self.rel(result['folder']))}</a></td>"
            f"<td class=\"score\" data-label=\"Score\">"
            f"{score_text(result.get('distance'))}</td>"
            f"<td class=\"why\" data-label=\"Why\">"
            f"{esc(reason) or self.no_reason(status)}"
            "</td></tr>")

    @staticmethod
    def no_reason(status: str) -> str:
        """Muted text for a row with nothing to explain."""
        text = "matches" if status in ("pass", "approved") else "—"
        return f"<span class=\"muted\">{text}</span>"

    def folder_page(self, rel_path: str, message: str) -> None:
        """Everything known about one folder, with its actions."""
        folder = self.checker.resolve(rel_path) if rel_path else None
        result = (self.checker.snapshot()["folders"].get(str(folder))
                  if folder else None)
        if folder is None or result is None:
            return self.not_found()
        held = self.checker.is_held(folder)
        status = result["status"]
        facts = [
            ("Result", f"<span class=\"badge {esc(status)}\">"
                       f"{esc(STATUS_TEXT.get(status, status))}</span>"),
            ("Score", f"{score_text(result.get('distance'))} "
                      "<span class=\"muted\">(0 is a perfect match)</span>"),
            ("In MPD", "Hidden until you approve it" if held else "Shown"),
            ("Checked as", "a whole album" if result.get("kind") == "album"
             else "single tracks, each on its own"),
        ]
        if result.get("matched"):
            matched = esc(result["matched"])
            if result.get("matched_id"):
                matched += f" ({mb_link(result['matched_id'])})"
            facts.append(("Closest MusicBrainz match", matched))
        if result.get("target_id"):
            same = result["target_id"] == result.get("matched_id")
            facts.append((
                "aurral wanted",
                ("the same release" if same else
                 mb_link(result["target_id"],
                         result.get("target_kind") or "release")
                 + (" (any release of this album)"
                    if result.get("target_kind") == "release-group"
                    else ""))))
        if result.get("reason"):
            facts.append(("Why", esc(result["reason"])))
        if result.get("checked_at"):
            facts.append(("Checked", human_time(result["checked_at"])))
        facts_html = "".join(f"<dt>{label}</dt><dd>{value}</dd>"
                             for label, value in facts)
        sections = [self.listen_section(folder, rel_path),
                    self.track_section(result)]
        hidden = (f"<input type=\"hidden\" name=\"f\" "
                  f"value=\"{esc(rel_path)}\">")
        # Only review and fail results have anything to approve.
        approve = ("" if status not in ("review", "fail") else
                   f"<form method=\"post\" action=\"/approve\">"
                   f"{self.token_field()}{hidden}<button type=\"submit\" "
                   "class=\"primary\">Approve"
                   f"{' and show in MPD' if held else ''}</button></form>")
        recheck_label = ("Undo approval and re-check" if status == "approved"
                         else "Re-check now")
        actions = (
            f"<div class=\"toolbar\">{approve}"
            f"<form method=\"post\" action=\"/recheck\">{self.token_field()}"
            f"{hidden}<button type=\"submit\">{recheck_label}</button>"
            "</form></div><p class=\"muted\">To remove or replace this "
            "download, delete or re-download it in aurral; it is checked "
            "again on its own.</p>")
        self.send_page(self.rel(str(folder)), (
            f"<h1>{esc(self.rel(str(folder)))}</h1>{self.notice(message)}"
            f"<div class=\"panel\"><dl class=\"facts\">{facts_html}</dl>"
            f"</div>{actions}{''.join(sections)}"))

    @staticmethod
    def track_section(result: dict[str, Any]) -> str:
        """Per-track results, missing tracks and extra files."""
        parts = []
        tracks = result.get("tracks") or []
        if tracks:
            rows = "".join(
                f"<tr><td class=\"result\" data-label=\"Result\">"
                f"<span class=\"badge "
                f"{esc(t['status'])}\">"
                f"{esc(STATUS_TEXT.get(t['status'], t['status']))}"
                f"</span></td><td data-label=\"File\">{esc(t['file'])}</td>"
                f"<td class=\"score\" data-label=\"Score\">"
                f"{score_text(t.get('distance'))}</td>"
                f"<td data-label=\"Matched\">"
                f"{esc(t.get('matched') or t.get('reason') or '')}</td></tr>"
                for t in tracks)
            parts.append(
                "<h2>Tracks</h2><table class=\"list\"><thead><tr>"
                "<th scope=\"col\">Result</th><th scope=\"col\">File</th>"
                "<th scope=\"col\">Score</th><th scope=\"col\">Matched "
                f"MusicBrainz recording</th></tr></thead><tbody>{rows}"
                "</tbody></table>")
        if result.get("missing_tracks"):
            items = "".join(f"<li>{esc(t)}</li>"
                            for t in result["missing_tracks"])
            parts.append("<h2>Tracks on the release with no file</h2>"
                         f"<div class=\"panel\"><ul>{items}</ul></div>")
        if result.get("extra_files"):
            items = "".join(f"<li>{esc(f)}</li>"
                            for f in result["extra_files"])
            parts.append("<h2>Files that are not on the release</h2>"
                         f"<div class=\"panel\"><ul>{items}</ul></div>")
        return "".join(parts)

    def listen_section(self, folder: Path, rel_path: str) -> str:
        """A Play/Stop and a +15 s button for each file in the folder.

        player.js swaps the browser's own <audio controls> player for
        the two buttons and a time readout; without JavaScript the
        browser's player stays. Only each file's length is fetched
        before play is pressed.
        """
        files = [p for p in sorted(folder.iterdir())
                 if p.is_file() and p.suffix.lower() in AUDIO_TYPES]
        if not files:
            return ""
        items = "".join(
            f"<li><span class=\"controls\" hidden>"
            f"<button type=\"button\" class=\"play\" aria-pressed=\"false\" "
            f"aria-describedby=\"track-{index}\"><span class=\"icon\" "
            "aria-hidden=\"true\">&#9654;</span><span class=\"label\">"
            "Play</span></button><button type=\"button\" class=\"fwd\" "
            f"aria-describedby=\"track-{index}\"><span aria-hidden=\"true\">"
            "+15 s</span><span class=\"sr-only\">Forward 15 seconds</span>"
            "</button><span class=\"time\"></span></span>"
            f"<span class=\"name\" id=\"track-{index}\">"
            f"{esc(path.name)}</span><audio controls preload=\"metadata\" "
            f"aria-labelledby=\"track-{index}\" src=\""
            + esc("/audio?" + urlencode({"f": rel_path, "n": path.name},
                                        quote_via=quote))
            + "\"></audio></li>"
            for index, path in enumerate(files, 1))
        return (f"<h2>Listen</h2><ul class=\"listen\">{items}</ul>"
                "<script src=\"/player.js\" defer></script>")

    def send_script(self) -> None:
        """Serve the player buttons' script."""
        body = PLAYER_JS.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_audio(self, rel_path: str, name: str) -> None:
        """Stream one audio file, with byte ranges so seeking works.

        Only a plain file name inside a checked folder under the download
        root is served, and only with an audio suffix.
        """
        folder = self.checker.resolve(rel_path) if rel_path else None
        if (folder is None or not name or "/" in name or "\\" in name
                or name in (".", "..")):
            return self.not_found()
        path = folder / name
        suffix = path.suffix.lower()
        if suffix not in AUDIO_TYPES or not path.is_file() \
                or path.resolve().parent != folder:
            return self.not_found()
        size = path.stat().st_size
        start, end = 0, size - 1
        partial = False
        ranges = self.headers.get("Range", "")
        if ranges.startswith("bytes=") and "," not in ranges:
            first, _, last = ranges[6:].partition("-")
            try:
                if first:
                    start = int(first)
                    end = min(int(last), size - 1) if last else size - 1
                elif last:
                    start = max(size - int(last), 0)
                partial = True
            except ValueError:
                partial = False
                start, end = 0, size - 1
            if partial and (start > end or start >= size):
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_response(HTTPStatus.PARTIAL_CONTENT if partial
                           else HTTPStatus.OK)
        self.send_header("Content-Type", AUDIO_TYPES[suffix])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        remaining = end - start + 1
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                while remaining > 0:
                    chunk = handle.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # The browser stopped or skipped ahead; that is normal.
            pass

    # --- actions ---------------------------------------------------------

    def folder_action(self, action: str, rel_path: str) -> None:
        """Approve or re-check one folder, then show it again."""
        folder = self.checker.resolve(rel_path) if rel_path else None
        if folder is None:
            return self.not_found()
        if action == "approve":
            self.checker.approve(folder)
            text = "Approved. MPD shows it again; it is checked again only " \
                   "if its files change."
        else:
            try:
                result = self.checker.recheck(folder)
            except Exception as error:  # report, don't crash the page
                log.exception("re-check failed for %s", folder)
                text = f"Re-check failed: {error}"
            else:
                label = STATUS_TEXT.get(result["status"], result["status"])
                text = (f"Re-checked: {label}, score "
                        f"{score_text(result.get('distance'))}.")
        self.redirect("/folder?" + urlencode({"f": rel_path, "msg": text},
                                             quote_via=quote))
