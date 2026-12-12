"""Finding a subtitle on OpenSubtitles for a film that has none. Qt-free.

The preparer only ever finds subtitles that came with a film: text tracks in
the container, and sidecars beside it. A film with neither -- or with image
subtitles, which the preparer skips rather than OCR -- has nothing to show on
the phone's Subtitles sheet. This is the way to give it one: search, let a
person choose, download. pipeline.add_subtitle puts the choice on the share.

WHY THE HASH IS OF THE ORIGINAL

OpenSubtitles' strongest match is the "movie hash": the file's size plus a sum
over its first and last 64 KiB. A subtitle that matches it was timed against
that exact release, which is the only kind of match that promises the lines
arrive with the mouths. The hash has to be of the file the release group put
out -- the source this app found -- and never of the preparer's re-encode,
which is a file nobody else has and whose hash matches nothing. A search by
TMDb id or title is the fallback: the right film, perhaps a different cut.

WHY THERE IS NO CACHE

prep.Tmdb caches every answer, and this does not. A search is cheap and its
answer changes as people upload; a download is metered -- a free account gets a
handful a day -- and caching one would only hide the file on the share that
already holds it.

WHAT IS SENT

The API key, the account login when downloading, and what identifies the film:
its hash, its TMDb id or its title. The User-Agent names the app and its
version, as OpenSubtitles asks, and nothing about the person running it.
"""

import json
import logging
import os
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger(__name__)

API = "https://api.opensubtitles.com/api/v1"
SIGNUP = "https://www.opensubtitles.com/en/consumers"

# The hash reads this much from each end of the file.
HASH_CHUNK = 64 * 1024


class OpenSubtitlesError(Exception):
    pass


def _user_agent():
    try:
        from importlib.metadata import version
        return "playstick v%s" % version("playstick")
    except Exception:
        return "playstick v1"


def movie_hash(path):
    """The OpenSubtitles hash of a file, as 16 hex digits, or None for a file
    too small to have one (under 128 KiB: the two ends would overlap) or one
    that cannot be read."""
    try:
        size = os.path.getsize(path)
        if size < 2 * HASH_CHUNK:
            return None
        total = size
        with open(path, "rb") as fh:
            head = fh.read(HASH_CHUNK)
            fh.seek(size - HASH_CHUNK)
            tail = fh.read(HASH_CHUNK)
    except OSError:
        return None
    for chunk in (head, tail):
        for (word,) in struct.iter_unpack("<Q", chunk):
            total = (total + word) & 0xFFFFFFFFFFFFFFFF
    return "%016x" % total


_SRT_CUE = re.compile(r"^\s*\d+\s*\n\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->",
                      re.M)


def to_srt_text(data, fallback="cp1252"):
    """Downloaded bytes as UTF-8 SRT bytes, or OpenSubtitlesError.

    Most files on OpenSubtitles are UTF-8; the older ones are whatever the
    uploader's Windows used, which for the languages this is mostly asked
    about is cp1252. Anything that is not SRT once decoded -- a page of HTML
    from a link that expired, say -- is refused here rather than placed on the
    share, because the stick hands every subtitle row to mpv and a bad one is
    a film that starts with garbage on the screen.
    """
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    for encoding in ("utf-8", fallback, "latin-1"):
        try:
            text = data.decode(encoding)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not _SRT_CUE.search(text):
        raise OpenSubtitlesError("What OpenSubtitles sent is not an SRT file.")
    return text.encode("utf-8")


class OpenSubtitles:
    """One session with the REST API. Not thread-safe; make one per job."""

    def __init__(self, key, opener=None, interval=1.0):
        if not key:
            raise OpenSubtitlesError(
                "No OpenSubtitles API key is set -- Config, Settings.")
        self._key = key
        self._base = API
        self._token = None
        self._open = opener or urllib.request.urlopen
        self._interval = interval
        self._last = 0.0
        self.remaining = None       # downloads left today, once one is made

    # --- transport ---------------------------------------------------------

    def _request(self, method, path, params=None, body=None, auth=False):
        url = self._base + path
        if params:
            # Sorted and lower-case, as the API asks: anything else is
            # answered with a redirect to the URL it would have preferred.
            url += "?" + urllib.parse.urlencode(sorted(
                (k, str(v).lower()) for k, v in params.items()
                if v not in (None, "")))
        headers = {"Api-Key": self._key, "User-Agent": _user_agent(),
                   "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self._token:
            headers["Authorization"] = "Bearer " + self._token
        wait = self._interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        try:
            with self._open(request, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            raise OpenSubtitlesError(self._explain(exc)) from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise OpenSubtitlesError(
                "OpenSubtitles did not answer: %s" % reason) from None
        except ValueError:
            raise OpenSubtitlesError(
                "OpenSubtitles answered with something that is not JSON.") \
                from None

    @staticmethod
    def _explain(exc):
        try:
            reply = json.loads(exc.read().decode("utf-8") or "{}")
        except (ValueError, OSError):
            reply = {}
        message = reply.get("message") or reply.get("errors") or ""
        if isinstance(message, list):
            message = "; ".join(str(m) for m in message)
        if exc.code == 401:
            return ("OpenSubtitles turned down the login or the API key%s."
                    % (": %s" % message if message else ""))
        if exc.code == 406:
            reset = reply.get("reset_time") or ""
            return ("Today's OpenSubtitles download allowance is used up%s."
                    % (" -- it resets in %s" % reset if reset else ""))
        if exc.code == 429:
            return "OpenSubtitles says too many requests; try again shortly."
        return "OpenSubtitles answered %d%s" % (
            exc.code, ": %s" % message if message else "")

    # --- the API -----------------------------------------------------------

    def login(self, username, password):
        if not username or not password:
            raise OpenSubtitlesError(
                "Downloading needs an OpenSubtitles username and password "
                "-- Config, Settings.")
        reply = self._request("POST", "/login",
                              body={"username": username,
                                    "password": password})
        self._token = reply.get("token")
        if not self._token:
            raise OpenSubtitlesError("OpenSubtitles did not return a login.")
        # A VIP account is served from its own host, and says so here.
        base = reply.get("base_url")
        if base:
            self._base = "https://%s/api/v1" % base.split("://")[-1].strip("/")
        allowed = (reply.get("user") or {}).get("allowed_downloads")
        LOG.info("logged in to OpenSubtitles%s",
                 " (%s downloads a day)" % allowed if allowed else "")

    def search(self, moviehash=None, tmdb_id=None, query=None, year=None,
               languages="en"):
        """Candidates as plain rows, hash matches first, then most downloaded.

        One request per kind of match, merged: asked together, the API
        narrows to subtitles that match everything, and a hash match
        uploaded under a different id would be lost.
        """
        rows = {}
        asks = []
        if moviehash:
            asks.append({"moviehash": moviehash})
        if tmdb_id:
            asks.append({"tmdb_id": tmdb_id})
        elif query:
            asks.append({"query": query, "year": year})
        for ask in asks:
            ask = dict(ask, languages=languages, type="movie")
            reply = self._request("GET", "/subtitles", params=ask)
            for row in _rows(reply):
                if row["file_id"] in rows:
                    rows[row["file_id"]]["hash_match"] |= row["hash_match"]
                else:
                    rows[row["file_id"]] = row
        return sorted(rows.values(),
                      key=lambda r: (not r["hash_match"], -r["downloads"]))

    def download(self, file_id):
        """The file's bytes, as UTF-8 SRT. Needs login() first."""
        if not self._token:
            raise OpenSubtitlesError("Not logged in to OpenSubtitles.")
        reply = self._request("POST", "/download",
                              body={"file_id": int(file_id),
                                    "sub_format": "srt"}, auth=True)
        link = reply.get("link")
        if not link:
            raise OpenSubtitlesError(reply.get("message")
                                     or "OpenSubtitles gave no download link.")
        if reply.get("remaining") is not None:
            self.remaining = reply["remaining"]
        try:
            request = urllib.request.Request(
                link, headers={"User-Agent": _user_agent()})
            with self._open(request, timeout=30) as resp:
                data = resp.read()
        except (urllib.error.URLError, OSError) as exc:
            raise OpenSubtitlesError(
                "The subtitle file did not download: %s"
                % getattr(exc, "reason", exc)) from None
        return to_srt_text(data)


def _rows(reply):
    out = []
    for item in reply.get("data") or ():
        attrs = item.get("attributes") or {}
        files = attrs.get("files") or ()
        if not files:
            continue
        out.append({
            "file_id": files[0].get("file_id"),
            "lang": (attrs.get("language") or "und").lower(),
            "release": attrs.get("release") or files[0].get("file_name") or "",
            "hash_match": bool(attrs.get("moviehash_match")),
            "downloads": int(attrs.get("download_count") or 0),
            "hearing_impaired": bool(attrs.get("hearing_impaired")),
            "fps": attrs.get("fps"),
            "uploader": (attrs.get("uploader") or {}).get("name") or "",
        })
    return [r for r in out if r["file_id"] is not None]
