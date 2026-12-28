import contextlib
import io
import json
import os
import runpy
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError


SCRIPT = Path(__file__).with_name("scrape.py").resolve()
FEED = "https://hr-nekretnine.hr/vrsta-natjecaja/prodaja-nekretnina/feed/"
LISTING = FEED.removesuffix("feed/")
OLD = {"title": "Known notice", "link": "https://hr-nekretnine.hr/natjecaji/old/",
       "published": "2026-12-01"}
NEW_LINK = "https://hr-nekretnine.hr/natjecaji/new/"
INTERSTITIAL = b"<!DOCTYPE html><html><title>One moment, please...</title></html>"
LISTING_HTML = ('<a href="' + NEW_LINK + '">Natječaj za prodaju nekretnina K-1/27 '
                'Datum objave: 1. siječnja 2027</a>').encode()
RSS = (f'<rss><channel><item><title>{OLD["title"]}</title>'
       f'<link>{OLD["link"]}</link><pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate>'
       '</item></channel></rss>').encode()


def response(data, content_type):
    result = io.BytesIO(data)
    result.headers = Message()
    result.headers["Content-Type"] = content_type
    return result


class ScrapeEntryPointTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        cwd = Path.cwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.temp.name)
        self.archive = Path("natjecaji.json")
        self.before = json.dumps([OLD], indent=2) + "\n"
        self.archive.write_text(self.before, encoding="utf-8")

    def run_script(self, replies, expected_exit=None):
        output = io.StringIO()
        with patch.dict(os.environ, {"NTFY_TOPIC": ""}), \
             patch("tempfile.gettempdir", return_value=self.temp.name), \
             patch("urllib.request.urlopen", side_effect=replies) as fetch, \
             patch("time.sleep") as sleep, contextlib.redirect_stdout(output):
            if expected_exit is None:
                runpy.run_path(str(SCRIPT), run_name="__main__")
            else:
                with self.assertRaises(SystemExit) as failure:
                    runpy.run_path(str(SCRIPT), run_name="__main__")
                self.assertEqual(expected_exit, failure.exception.code)
        self.assertTrue(all(call.kwargs == {"timeout": 30} for call in fetch.call_args_list))
        return ([call.args[0].full_url for call in fetch.call_args_list],
                [call.args[0] for call in sleep.call_args_list], output.getvalue())

    def test_interstitial_uses_official_listing_and_retries_transient_timeout(self):
        urls, delays, log = self.run_script([
            response(INTERSTITIAL, "text/html"),
            URLError(TimeoutError("timeout")),
            response(LISTING_HTML, "text/html"),
        ])
        self.assertEqual([FEED, LISTING, LISTING], urls)
        self.assertEqual([2], delays)
        self.assertIn("received an HTML page instead of RSS", log)
        self.assertNotIn("One moment, please", log)
        self.assertEqual({OLD["link"], NEW_LINK},
                         {item["link"] for item in json.loads(self.archive.read_text(encoding="utf-8"))})
        self.assertTrue(Path("commit.txt").exists())

    def test_listing_exhausts_retry_budget_without_changing_archive(self):
        urls, delays, _ = self.run_script([
            response(INTERSTITIAL, "text/html"),
            URLError(TimeoutError("timeout")), URLError(TimeoutError("timeout")),
            URLError(TimeoutError("timeout")),
        ], expected_exit=1)
        self.assertEqual([FEED, LISTING, LISTING, LISTING], urls)
        self.assertEqual([2, 4], delays)
        self.assertEqual(self.before, self.archive.read_text(encoding="utf-8"))
        self.assertFalse(Path("commit.txt").exists())

    def test_rss_success_still_uses_normal_path(self):
        urls, delays, _ = self.run_script([response(RSS, "application/rss+xml")])
        self.assertEqual([FEED], urls)
        self.assertEqual([], delays)
        self.assertEqual([OLD], json.loads(self.archive.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
