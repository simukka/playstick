"""Finding a subtitle on OpenSubtitles, and keeping it.

Three things are worth pinning here. The hash, because a wrong one finds
nothing and says nothing. The client's sentences, because a used-up daily
allowance must read as that and not as a traceback. And the one property a
download can quietly lose: that a re-prepare of the film keeps it. Without
that the preparer's wholesale replace drops the row, the orphan sweep finds the
file, and a subtitle somebody chose is gone with nothing to say so.

OpenSubtitles itself is faked at urlopen; the share, the database and the push
are real, through the pipeline test's fixture.
"""

import io
import json
import os
import sqlite3
import sys
import urllib.error
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src", "admin"))

from playstick_admin.core import (nas_store, opensubtitles, pipeline,  # noqa: E402
                                  prepared, schema, sync)
from playstick_admin.core.db import Database                            # noqa: E402
from playstick_admin.core.opensubtitles import (OpenSubtitles,          # noqa: E402
                                                OpenSubtitlesError)
from test_admin_pipeline import Fixture                                 # noqa: E402

SRT = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"


class TheHash(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def file(self, body):
        path = os.path.join(self._tmp.name, "f.mkv")
        with open(path, "wb") as fh:
            fh.write(body)
        return path

    def test_zeros_hash_to_their_size(self):
        size = 2 * opensubtitles.HASH_CHUNK
        self.assertEqual(opensubtitles.movie_hash(self.file(b"\0" * size)),
                         "%016x" % size)

    def test_words_from_both_ends_are_summed_little_endian(self):
        size = 3 * opensubtitles.HASH_CHUNK
        body = bytearray(size)
        body[0] = 1                         # first word of the head: 1
        body[-8:] = (2).to_bytes(8, "little")   # last word of the tail: 2
        body[size // 2] = 0xFF              # the middle is never read
        self.assertEqual(opensubtitles.movie_hash(self.file(bytes(body))),
                         "%016x" % (size + 3))

    def test_the_sum_wraps_at_64_bits(self):
        size = 2 * opensubtitles.HASH_CHUNK
        body = b"\xff" * 8 + b"\0" * (size - 8)
        self.assertEqual(opensubtitles.movie_hash(self.file(body)),
                         "%016x" % ((size + 2 ** 64 - 1) % 2 ** 64))

    def test_a_file_too_small_or_missing_has_none(self):
        self.assertIsNone(opensubtitles.movie_hash(self.file(b"\0" * 1000)))
        self.assertIsNone(opensubtitles.movie_hash("/nonexistent/f.mkv"))


class TheText(unittest.TestCase):
    def test_utf8_with_a_bom_and_crlf_comes_out_plain(self):
        out = opensubtitles.to_srt_text(b"\xef\xbb\xbf" + SRT.replace(b"\n", b"\r\n"))
        self.assertEqual(out, SRT)

    def test_cp1252_is_converted(self):
        out = opensubtitles.to_srt_text(SRT.replace(b"hello", b"caf\xe9"))
        self.assertIn("café".encode("utf-8"), out)

    def test_something_that_is_not_srt_is_refused(self):
        with self.assertRaises(OpenSubtitlesError):
            opensubtitles.to_srt_text(b"<html>link expired</html>")


class FakeApi:
    """urlopen, answering from a table of (method, path) -> reply."""

    def __init__(self):
        self.requests = []
        self.replies = {}

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        url = request.full_url
        if url.startswith("https://dl.example/"):
            return io.BytesIO(SRT)
        path = url.split("/api/v1", 1)[1].split("?", 1)[0]
        query = url.split("?", 1)[1] if "?" in url else ""
        reply = self.replies[(request.get_method(), path)]
        if callable(reply):
            reply = reply(query, request)
        if isinstance(reply, urllib.error.HTTPError):
            raise reply
        return io.BytesIO(json.dumps(reply).encode("utf-8"))


def subtitle(file_id, lang="en", downloads=0, hash_match=False):
    return {"attributes": {"language": lang, "download_count": downloads,
                           "moviehash_match": hash_match, "release": "R%d" % file_id,
                           "files": [{"file_id": file_id}]}}


def http_error(code, body):
    return urllib.error.HTTPError("https://api", code, "x", {},
                                  io.BytesIO(json.dumps(body).encode()))


class TheClient(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.client = OpenSubtitles("KEY", opener=self.api, interval=0)

    def test_hash_matches_come_first_then_the_most_downloaded(self):
        def answer(query, _request):
            if "moviehash=" in query:
                return {"data": [subtitle(3, hash_match=True, downloads=1)]}
            return {"data": [subtitle(1, downloads=10), subtitle(2, downloads=50),
                             subtitle(3, downloads=1)]}
        self.api.replies[("GET", "/subtitles")] = answer
        rows = self.client.search(moviehash="abc", tmdb_id=5)
        self.assertEqual([r["file_id"] for r in rows], [3, 2, 1])
        self.assertTrue(rows[0]["hash_match"])

    def test_query_parameters_are_sorted_and_lower_case(self):
        self.api.replies[("GET", "/subtitles")] = {"data": []}
        self.client.search(query="Hook", year=1991, languages="EN")
        query = self.api.requests[0].full_url.split("?", 1)[1]
        self.assertEqual(query, "languages=en&query=hook&type=movie&year=1991")

    def test_nothing_about_the_person_is_in_the_headers(self):
        self.api.replies[("GET", "/subtitles")] = {"data": []}
        self.client.search(query="Hook")
        headers = dict(self.api.requests[0].header_items())
        self.assertEqual(set(headers), {"Api-key", "User-agent", "Accept"})
        self.assertTrue(headers["User-agent"].startswith("playstick v"))

    def test_a_download_logs_in_and_counts_what_is_left(self):
        self.api.replies[("POST", "/login")] = {"token": "T"}
        self.api.replies[("POST", "/download")] = {
            "link": "https://dl.example/f.srt", "remaining": 4}
        self.client.login("user", "pw")
        self.assertEqual(self.client.download(7), SRT)
        self.assertEqual(self.client.remaining, 4)
        download = self.api.requests[1]
        self.assertEqual(download.get_header("Authorization"), "Bearer T")
        self.assertEqual(json.loads(download.data)["file_id"], 7)

    def test_a_used_up_allowance_says_so(self):
        self.api.replies[("POST", "/login")] = {"token": "T"}
        self.api.replies[("POST", "/download")] = http_error(
            406, {"message": "quota", "reset_time": "5 hours"})
        self.client.login("user", "pw")
        with self.assertRaises(OpenSubtitlesError) as caught:
            self.client.download(7)
        self.assertIn("allowance is used up", str(caught.exception))
        self.assertIn("5 hours", str(caught.exception))

    def test_no_login_details_is_a_sentence_not_a_request(self):
        with self.assertRaises(OpenSubtitlesError):
            self.client.login("", "")
        self.assertEqual(self.api.requests, [])


class SubtitleFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.item = self.offer(self.incoming, "Hook (1991)", "Hook.mkv")
        self.prepare(self.item)
        self.ident = self.item["id"]

    def add(self, file_id=99, lang="en"):
        return pipeline.add_subtitle(self.db, self.ident, self.settings, SRT,
                                     lang, file_id, client=self.stick)

    def subs(self):
        return prepared.children(self.db, self.ident)["subtitles"]


class AddingADownload(SubtitleFixture):
    def test_it_lands_on_the_share_beside_the_extracted_one(self):
        result = self.add()
        rel = ".playstick/subs/%s.en.os99.srt" % self.ident
        self.assertEqual(result["rel"], rel)
        with open(os.path.join(self.nas, rel), "rb") as fh:
            self.assertEqual(fh.read(), SRT)
        self.assertEqual([(s["lang"], s["origin"]) for s in self.subs()],
                         [("eng", "prep"), ("en", "opensubtitles")])
        # Its staging directory is gone, and it left no .part behind.
        self.assertFalse(os.path.exists(
            nas_store.staging_for(self.nas, self.ident + ".subtitle")))

    def test_the_stick_hears_of_it_by_path_and_language_only(self):
        self.add()
        sent = self.stick.films[self.ident]["subtitles"]
        self.assertEqual(sent[-1], {"rel": ".playstick/subs/%s.en.os99.srt"
                                    % self.ident, "lang": "en"})

    def test_an_asleep_stick_leaves_it_recorded_and_waiting(self):
        self.stick.up = False
        result = self.add()
        self.assertFalse(result["pushed"])
        self.assertIsNotNone(result["push_error"])
        self.assertEqual(len(self.subs()), 2)
        self.assertIsNone(prepared.get(self.db, self.ident)["pushed_at"])

    def test_a_film_not_prepared_here_is_refused(self):
        with self.assertRaises(pipeline.PrepareError):
            pipeline.add_subtitle(self.db, "0" * 16, self.settings, SRT, "en", 1)


class ADownloadOutlivesARePrepare(SubtitleFixture):
    def test_the_row_and_the_file_survive(self):
        self.add()
        self.prepare(self.item)
        self.assertEqual([(s["lang"], s["origin"]) for s in self.subs()],
                         [("eng", "prep"), ("en", "opensubtitles")])
        self.assertEqual(nas_store.orphans(self.db, self.nas), [])
        self.assertIn({"rel": ".playstick/subs/%s.en.os99.srt" % self.ident,
                       "lang": "en"}, sync.film_payload(self.db, self.ident)
                      ["subtitles"])

    def test_a_re_prepare_that_drops_its_own_track_drops_only_that(self):
        self.add()
        self.prepare(self.item, subs=False)
        self.assertEqual([s["origin"] for s in self.subs()], ["opensubtitles"])


class RemovingADownload(SubtitleFixture):
    def test_the_row_the_file_and_the_stick_lose_it(self):
        rel = self.add()["rel"]
        pipeline.remove_subtitle(self.db, self.ident, rel, self.settings,
                                 client=self.stick)
        self.assertEqual([s["origin"] for s in self.subs()], ["prep"])
        self.assertFalse(os.path.exists(os.path.join(self.nas, rel)))
        self.assertNotIn(rel, [s["rel"] for s in
                               self.stick.films[self.ident]["subtitles"]])

    def test_one_that_came_with_the_film_is_not_removed_here(self):
        rel = self.subs()[0]["rel"]
        with self.assertRaises(pipeline.PrepareError):
            pipeline.remove_subtitle(self.db, self.ident, rel, self.settings)
        self.assertTrue(os.path.exists(os.path.join(self.nas, rel)))


class WhatToAskFor(SubtitleFixture):
    def test_the_original_is_hashed_when_it_is_big_enough(self):
        with open(self.item["abs_path"], "wb") as fh:
            fh.write(b"\0" * (2 * opensubtitles.HASH_CHUNK))
        query = pipeline.subtitle_query(self.db, self.ident, self.settings)
        self.assertEqual(query["moviehash"],
                         "%016x" % (2 * opensubtitles.HASH_CHUNK))

    def test_a_missing_original_falls_back_to_the_title(self):
        os.unlink(self.item["abs_path"])
        query = pipeline.subtitle_query(self.db, self.ident, self.settings)
        self.assertIsNone(query["moviehash"])
        self.assertEqual(query["query"], "Hook")
        self.assertEqual(query["year"], 1991)


class TheMigration(unittest.TestCase):
    def test_a_version_5_library_keeps_its_subtitles_as_the_preparers(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            conn = sqlite3.connect(path)
            for step in schema.MIGRATIONS[:5]:
                conn.executescript(step)
            conn.execute("PRAGMA user_version=5")
            conn.execute("INSERT INTO prepared (item_id, media_rel, source_rel, "
                         "title, bytes_on_nas, prepared_at) "
                         "VALUES ('a', 'm', 's', 't', 0, 0)")
            conn.execute("INSERT INTO prepared_subtitle (item_id, rel, lang, pos) "
                         "VALUES ('a', 'x.srt', 'eng', 0)")
            conn.commit()
            conn.close()
            db = Database(path)
            try:
                self.assertEqual(db.migrate(), schema.SCHEMA_VERSION)
                self.assertEqual(prepared.children(db, "a")["subtitles"],
                                 [{"rel": "x.srt", "lang": "eng",
                                   "origin": "prep"}])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
