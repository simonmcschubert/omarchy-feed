import gzip
import http.client
import http.server
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
LONG = "<p>" + "A paragraph of the article that is long enough to count as full text. " * 20 + "</p>"


def rss(items, title="Example Letter"):
    entries = "".join(
        f"<item><title>{t}</title><link>{{web}}/p/{slug}</link><guid>{{web}}/p/{slug}</guid>"
        f"<pubDate>{date}</pubDate><content:encoded><![CDATA[{body}]]></content:encoded></item>"
        for t, slug, date, body in items
    )
    return (
        '<?xml version="1.0"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        f"<channel><title>{title}</title>{entries}</channel></rss>"
    )


FULL = LONG + '<img src="https://substackcdn.com/image.png">'
FIVE = [
    ("Fifth", "five", "Fri, 13 Nov 2026 10:00:00 GMT", FULL),
    ("Fourth", "four", "Thu, 12 Nov 2026 10:00:00 GMT", FULL),
    ("Third", "three", "Wed, 11 Nov 2026 10:00:00 GMT", FULL),
    ("Second", "two", "Tue, 10 Nov 2026 10:00:00 GMT", FULL),
    ("First", "one", "Mon, 09 Nov 2026 10:00:00 GMT", FULL),
]

VIDEO_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
 <title>Videos</title>
 <author><name>Some Channel</name></author>
 <entry><id>yt:video:abcdefghijk</id><yt:videoId>abcdefghijk</yt:videoId><title>A video with captions</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=abcdefghijk"/><published>2026-11-13T17:00:00+00:00</published></entry>
</feed>"""

YOUTUBE_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
 <title>Videos</title>
 <author><name>Some Channel</name></author>
 <entry><id>yt:video:aaa</id><yt:videoId>aaa</yt:videoId><title>A long video</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=aaa"/><published>2026-11-13T17:00:00+00:00</published></entry>
 <entry><id>yt:video:bbb</id><yt:videoId>bbb</yt:videoId><title>A short</title>
  <link rel="alternate" href="https://www.youtube.com/shorts/bbb"/><published>2026-11-12T17:00:00+00:00</published></entry>
</feed>"""


# YouTube's player answer about a video (fetch_transcript), shortened: its
# captions in German, English and auto-generated English; for its audio the
# player picks the English ones.
def player(captions_url, status="OK", tracks=True):
    answer = {"playabilityStatus": {"status": status, "reason": "This video is private"}}
    if tracks:
        answer["captions"] = {
            "playerCaptionsTracklistRenderer": {
                "captionTracks": [
                    {"baseUrl": captions_url + "&lang=de&fmt=srv3", "languageCode": "de", "vssId": ".de"},
                    {"baseUrl": captions_url + "&lang=en&fmt=srv3", "languageCode": "en", "vssId": ".en"},
                    {"baseUrl": captions_url + "&lang=en&kind=asr&fmt=srv3", "languageCode": "en", "kind": "asr", "vssId": "a.en"},
                ],
                "audioTracks": [{"captionTrackIndices": [0, 1, 2], "defaultCaptionTrackIndex": 1}],
                "defaultAudioTrackIndex": 0,
            }
        }
    return json.dumps(answer)


def json3(*lines):
    """Captions in YouTube's json3 format, from (seconds, text) lines."""
    events = [{"tStartMs": 0, "dDurationMs": 1000}]  # as YouTube starts them: without text
    for seconds, text in lines:
        events.append({"tStartMs": seconds * 1000, "dDurationMs": 2000, "segs": [{"utf8": text}]})
        events.append({"tStartMs": seconds * 1000 + 1500, "segs": [{"utf8": "\n"}]})
    return json.dumps({"events": events})


CAPTIONS = json3((1, "Hello and welcome."), (12, "Today: transcripts."), (35, "They come from the captions."), (50, "That is all."))

# Stands in for Claude Code. Files next to it decide what it does: answer is
# what it answers, fail makes it fail as Claude Code does when not logged in,
# slow makes it wait (and write its pid to pid). It writes its arguments to
# args, what it was given to prompt and where it ran to cwd.
FAKE_CLAUDE = """#!/bin/bash
dir=$(dirname "$0")
printf '%s\\n' "$@" > "$dir/args"
cat > "$dir/prompt"
pwd > "$dir/cwd"
if [[ -e $dir/fail ]]; then
  echo '{"type":"result","subtype":"success","is_error":true,"result":"Not logged in · Please run /login"}'
  exit 1
fi
if [[ -e $dir/slow ]]; then
  echo $$ > "$dir/pid"
  sleep 30
fi
python3 -c 'import json, sys; print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": open(sys.argv[1]).read()}))' "$dir/answer"
"""


# shutdown() waits for serve_forever's next look at it: half a second by default.
POLL = {"poll_interval": 0.01}


class Web:
    """A stand-in for the internet: path -> (status, content type, body).
    A POST gets the same answer as a GET; what it sent goes to `posted`."""

    def __init__(self):
        self.pages = {}
        self.posted = []
        web = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                web.posted.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                self.do_GET()

            def do_GET(self):
                status, content_type, body = web.pages.get(self.path, (404, "text/html", b"not found"))
                if isinstance(body, str):
                    body = body.replace("{web}", web.url).encode()
                self.send_response(status)
                if body.startswith(b"\x1f\x8b"):
                    self.send_header("Content-Encoding", "gzip")
                if status in (301, 302):
                    self.send_header("Location", body.decode())
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs=POLL, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FeedTest(unittest.TestCase):
    def setUp(self):
        server.allow_private_hosts = True
        self.addCleanup(setattr, server, "allow_private_hosts", False)
        self.web = Web()
        self.addCleanup(self.web.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.opened = []
        self.start()

    def start(self, idle=0, claude=lambda: None):
        self.server = server.FeedServer(
            0, Path(self.tmp.name) / "data", Path(self.tmp.name) / "colors.toml", idle=idle, opener=self.opened.append, claude=claude
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs=POLL, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        if self.thread.is_alive():
            self.server.shutdown()
        self.server.stopped.set()
        self.server.server_close()
        self.server.summarizer.close()
        self.server.store.close()

    def request(self, method, path, body=None, headers=None, timeout=10):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        all_headers = {"Host": f"localhost:{self.port}"}
        if method != "GET":
            all_headers["Origin"] = f"http://localhost:{self.port}"
        if body is not None:
            all_headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        all_headers.update(headers or {})
        conn.request(method, path, body=body, headers=all_headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response, data

    def api(self, method, path, body=None, status=200):
        response, data = self.request(method, path, body)
        self.assertEqual(response.status, status, data)
        return json.loads(data)

    def items(self):
        return self.api("GET", "/api/state")["items"]

    def clean_all(self, content=lambda item: f"<p>{item['title']}</p>"):
        """Stands in for the page: posts back cleaned HTML for every pending item."""
        for item in self.api("GET", "/api/pending")["items"]:
            self.api("POST", f"/api/items/{item['id']}/content", {"html": content(item), "removed": {}})

    def substack(self, items=FIVE):
        self.web.pages["/blog/"] = (200, "text/html", '<html><head><title>Letter</title><link rel="alternate" type="application/rss+xml" href="/blog/feed"></head><body>substackcdn.com</body></html>')
        self.web.pages["/blog/feed"] = (200, "application/xml", rss(items))

    # --- the page and its protections

    def test_serves_the_page_with_a_policy_that_blocks_outside_content(self):
        response, data = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        policy = response.getheader("Content-Security-Policy")
        self.assertIn("default-src 'self'", policy)
        self.assertIn("img-src 'self';", policy)
        self.assertIn(b"/app.mjs", data)

    def test_serves_the_page_as_it_was_when_it_started(self):
        # A `git pull` while Feed runs changes the files, not this server's
        # code. A newer page can need files the server does not know (as
        # app.mjs needed update.mjs), and then never gets past "Loading…".
        app = Path(self.tmp.name) / "app"
        shutil.copytree(server.APP_DIR, app)
        self.addCleanup(setattr, server, "APP_DIR", server.APP_DIR)
        server.APP_DIR = app
        self.stop()
        self.start()
        started = (app / "app.mjs").read_bytes()
        (app / "app.mjs").write_text("import './new.mjs';\n")
        response, data = self.request("GET", "/app.mjs")
        self.assertEqual(response.status, 200)
        self.assertEqual(data, started)

    def test_serves_every_font_the_stylesheet_names(self):
        css = (server.APP_DIR / "style.css").read_text()
        fonts = re.findall(r'url\("(/fonts/[^"]+)"\)', css)
        self.assertTrue(fonts)
        for path in fonts:
            response, data = self.request("GET", path)
            self.assertEqual(response.status, 200, path)
            self.assertEqual(response.getheader("Content-Type"), "font/woff2")
            self.assertEqual(data, (server.APP_DIR / path.lstrip("/")).read_bytes())

    def test_refuses_other_hosts_and_writes_from_other_sites(self):
        response, _ = self.request("GET", "/api/state", headers={"Host": "evil.example"})
        self.assertEqual(response.status, 403)
        response, _ = self.request("POST", "/api/read", {"ids": []}, headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status, 403)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/api/sync", headers={"Host": f"localhost:{self.port}"})  # no Origin
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_an_unexpected_error_gets_an_answer(self):
        # Without one, the page takes the server for stopped.
        log = io.StringIO()
        with mock.patch.object(self.server.store, "items", side_effect=sqlite3.OperationalError("database is locked")), mock.patch.object(server.sys, "stderr", log):
            response, data = self.request("GET", "/api/state")
        self.assertEqual((response.status, json.loads(data)), (500, {"error": "Something went wrong; server.log says what"}))
        self.assertIn("sqlite3.OperationalError: database is locked", log.getvalue())
        full = mock.Mock(write=mock.Mock(side_effect=OSError(28, "No space left on device")))
        with mock.patch.object(self.server.store, "items", side_effect=OSError(28, "No space left on device")), mock.patch.object(server.sys, "stderr", full):
            self.assertEqual(self.request("GET", "/api/state")[0].status, 500, "also when server.log can't be written")
        self.assertEqual(self.api("GET", "/api/ping"), {"app": "omarchy-feed"})

    def test_fetching_refuses_local_addresses_outside_tests(self):
        self.web.pages["/feed"] = (200, "application/xml", rss(FIVE))
        server.allow_private_hosts = False
        for url in (self.web.url + "/feed", f"http://localhost:{self.port}/api/ping", "http://10.0.0.1/", "ftp://example.com/", "file:///etc/passwd"):
            with self.assertRaises(server.FetchError, msg=url):
                server.fetch(url, 1000)

    def test_the_address_is_checked_when_connecting(self):
        # No separate look-up before the request: the answer the connection
        # uses is the one checked, so a host name cannot switch to a local
        # address in between.
        port = int(self.web.url.rsplit(":", 1)[1])
        real = server.socket.getaddrinfo
        lookups = []

        def local(host, *args, **kwargs):
            if host == "rebind.example":
                lookups.append(host)
                return [(server.socket.AF_INET, server.socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
            return real(host, *args, **kwargs)

        server.socket.getaddrinfo = local
        self.addCleanup(setattr, server.socket, "getaddrinfo", real)
        server.allow_private_hosts = False
        with self.assertRaisesRegex(server.FetchError, "not a public address"):
            server.fetch(f"http://rebind.example:{port}/feed", 1000)
        self.assertEqual(lookups, ["rebind.example"])

    # --- sources and sync

    def test_a_new_feed_shows_its_three_newest_items_and_later_only_new_ones(self):
        self.substack()
        result = self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})
        self.assertEqual(result["source"]["kind"], "feed")
        self.assertEqual(result["source"]["platform"], "substack")
        self.assertEqual(result["source"]["title"], "Example Letter")
        self.assertEqual([i["title"] for i in self.items()], ["Fifth", "Fourth", "Third"])
        self.assertEqual(result["pending"], 3, "full text from the feed waits for cleanup")

        self.web.pages["/blog/feed"] = (200, "application/xml", rss([("Sixth", "six", "Sat, 14 Nov 2026 10:00:00 GMT", FULL)] + FIVE))
        result = self.api("POST", "/api/sync")
        self.assertEqual(result["added"], 1)
        self.assertEqual([i["title"] for i in self.items()], ["Sixth", "Fifth", "Fourth", "Third"])

        response, _ = self.request("POST", "/api/sources", {"url": self.web.url + "/blog/feed"})
        self.assertEqual(response.status, 502, "the same feed twice is refused")

    def test_short_feed_entries_download_the_page_without_scripts_and_styles(self):
        self.web.pages["/feed"] = (200, "application/rss+xml", rss([("Teaser", "teaser", "Fri, 13 Nov 2026 10:00:00 GMT", "<p>Only a teaser</p>")]))
        self.web.pages["/p/teaser"] = (200, "text/html; charset=utf-8", '<html><head><script>x()</script><style>p{}</style></head><body><p style="color:red">Whole article</p></body></html>')
        self.api("POST", "/api/sources", {"url": self.web.url + "/feed"})
        pending = self.api("GET", "/api/pending")["items"]
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]["page"])
        raw = self.api("GET", f"/api/raw/{pending[0]['id']}")["html"]
        self.assertIn("Whole article", raw)
        self.assertNotIn("x()", raw)
        self.assertNotIn("p{}", raw)
        self.assertNotIn("color:red", raw)

    def test_an_article_that_moved_keeps_its_new_address_for_cleanup(self):
        self.web.pages["/feed"] = (200, "application/rss+xml", rss([("Moved", "moved", "Fri, 13 Nov 2026 10:00:00 GMT", "<p>Teaser</p>")]))
        self.web.pages["/p/moved"] = (301, "text/html", "/p/moved/")
        self.web.pages["/p/moved/"] = (200, "text/html", '<html><body><p>Article</p><img src="chart.png"></body></html>')
        self.api("POST", "/api/sources", {"url": self.web.url + "/feed"})
        pending = self.api("GET", "/api/pending")["items"]
        self.assertEqual(pending[0]["url"], self.web.url + "/p/moved/", "relative images resolve against this address")

    def test_article_addresses_with_non_ascii_characters(self):
        self.web.pages["/feed"] = (200, "application/rss+xml", rss([("Café", "café", "Fri, 13 Nov 2026 10:00:00 GMT", "<p>Teaser</p>")]))
        self.web.pages["/p/caf%C3%A9"] = (200, "text/html", "<html><body><p>Article</p></body></html>")
        self.api("POST", "/api/sources", {"url": self.web.url + "/feed"})
        self.assertEqual(self.api("POST", "/api/sync")["errors"], {})
        pending = self.api("GET", "/api/pending")["items"]
        self.assertIn("Article", self.api("GET", f"/api/raw/{pending[0]['id']}")["html"])

    def test_a_beehiiv_site_without_feed_uses_its_sitemap(self):
        self.web.pages["/"] = (200, "text/html", '<html><head><meta property="og:site_name" content="Letter AI"></head><body>beehiiv</body></html>')
        self.web.pages["/sitemap.xml"] = (
            200,
            "application/xml",
            '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>{web}/about</loc><lastmod>2026-11-14</lastmod></url>"
            "<url><loc>{web}/p/older-post</loc><lastmod>2026-11-12</lastmod></url>"
            "<url><loc>{web}/p/newest-post</loc><lastmod>2026-11-14</lastmod></url>"
            "</urlset>",
        )
        self.web.pages["/p/newest-post"] = (200, "text/html", '<html><head><meta property="og:title" content="The Newest Post"></head><body><p>Text</p></body></html>')
        self.web.pages["/p/older-post"] = (200, "text/html", "<html><head><title>Older &amp; wiser</title></head><body><p>Text</p></body></html>")
        result = self.api("POST", "/api/sources", {"url": self.web.url + "/"})
        self.assertEqual(result["source"]["kind"], "sitemap")
        self.assertEqual(result["source"]["title"], "Letter AI")
        self.assertEqual([i["title"] for i in self.items()], ["The Newest Post", "Older & wiser"])

    def test_no_feed_found(self):
        self.web.pages["/"] = (200, "text/html", "<html><body>Just a page</body></html>")
        response, data = self.request("POST", "/api/sources", {"url": self.web.url + "/"})
        self.assertEqual(response.status, 502)
        self.assertIn("No feed found", json.loads(data)["error"])

    def test_a_failing_source_keeps_its_items_and_shows_the_error(self):
        self.substack()
        self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})
        del self.web.pages["/blog/feed"]
        result = self.api("POST", "/api/sync")
        self.assertIn("HTTP 404", list(result["errors"].values())[0])
        state = self.api("GET", "/api/state")
        self.assertIn("HTTP 404", state["sources"][0]["error"])
        self.assertEqual(len(state["items"]), 3)

    def test_youtube_feeds_and_channel_pages(self):
        title, entries = server.parse_feed(YOUTUBE_FEED.encode(), "https://www.youtube.com/feeds/videos.xml")
        self.assertEqual(title, "Some Channel")
        self.assertEqual([(e.title, e.kind, e.url) for e in entries], [("A long video", "video", "https://www.youtube.com/watch?v=aaa")])
        page = '<html><head><link rel="canonical" href="https://www.youtube.com/channel/UCbRP3c757lWg9M-U7TyEkXA"></head><body>"channelId":"UCK_m2976Yvbx-TyDLw7n1WA"</body></html>'
        self.assertEqual(server.youtube_channel_id(page), "UCbRP3c757lWg9M-U7TyEkXA")
        self.assertTrue(server.is_youtube_video("https://www.youtube.com/watch?v=aaa"))
        self.assertFalse(server.is_youtube_video("https://www.youtube.com/@theo"))
        self.assertFalse(server.is_youtube_video("https://example.com/watch"))

    def test_atom_xhtml_content_keeps_plain_html_tags(self):
        feed = (
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>Blog</title><entry><id>1</id><title>Post</title>'
            '<link href="https://blog.example/1"/><updated>2026-11-13T10:00:00Z</updated>'
            '<content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><p>Text with <a href="https://x.example/">a link</a></p>'
            '<img src="https://blog.example/a.png"/></div></content></entry></feed>'
        )
        _, entries = server.parse_feed(feed.encode(), "https://blog.example/feed")
        self.assertEqual(entries[0].content, '<div><p>Text with <a href="https://x.example/">a link</a></p><img src="https://blog.example/a.png" /></div>')

    def test_removing_a_source_during_a_sync_waits_for_the_sync(self):
        self.substack()
        source = self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})["source"]
        started, go_on = threading.Event(), threading.Event()
        real = server.fetch_entries

        def slow(source):
            started.set()
            go_on.wait(5)
            return real(source)

        server.fetch_entries = slow
        self.addCleanup(setattr, server, "fetch_entries", real)
        results = {}
        sync = threading.Thread(target=lambda: results.setdefault("sync", self.request("POST", "/api/sync")[0].status))
        sync.start()
        self.assertTrue(started.wait(5))
        delete = threading.Thread(target=lambda: results.setdefault("delete", self.request("DELETE", f"/api/sources/{source['id']}")[0].status))
        delete.start()
        time.sleep(0.3)
        go_on.set()
        sync.join(10)
        delete.join(10)
        self.assertEqual(results, {"sync": 200, "delete": 200})
        state = self.api("GET", "/api/state")
        self.assertEqual((state["sources"], state["items"]), ([], []))

    def test_compressed_responses_are_limited_by_their_unpacked_size(self):
        self.web.pages["/small.gz"] = (200, "text/html", gzip.compress(b"<p>hello</p>"))
        self.web.pages["/bomb.gz"] = (200, "text/html", gzip.compress(b"0" * 5_000_000))
        self.assertEqual(server.fetch(self.web.url + "/small.gz", 1000)[2], b"<p>hello</p>")
        with self.assertRaisesRegex(server.FetchError, "Too large"):
            server.fetch(self.web.url + "/bomb.gz", 1_000_000)

    def test_item_numbers_are_not_reused_after_a_source_is_removed(self):
        # Image addresses contain the item number and may be cached.
        self.substack()
        source = self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})["source"]
        before = max(i["id"] for i in self.items())
        self.api("DELETE", f"/api/sources/{source['id']}")
        self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})
        self.assertGreater(min(i["id"] for i in self.items()), before)

    # --- articles

    def test_saved_articles_keep_only_local_copies_of_their_images(self):
        self.substack()
        self.web.pages["/a.png"] = (200, "image/png", PNG)
        self.web.pages["/fake.png"] = (200, "image/png", b"<svg onload=alert(1)>")
        self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})
        content = (
            f'<p>Text</p><img src="{self.web.url}/a.png" alt="A &quot;chart&quot;">'
            f'<img src="{self.web.url}/missing.png"><img src="{self.web.url}/fake.png"><img src="data:image/png;base64,AA">'
        )
        self.clean_all(lambda item: content)
        item = self.items()[0]
        saved = self.api("GET", f"/api/items/{item['id']}")
        self.assertEqual(saved["state"], "ready")
        self.assertEqual(saved["content"], f'<p>Text</p><img src="/img/{item["id"]}/0.png" alt="A &quot;chart&quot;" loading="lazy">')
        response, data = self.request("GET", f"/img/{item['id']}/0.png")
        self.assertEqual((response.status, response.getheader("Content-Type"), data), (200, "image/png", PNG))
        self.assertEqual(self.api("GET", "/api/pending")["items"], [])

    def test_removing_a_source_while_its_article_is_saved(self):
        # The page saves articles after a sync; the source can go meanwhile.
        self.substack()
        self.web.pages["/a.png"] = (200, "image/png", PNG)
        source = self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})["source"]
        item = self.api("GET", "/api/pending")["items"][0]
        real = server.fetch

        def remove_first(url, *args, **kwargs):
            if url.endswith("/a.png"):
                self.api("DELETE", f"/api/sources/{source['id']}")
            return real(url, *args, **kwargs)

        server.fetch = remove_first
        self.addCleanup(setattr, server, "fetch", real)
        response, data = self.request("POST", f"/api/items/{item['id']}/content", {"html": f'<p>Text</p><img src="{self.web.url}/a.png">', "removed": {}})
        self.assertEqual((response.status, json.loads(data)), (404, {"error": "Nothing to clean up"}))
        self.assertFalse(any(self.server.store.images.iterdir()), "no images of a removed article")

    def test_a_cleanup_error_marks_the_article_failed(self):
        self.substack()
        self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})
        item = self.api("GET", "/api/pending")["items"][0]
        self.api("POST", f"/api/items/{item['id']}/content", {"error": "No article text found"})
        saved = self.api("GET", f"/api/items/{item['id']}")
        self.assertEqual((saved["state"], saved["error"]), ("failed", "No article text found"))

    def test_read_unread_and_mark_all(self):
        self.substack()
        self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})
        first, second, third = self.items()
        self.api("POST", f"/api/items/{first['id']}/read", {"read": True})
        self.assertIsNotNone(self.items()[0]["read_at"])
        self.api("POST", f"/api/items/{first['id']}/read", {"read": False})
        self.assertIsNone(self.items()[0]["read_at"])
        self.api("POST", "/api/read", {"ids": [second["id"], third["id"]]})
        self.assertEqual([i["read_at"] is not None for i in self.items()], [False, True, True])

    def test_old_read_items_are_deleted_with_their_images_and_not_added_again(self):
        self.substack()
        self.web.pages["/a.png"] = (200, "image/png", PNG)
        self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})
        self.clean_all(lambda item: f'<p>Text</p><img src="{self.web.url}/a.png">')
        item = self.items()[0]
        images = self.server.store.images / str(item["id"])
        self.assertTrue(images.exists())
        self.api("POST", f"/api/items/{item['id']}/read", {"read": True})
        later = server.now() + 31 * 86400
        with mock.patch.object(server, "now", lambda: later):
            self.api("POST", "/api/sync")
        self.assertNotIn(item["id"], [i["id"] for i in self.items()])
        self.assertFalse(images.exists())
        self.assertEqual(self.api("POST", "/api/sync")["added"], 0)

    def test_removing_a_source_removes_its_items_and_images(self):
        self.substack()
        self.web.pages["/a.png"] = (200, "image/png", PNG)
        source = self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})["source"]
        self.clean_all(lambda item: f'<img src="{self.web.url}/a.png"><p>Text</p>')
        self.assertTrue(any(self.server.store.images.iterdir()))
        self.api("DELETE", f"/api/sources/{source['id']}")
        state = self.api("GET", "/api/state")
        self.assertEqual((state["sources"], state["items"]), ([], []))
        self.assertFalse(any(self.server.store.images.iterdir()))

    def test_opens_only_web_and_email_addresses(self):
        self.api("POST", "/api/open", {"url": "https://www.youtube.com/watch?v=aaa"})
        self.api("POST", "/api/open", {"url": "mailto:team@example.com"})
        self.assertEqual(self.opened, ["https://www.youtube.com/watch?v=aaa", "mailto:team@example.com"])
        for url in ("javascript:alert(1)", "file:///etc/passwd", "https://x.example/ --flag", "mailto:a@b.example --flag"):
            self.api("POST", "/api/open", {"url": url}, status=400)
        self.assertEqual(len(self.opened), 2)

    def test_x_links_open_in_the_x_app(self):
        def opened(url):
            launched = []
            where = server.LinkOpener(None, launch=launched.append, which=lambda name: None).open(url)
            return launched[0], where

        for url in ("https://x.com/someone/status/123", "https://www.x.com/someone", "https://twitter.com/someone/status/123"):
            self.assertEqual(opened(url), (["omarchy-launch-webapp", url], "X"))
        for url in ("https://x.com.example/someone", "https://notx.com/", "https://help.x.com/en"):
            self.assertEqual(opened(url)[1], "the browser", url)
        self.assertEqual(opened("https://www.youtube.com/watch?v=aaa"), (["omarchy-launch-webapp", "https://www.youtube.com/watch?v=aaa"], "YouTube"))
        self.assertEqual(opened("mailto:team@example.com"), (["xdg-open", "mailto:team@example.com"], "the mail app"))

    # --- running only while the window is open

    def test_stops_soon_after_the_window_says_goodbye(self):
        self.stop()
        bye = server.BYE_SECONDS
        server.BYE_SECONDS = 0.2
        self.addCleanup(setattr, server, "BYE_SECONDS", bye)
        self.start(idle=60)
        threading.Thread(target=self.server.watch, daemon=True).start()
        self.api("POST", "/api/bye")
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def test_setup_stops_the_server_at_once_even_with_a_window_open(self):
        self.stop()
        self.start(idle=60)
        threading.Thread(target=self.server.watch, daemon=True).start()
        self.api("POST", "/api/stop")
        try:
            # The open window's heartbeat. A stopped server leaves it waiting.
            self.request("GET", "/api/ping", timeout=0.5)
        except OSError:
            pass
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def test_stops_when_no_window_asks_anything(self):
        self.stop()
        self.start(idle=1)
        threading.Thread(target=self.server.watch, daemon=True).start()
        self.api("GET", "/api/ping")
        self.thread.join(6)
        self.assertFalse(self.thread.is_alive())

    def test_theme_colors_come_from_omarchy(self):
        (Path(self.tmp.name) / "colors.toml").write_text('background = "#ffffff"\naccent = "#123456"\n')
        response, data = self.request("GET", "/theme.css")
        css = data.decode()
        self.assertIn("--accent: #123456;", css)
        self.assertIn("color-scheme: light;", css)
        self.assertIn("--text-weight: 400;", css)

    def test_dark_themes_set_text_a_little_lighter(self):
        response, data = self.request("GET", "/theme.css")  # no theme file: Tokyo Night
        css = data.decode()
        self.assertIn("color-scheme: dark;", css)
        self.assertIn("--text-weight: 370;", css)

    def test_the_reader_style_is_editorial_until_settings_change_it(self):
        self.assertEqual(self.api("GET", "/api/state")["readerStyle"], "editorial")
        self.api("POST", "/api/settings", {"readerStyle": "book"})
        self.assertEqual(self.api("GET", "/api/state")["readerStyle"], "book")
        self.stop()
        self.start()
        self.assertEqual(self.api("GET", "/api/state")["readerStyle"], "book")

    def test_only_known_reader_styles_are_kept(self):
        for value in ("comic", None, 3):
            error = self.api("POST", "/api/settings", {"readerStyle": value}, status=400)["error"]
            self.assertIn("editorial, modern, book, system", error)
        self.assertEqual(self.api("GET", "/api/state")["readerStyle"], "editorial")

    # --- videos: transcripts and summaries

    def youtube(self, player_answer=None, captions=CAPTIONS):
        """A YouTube channel with one video; YouTube's player and captions
        are served here."""
        patcher = mock.patch.object(server, "YOUTUBE_PLAYER", self.web.url + "/youtubei/v1/player?prettyPrint=false")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.web.pages["/videos.xml"] = (200, "application/atom+xml", VIDEO_FEED)
        self.web.pages["/youtubei/v1/player?prettyPrint=false"] = (200, "application/json", player_answer or player("{web}/api/timedtext?v=abcdefghijk"))
        self.web.pages["/api/timedtext?v=abcdefghijk&lang=en&fmt=json3"] = (200, "application/json", captions)
        channel = "https://www.youtube.com/channel/UCbRP3c757lWg9M-U7TyEkXA"
        self.server.store.add_source(server.NewSource("youtube", "youtube", "youtube.com", "Some Channel", channel, self.web.url + "/videos.xml"))

    def claude(self, answer="A summary, from [0:12] on."):
        """Starts the server again with a stand-in for Claude Code; returns
        the directory of its files."""
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "claude").write_text(FAKE_CLAUDE)
        (bin_dir / "claude").chmod(0o755)
        (bin_dir / "answer").write_text(answer)
        self.stop()
        self.start(claude=lambda: str(bin_dir / "claude"))
        return bin_dir

    def video(self):
        return self.api("GET", f"/api/items/{self.items()[0]['id']}")

    def summarized(self):
        """The state once the summaries asked for are made, or have failed."""
        for _ in range(200):
            state = self.api("GET", "/api/state")
            if not state["summaries"]["running"]:
                return state
            time.sleep(0.05)
        self.fail("the summaries did not finish")

    def test_a_video_gets_its_transcript_during_a_sync(self):
        self.youtube()
        self.api("POST", "/api/sync")
        video = self.video()
        self.assertEqual((video["kind"], video["title"]), ("video", "A video with captions"))
        self.assertEqual(
            video["transcript"],
            {
                "language": "en",
                "auto": False,
                "paragraphs": [[1, "Hello and welcome. Today: transcripts. They come from the captions."], [50, "That is all."]],
            },
        )
        self.assertEqual((video["summary"], video["summary_state"]), (None, None))
        asked = json.loads(self.web.posted[0][1])
        self.assertEqual((asked["videoId"], asked["context"]["client"]["clientName"]), ("abcdefghijk", "ANDROID"))
        self.api("POST", "/api/sync")
        self.assertEqual(len(self.web.posted), 1)
        summaries = self.api("GET", "/api/state")["summaries"]
        self.assertEqual((summaries["on"], summaries["claude"], summaries["waiting"]), (False, False, 0))

    def test_captions_that_are_not_there_yet_are_tried_again_for_two_days(self):
        self.youtube(player_answer=player("", tracks=False))
        self.api("POST", "/api/sync")
        video = self.video()
        self.assertEqual((video["transcript"], video["transcript_error"]), (None, "No captions (yet)"))
        self.api("POST", "/api/sync")
        self.assertEqual(len(self.web.posted), 2)
        later = server.now() + 3 * 86400
        with mock.patch.object(server, "now", lambda: later):
            self.api("POST", "/api/sync")
        self.assertEqual(len(self.web.posted), 2)

    def test_why_a_video_has_no_transcript(self):
        self.youtube()
        url = "https://www.youtube.com/watch?v=abcdefghijk"
        answers = [
            (player("", status="LOGIN_REQUIRED"), CAPTIONS, "YouTube says: This video is private"),
            ("<html>Not JSON</html>", CAPTIONS, "YouTube's answer about the video could not be read"),
            (None, json3(), "The captions are empty"),
            (None, "Not JSON", "The captions could not be read"),
        ]
        for answer, captions, error in answers:
            self.web.pages["/youtubei/v1/player?prettyPrint=false"] = (200, "application/json", answer or player("{web}/api/timedtext?v=abcdefghijk"))
            self.web.pages["/api/timedtext?v=abcdefghijk&lang=en&fmt=json3"] = (200, "application/json", captions)
            with self.assertRaises(server.FetchError) as caught:
                server.fetch_transcript(url)
            self.assertEqual(str(caught.exception), error)
        with self.assertRaises(server.FetchError):
            server.fetch_transcript("https://example.com/watch?v=abcdefghijk")

    def test_summaries_of_new_videos_once_they_are_on(self):
        files = self.claude()
        self.youtube()
        self.api("POST", "/api/sync")
        self.summarized()
        self.assertFalse((files / "args").exists())
        self.api("POST", "/api/settings", {"summaries": True})
        state = self.summarized()
        self.assertEqual((state["summaries"]["on"], state["summaries"]["claude"], state["summaries"]["error"]), (True, True, ""))
        video = self.video()
        self.assertEqual((video["summary"], video["summary_template"], video["summary_state"]), ("A summary, from [0:12] on.", "Briefing", "ready"))
        prompt = (files / "prompt").read_text()
        self.assertIn('"A video with captions" by Some Channel, published 2026-11-13, from its captions (by the creator, language en)', prompt)
        self.assertIn("[0:01] Hello and welcome. Today: transcripts. They come from the captions.\n[0:50] That is all.", prompt)
        self.assertIn(f"<instructions>\n{server.TEMPLATES[0][1]}\n</instructions>", prompt)
        args = (files / "args").read_text().split("\n")[:-1]
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--model") + 1], server.SUMMARY_MODEL)
        self.assertIn("--strict-mcp-config", args)
        self.assertIn("--no-session-persistence", args)
        self.assertFalse(Path((files / "cwd").read_text().strip()).exists())  # an empty directory, removed after
        (files / "args").unlink()
        self.api("POST", "/api/sync")
        self.summarized()
        self.assertFalse((files / "args").exists())

    def test_the_reader_asks_for_a_summary_with_any_template(self):
        files = self.claude("Worth it.")
        self.youtube()
        self.api("POST", "/api/sync")
        video = self.items()[0]
        self.api("POST", f"/api/items/{video['id']}/read", {"read": True})
        templates = {t["name"]: t["id"] for t in self.api("GET", "/api/state")["templates"]}
        self.api("POST", f"/api/items/{video['id']}/summarize", {"template": templates["Worth watching?"]})
        self.summarized()
        video = self.video()
        self.assertEqual((video["summary"], video["summary_template"], video["summary_state"]), ("Worth it.", "Worth watching?", "ready"))
        self.assertIn(dict(server.TEMPLATES)["Worth watching?"], (files / "prompt").read_text())
        self.api("POST", f"/api/items/{video['id']}/summarize", {"template": 999}, status=400)
        self.substack()
        self.api("POST", "/api/sources", {"url": self.web.url + "/blog/"})
        article = next(i for i in self.items() if i["kind"] == "article")
        self.api("POST", f"/api/items/{article['id']}/summarize", {}, status=404)
        self.stop()
        self.start()
        error = self.api("POST", f"/api/items/{video['id']}/summarize", {}, status=409)["error"]
        self.assertIn("Claude Code", error)

    def test_a_failed_summary_says_why_and_ends_after_three_tries(self):
        files = self.claude()
        (files / "fail").touch()
        self.youtube()
        self.api("POST", "/api/sync")
        self.api("POST", "/api/settings", {"summaries": True})
        state = self.summarized()
        self.assertEqual(state["summaries"]["error"], "Claude Code: Not logged in · Please run /login")
        video = self.video()
        self.assertEqual((video["summary_state"], video["summary_error"]), ("waiting", "Claude Code: Not logged in · Please run /login"))
        for _ in range(server.MAX_ATTEMPTS - 1):
            self.api("POST", "/api/sync")
            self.summarized()
        self.assertEqual(self.video()["summary_state"], "failed")
        self.assertEqual(self.summarized()["summaries"]["waiting"], 0)
        (files / "fail").unlink()
        self.api("POST", f"/api/items/{video['id']}/summarize", {})
        state = self.summarized()
        self.assertEqual((self.video()["summary_state"], state["summaries"]["error"]), ("ready", ""))
        # Asked for again and failing as often: the failure shows, above the summary before.
        (files / "fail").touch()
        self.api("POST", f"/api/items/{video['id']}/summarize", {})
        self.summarized()
        for _ in range(server.MAX_ATTEMPTS - 1):
            self.api("POST", "/api/sync")
            self.summarized()
        video = self.video()
        self.assertEqual((video["summary_state"], video["summary"]), ("failed", "A summary, from [0:12] on."))

    def test_stopping_the_server_stops_a_summary_without_counting_it(self):
        files = self.claude()
        (files / "slow").touch()
        self.youtube()
        self.api("POST", "/api/sync")
        self.api("POST", "/api/settings", {"summaries": True})
        for _ in range(200):
            if (files / "pid").exists() and (files / "pid").read_text().strip():
                break
            time.sleep(0.05)
        pid = int((files / "pid").read_text())
        self.assertEqual(self.api("GET", "/api/state")["summaries"]["working"], self.items()[0]["id"])
        self.stop()
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("Claude Code still runs")
        self.start()
        video = self.video()
        self.assertEqual((video["summary_state"], video["summary_error"]), ("waiting", None))

    def test_templates_can_be_added_changed_and_removed(self):
        state = self.api("GET", "/api/state")
        names = {t["name"]: t["id"] for t in state["templates"]}
        self.assertEqual(list(names), ["Briefing", "Key points", "Worth watching?"])
        self.assertEqual(state["summaries"]["template"], names["Briefing"])
        short = self.api("POST", "/api/templates", {"name": " Short ", "prompt": "One sentence."})["template"]
        self.assertEqual((short["name"], short["prompt"]), ("Short", "One sentence."))
        self.api("POST", f"/api/templates/{short['id']}", {"name": "Brief", "prompt": "Two sentences."})
        self.api("POST", "/api/settings", {"summaryTemplate": short["id"]})
        state = self.api("GET", "/api/state")
        self.assertEqual([t["name"] for t in state["templates"]], ["Brief", "Briefing", "Key points", "Worth watching?"])
        self.assertEqual(state["summaries"]["template"], short["id"])
        self.api("DELETE", f"/api/templates/{short['id']}")
        again = self.api("POST", "/api/templates", {"name": "Short", "prompt": "One sentence."})["template"]
        self.assertNotEqual(again["id"], short["id"])  # so it does not become the default removed
        self.assertEqual(self.api("GET", "/api/state")["summaries"]["template"], names["Briefing"])
        self.api("DELETE", f"/api/templates/{again['id']}")
        self.api("DELETE", f"/api/templates/{names['Briefing']}")
        self.assertEqual(self.api("GET", "/api/state")["summaries"]["template"], names["Key points"])  # the first left
        del names["Briefing"]
        for body in ({"name": "", "prompt": "x"}, {"name": "x"}, {"name": "x" * 101, "prompt": "x"}, {"name": "x", "prompt": 3}):
            self.api("POST", "/api/templates", body, status=400)
        self.api("POST", "/api/templates/999", {"name": "x", "prompt": "y"}, status=404)
        self.api("DELETE", "/api/templates/999", status=404)
        for body in ({}, {"summaryTemplate": 999}, {"summaryTemplate": True}, {"summaries": "yes"}):
            self.api("POST", "/api/settings", body, status=400)
        for template_id in names.values():
            self.api("DELETE", f"/api/templates/{template_id}")
        self.stop()
        self.start()
        state = self.api("GET", "/api/state")
        self.assertEqual((state["templates"], state["summaries"]["template"]), ([], None))

    def test_old_read_videos_are_deleted_with_their_transcript(self):
        self.youtube()
        self.api("POST", "/api/sync")
        video = self.items()[0]
        self.assertEqual(len(self.server.store._query("SELECT * FROM videos")), 1)
        self.api("POST", f"/api/items/{video['id']}/read", {"read": True})
        later = server.now() + 31 * 86400
        with mock.patch.object(server, "now", lambda: later):
            self.api("POST", "/api/sync")
        self.assertEqual((self.items(), self.server.store._query("SELECT * FROM videos")), ([], []))

    def test_removing_a_source_removes_its_videos(self):
        self.youtube()
        self.api("POST", "/api/sync")
        self.api("DELETE", f"/api/sources/{self.items()[0]['source_id']}")
        self.assertEqual(self.server.store._query("SELECT * FROM videos"), [])


# Stands in for the update script. Files next to it decide what it does:
# check.out is what check prints; channel holds the channel; check.fail,
# download.fail, install.fail and channel.fail make those fail the way the
# script does. It logs its calls to calls, and install writes where its
# output goes and its session to install.env.
FAKE_UPDATE = """#!/bin/bash
dir=$(dirname "$0")
echo "$*" >> "$dir/calls"
case $1 in
  version) echo 0.1.0 ;;
  check)
    [[ ! -e $dir/check.fail ]] || { echo "fatal: unable to access origin" >&2; echo "update: can't reach origin" >&2; exit 1; }
    cat "$dir/check.out" ;;
  download)
    [[ ! -e $dir/download.fail ]] || { echo "update: can't download Feed $2" >&2; exit 1; }
    echo "downloaded $2" > "$dir/check.out" ;;
  install)
    echo "$(readlink /proc/$$/fd/1) $(readlink /proc/$$/fd/2) $(ps -o sid= -p $$)" > "$dir/install.env"
    [[ ! -e $dir/install.fail ]] || { echo "fatal: git said" >&2; echo "update: can't update to $2: /app has local changes" >&2; exit 1; }
    echo current > "$dir/check.out"
    echo "Feed $2 is installed." ;;
  channel)
    if [[ -n $2 ]]; then
      [[ ! -e $dir/channel.fail ]] || { echo "update: /app is not a git checkout, so there is nothing to update from" >&2; exit 1; }
      echo "$2" > "$dir/channel"
    else
      cat "$dir/channel" 2>/dev/null || echo stable
    fi ;;
esac
"""


class StoreTest(unittest.TestCase):
    """The way of an article through the store, without HTTP."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = server.Store(Path(tmp.name))
        self.addCleanup(self.store.close)
        new = server.NewSource("feed", None, "example.com", "Example", "https://example.com/", "https://example.com/feed")
        self.source_id = self.store.add_source(new)

    def article(self, content=None):
        self.store.add_entries(self.source_id, [server.Entry("one", "One", "https://example.com/one", None, content=content)])
        return self.store.items()[0]["id"]

    def test_an_article_is_downloaded_cleaned_and_saved_with_its_images(self):
        item_id = self.article()
        self.assertEqual(self.store.pages_to_fetch(), [{"id": item_id, "url": "https://example.com/one", "source_kind": "feed"}])
        self.store.page_fetched(item_id, "https://example.com/one/", "<p>Page</p>")
        self.assertEqual(self.store.pages_to_fetch(), [])
        self.assertEqual([(i["url"], i["page"]) for i in self.store.pending()], [("https://example.com/one/", True)])
        self.assertEqual(self.store.raw(item_id), "<p>Page</p>")
        self.assertTrue(self.store.save_article(item_id, "<p>Clean</p>", {"ad": 1}, {"0.png": PNG}))
        item = self.store.item(item_id)
        self.assertEqual((item["state"], item["content"], item["removed"]), ("ready", "<p>Clean</p>", '{"ad": 1}'))
        self.assertEqual((self.store.images / str(item_id) / "0.png").read_bytes(), PNG)
        self.assertEqual((self.store.raw(item_id), self.store.pending()), (None, []))

    def test_a_page_that_cannot_be_downloaded_three_times_fails(self):
        item_id = self.article()
        for _ in range(server.MAX_ATTEMPTS):
            self.assertEqual(len(self.store.pages_to_fetch()), 1)
            self.store.page_failed(item_id, "HTTP 500")
        self.assertEqual(self.store.pages_to_fetch(), [])
        self.assertEqual((self.store.item(item_id)["state"], self.store.item(item_id)["error"]), ("failed", "HTTP 500"))

    def test_the_captions_and_paragraphs_of_a_transcript(self):
        en, de, asr = {"languageCode": "en"}, {"languageCode": "de"}, {"languageCode": "en", "kind": "asr"}

        def answer(tracks, audio=None):
            captions = {"captionTracks": tracks}
            if audio is not None:
                captions |= {"audioTracks": [{"defaultCaptionTrackIndex": audio}], "defaultAudioTrackIndex": 0}
            return {"captions": {"playerCaptionsTracklistRenderer": captions}}

        self.assertIs(server.caption_track(answer([de, en, asr], audio=1)), en)
        self.assertIs(server.caption_track(answer([de, asr])), asr)
        self.assertIs(server.caption_track(answer([de, en], audio=7)), de)
        self.assertIsNone(server.caption_track({"playabilityStatus": {"status": "OK"}}))
        self.assertIsNone(server.caption_track(answer([])))
        # Without full stops, a paragraph ends after twice PARAGRAPH_SECONDS.
        events = json.loads(json3(*((s, "and so on") for s in range(0, 150, 10))))["events"]
        self.assertEqual([start for start, _ in server.paragraphs(events)], [0, 70, 140])
        self.assertEqual(server.video_id("https://www.youtube.com/watch?v=abcdefghijk&t=10s"), "abcdefghijk")
        self.assertEqual(server.video_id("https://youtu.be/abcdefghijk"), "abcdefghijk")
        self.assertIsNone(server.video_id("https://www.youtube.com/@channel"))
        self.assertEqual((server.clock(245), server.clock(3750)), ("4:05", "1:02:30"))

    def test_nothing_is_saved_for_a_removed_source(self):
        item_id = self.article(content=LONG)
        self.store.delete_source(self.source_id)
        self.assertFalse(self.store.save_article(item_id, "<p>Clean</p>", {}, {"0.png": PNG}))
        self.assertFalse(self.store.cleanup_failed(item_id, "No article text found"))
        self.assertEqual((self.store.items(), list(self.store.images.iterdir())), ([], []))


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.script = self.dir / "update"
        self.script.write_text(FAKE_UPDATE)
        self.script.chmod(0o755)
        self.log = self.dir / "update.log"
        self.offer("current")
        self.updater = server.Updater(self.script, self.log)
        self.server = server.FeedServer(0, self.dir / "data", self.dir / "colors.toml", idle=0, updater=self.updater)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs=POLL, daemon=True).start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.store.close()

    def offer(self, line):
        (self.dir / "check.out").write_text(line + "\n")

    def calls(self):
        path = self.dir / "calls"
        return path.read_text().split("\n")[:-1] if path.exists() else []

    def request(self, method, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        all_headers = {"Host": f"localhost:{self.port}", "Origin": f"http://localhost:{self.port}"}
        if body is not None:
            all_headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        all_headers.update(headers or {})
        conn.request(method, "/api/update", body=body, headers=all_headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, json.loads(data)

    def act(self, action, **fields):
        status, body = self.request("POST", {"action": action, **fields})
        self.assertEqual(status, 200, body)
        return body

    def settled(self):
        """The state once the install has finished."""
        for _ in range(100):
            body = self.request("GET")[1]
            if body["status"] != "installing":
                return body
            time.sleep(0.05)
        self.fail("the install did not finish")

    def test_reports_the_installed_release(self):
        status, body = self.request("GET")
        self.assertEqual(status, 200)
        self.assertEqual(body["installed"], "0.1.0")
        self.assertEqual(body["channel"], "stable")
        self.assertEqual((body["status"], body["version"], body["checking"]), ("", "", False))
        self.assertRegex(body["boot"], r"^[0-9a-f]{16}$")
        self.assertEqual(self.calls(), ["version", "channel"], "no check before the timer or the button asks")

    def test_check_download_and_install(self):
        body = self.act("check")
        self.assertEqual((body["status"], body["checkError"]), ("", ""), "up to date")

        self.offer("available 0.2.0")
        body = self.act("check")
        self.assertEqual((body["status"], body["version"], body["checkError"]), ("available", "0.2.0", ""))

        body = self.act("download")
        self.assertEqual((body["status"], body["version"]), ("downloaded", "0.2.0"))

        body = self.act("install")
        self.assertEqual(body["status"], "installing")
        # Still here after a successful install: the script stopped no server
        # here. It checks again.
        self.assertEqual(self.settled()["status"], "")
        self.assertEqual(self.calls(), ["version", "channel", "channel", "check", "channel", "check", "download 0.2.0", "install 0.2.0", "channel", "check"])

    def test_the_install_runs_in_a_session_of_its_own_and_writes_to_its_log(self):
        # It stops this server, so it must not end with it: not in its
        # session, and not writing to a pipe that this server reads.
        self.offer("downloaded 0.2.0")
        self.act("check")
        self.act("install")
        self.settled()
        stdout, stderr, session = (self.dir / "install.env").read_text().split()
        self.assertEqual((stdout, stderr), (str(self.log), str(self.log)))
        self.assertNotEqual(int(session), os.getsid(0))
        self.assertEqual(self.log.read_text(), "Feed 0.2.0 is installed.\n")

    def test_install_and_download_only_in_turn(self):
        self.offer("available 0.2.0")
        self.act("check")
        self.assertEqual(self.act("install")["status"], "available", "not downloaded yet")
        self.act("download")
        self.assertEqual(self.act("download")["status"], "downloaded")
        self.assertNotIn("install 0.2.0", self.calls())
        self.assertEqual(self.calls().count("download 0.2.0"), 1)

    def test_a_failed_check_says_why_and_keeps_the_release(self):
        self.offer("available 0.2.0")
        self.act("check")
        (self.dir / "check.fail").touch()
        body = self.act("check")
        self.assertEqual(body["checkError"], "can't reach origin")
        self.assertEqual((body["status"], body["version"]), ("available", "0.2.0"))
        self.assertEqual(self.updater.check(), "can't reach origin", "the timer's check too")
        self.assertEqual(self.request("GET")[1]["status"], "available")

    def test_a_failed_download_says_why_until_clicked(self):
        self.offer("available 0.2.0")
        self.act("check")
        (self.dir / "download.fail").touch()
        body = self.act("download")
        self.assertEqual((body["status"], body["error"]), ("failed", "can't download Feed 0.2.0"))
        self.updater.check()
        self.assertEqual(self.request("GET")[1]["status"], "failed", "the timer leaves it on show")

        # Clicking it downloads again.
        (self.dir / "download.fail").unlink()
        body = self.act("download")
        self.assertEqual((body["status"], body["error"]), ("downloaded", ""))

    def test_a_failed_install_says_why_from_its_log(self):
        self.offer("available 0.2.0")
        self.act("check")
        self.act("download")
        (self.dir / "install.fail").touch()
        self.act("install")
        body = self.settled()
        self.assertEqual((body["status"], body["version"]), ("failed", "0.2.0"))
        self.assertEqual(body["error"], "can't update to 0.2.0: /app has local changes")

    def test_an_install_that_cannot_start_says_why(self):
        self.updater.log = self.dir / "missing" / "update.log"
        self.offer("downloaded 0.2.0")
        self.act("check")
        self.act("install")
        body = self.settled()
        self.assertEqual((body["status"], body["error"]), ("failed", "can't start the update: No such file or directory"))
        self.assertNotIn("install 0.2.0", self.calls())

    def test_refuses_other_origins_and_anything_but_json(self):
        status, _ = self.request("POST", {"action": "check"}, {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        status, _ = self.request("POST", {"action": "check"}, {"Content-Type": "text/plain"})
        self.assertEqual(status, 400)
        for body in [{"action": "reboot"}, {"action": "channel"}, {"action": "channel", "channel": "beta"}]:
            status, _ = self.request("POST", body)
            self.assertEqual(status, 400, body)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/api/update", body=b"null", headers={"Host": f"localhost:{self.port}", "Origin": f"http://localhost:{self.port}", "Content-Type": "application/json"})
        self.assertEqual(conn.getresponse().status, 400, "JSON null is JSON, and still no request")
        conn.close()
        self.assertEqual(self.calls(), ["version", "channel"])

    def test_switching_the_channel_checks_it(self):
        self.offer("available 0.2.0")
        self.act("check")
        preview = "1a2b3c4d" * 5
        self.offer(f"available {preview}")
        body = self.act("channel", channel="preview")
        self.assertEqual((body["channel"], body["status"], body["version"], body["checkError"]), ("preview", "available", preview, ""))
        self.assertEqual(self.calls()[-3:], ["channel preview", "channel", "check"])
        self.assertEqual(self.request("GET")[1]["channel"], "preview")

        # The next server, when Feed opens again, reads it back.
        self.assertEqual(server.Updater(self.script, self.log).channel, "preview")

    def test_a_check_reads_a_channel_changed_in_a_terminal(self):
        (self.dir / "channel").write_text("preview\n")  # update channel preview
        self.offer("")
        self.assertEqual(self.act("check")["channel"], "preview")

    def test_switching_the_channel_forgets_what_the_other_one_found(self):
        self.offer("available 0.2.0")
        self.act("check")
        (self.dir / "check.fail").touch()
        body = self.act("channel", channel="preview")
        self.assertEqual(body["checkError"], "can't reach origin")
        self.assertEqual((body["channel"], body["status"], body["version"]), ("preview", "", ""))

    def test_switching_the_channel_clears_a_failed_update(self):
        self.offer("available 0.2.0")
        self.act("check")
        (self.dir / "download.fail").touch()
        self.assertEqual(self.act("download")["status"], "failed")
        self.offer("current")
        body = self.act("channel", channel="preview")
        self.assertEqual((body["status"], body["error"], body["checkError"]), ("", "", ""))

    def test_the_channel_stays_while_feed_updates(self):
        with self.updater.lock:
            self.updater.status = "installing"
        status, body = self.request("POST", {"action": "channel", "channel": "preview"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "can't change the channel while Feed updates; try again when it is done")
        self.assertEqual(self.request("GET")[1]["channel"], "stable")
        self.assertNotIn("channel preview", self.calls())

    def test_a_failed_channel_change_says_why(self):
        (self.dir / "channel.fail").touch()
        status, body = self.request("POST", {"action": "channel", "channel": "preview"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "/app is not a git checkout, so there is nothing to update from")
        self.assertEqual(self.request("GET")[1]["channel"], "stable")

    def test_no_updates_without_an_updater(self):
        plain = server.FeedServer(0, self.dir / "data2", self.dir / "colors.toml", idle=0)
        self.addCleanup(plain.store.close)
        self.addCleanup(plain.server_close)
        self.addCleanup(plain.shutdown)
        threading.Thread(target=plain.serve_forever, kwargs=POLL, daemon=True).start()
        self.port = plain.server_address[1]
        self.assertEqual(self.request("GET")[0], 404)
        self.assertEqual(self.request("POST", {"action": "check"})[0], 404)


class WebAppTest(unittest.TestCase):
    """Videos and X links in Omarchy's web apps, with a stand-in for hyprctl:
    Feed on workspace 1, and a new window where `lands_on` says."""

    VIDEO = "https://www.youtube.com/watch?v=aaa"

    def setUp(self):
        self.clients = []
        self.workspaces = []
        self.monitors = [{"name": "eDP-1", "focused": True, "activeWorkspace": {"id": 1}}]
        self.window("0xfeed", "chrome-localhost__-Default", 1)
        self.lua = True  # Hyprland configured in Lua, as in Omarchy 4.5
        self.dispatched = []
        self.launched = []
        self.lands_on = None  # the workspace the new window opens on; None: it doesn't

    def window(self, address, cls, workspace, focus=0):
        self.clients.append({"address": address, "class": cls, "workspace": {"id": workspace}, "mapped": True, "focusHistoryID": focus})
        for w in self.workspaces:
            if w["id"] == workspace:
                w["windows"] += 1
                break
        else:
            self.workspaces.append({"id": workspace, "windows": 1})

    def hyprctl(self, args, **kwargs):
        if args[1] == "dispatch":
            self.dispatched.append(args[2:])
            ok = args[2].startswith(("hl.", "o.")) == self.lua
            return subprocess.CompletedProcess(args, 0, "ok\n" if ok else "Invalid dispatcher\n", "")
        return subprocess.CompletedProcess(args, 0, json.dumps(getattr(self, args[1])), "")

    def launch(self, command):
        self.launched.append(command)
        if self.lands_on:
            # Chromium names an app window as omarchy-webapp-window-class says.
            parts = urllib.parse.urlsplit(command[-1])
            self.window("0x9999", f"chrome-{parts.hostname}_{parts.path.replace('/', '_')}-Default", self.lands_on)

    def open(self, url, wait=2, hyprctl=None):
        links = server.LinkOpener(server.Hyprland(hyprctl or self.hyprctl), launch=self.launch, which=lambda name: f"/usr/bin/{name}", wait=wait)
        self.assertEqual(links.open(url), server.web_app(url)[0])
        links.close()
        self.assertEqual(self.launched, [["omarchy-launch-webapp", url]])

    def test_replaces_the_web_app_window_that_is_open(self):
        self.window("0xa1", "chrome-www.youtube.com__watch-Default", 4, focus=2)
        self.window("0xa2", "chrome-youtube.com__-Default", 5, focus=1)  # focused last
        self.window("0xb1", "chromium", 2)  # a browser window, maybe on YouTube
        self.window("0xc1", "chrome-x.com__-Default", 3)
        self.lands_on = 5
        self.open(self.VIDEO)
        self.assertEqual(self.dispatched, [['hl.dsp.focus({ window = "address:0xa2" })'], ['hl.dsp.window.close({ window = "address:0xa2" })']])

    def test_without_one_it_opens_on_the_first_empty_workspace(self):
        self.window("0xa1", "chrome-x.com__-Default", 2)
        self.workspaces.append({"id": 3, "windows": 0})
        self.lands_on = 3
        self.open(self.VIDEO)
        self.assertEqual(self.dispatched, [["o.workspaces.focus(3)"]])

    def test_each_monitor_has_its_own_ten_and_older_hyprland_its_own_words(self):
        self.lua = False
        self.monitors = [{"name": "eDP-1", "focused": False, "activeWorkspace": {"id": 1}}, {"name": "DP-1", "focused": True, "activeWorkspace": {"id": 12}}]
        self.window("0x2", "kitty", 11)
        self.window("0x3", "kitty", 12)
        self.lands_on = 13
        self.open("https://x.com/someone/status/1")
        self.assertEqual(self.dispatched, [["o.workspaces.focus(3)"], ["workspace", "13"]])

    def test_a_window_that_opens_elsewhere_moves_to_its_workspace(self):
        self.window("0xa1", "chrome-x.com__-Default", 4)
        self.lands_on = 1
        self.open("https://twitter.com/someone")
        self.assertEqual(
            self.dispatched[1:],
            [['hl.dsp.window.move({ workspace = "4", follow = false, window = "address:0x9999" })'], ['hl.dsp.window.close({ window = "address:0xa1" })']],
        )

    def test_the_old_window_stays_when_no_new_one_opens(self):
        self.window("0xa1", "chrome-www.youtube.com__watch-Default", 4)
        self.open(self.VIDEO, wait=0.3)
        self.assertEqual(self.dispatched, [['hl.dsp.focus({ window = "address:0xa1" })']])

    def test_opens_the_link_when_hyprctl_fails(self):
        def failing(args, **kwargs):
            raise subprocess.CalledProcessError(1, args)

        with mock.patch.object(server.sys, "stderr"):
            self.open(self.VIDEO, hyprctl=failing)

    def test_links_waiting_their_turn_open_when_the_server_stops(self):
        # Feed's server as the launcher starts it, in Hyprland, with stand-ins
        # for hyprctl and the web app launcher. Two links, then the server
        # stops at once, as when Feed closes: both still open.
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "bin").mkdir()
        opened = tmp / "opened"
        (tmp / "bin" / "omarchy-launch-webapp").write_text(f'#!/bin/sh\necho "$1" >> "{opened}"\n')
        (tmp / "bin" / "hyprctl").write_text(
            f"""#!{sys.executable}
import json, pathlib, sys, time
time.sleep(0.1)
if sys.argv[1] == "dispatch":
    sys.exit(print("ok"))
links = pathlib.Path("{opened}").read_text().split() if pathlib.Path("{opened}").exists() else []
print(json.dumps({{
    "clients": [{{"address": f"0x{{i + 1}}", "class": "chrome-youtu.be__a-Default", "workspace": {{"id": 3}}}} for i in range(len(links))],
    "monitors": [{{"focused": True, "activeWorkspace": {{"id": 1}}}}],
    "workspaces": [],
}}[sys.argv[1]]))
"""
        )
        for name in ("omarchy-launch-webapp", "hyprctl"):
            (tmp / "bin" / name).chmod(0o755)
        env = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "HYPRLAND_INSTANCE_SIGNATURE": "test"}
        feed = subprocess.Popen(
            [sys.executable, server.__file__, "--port", "0", "--data", str(tmp / "data"), "--idle", "0"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(feed.kill)
        port = int(re.search(r"localhost:(\d+)/", feed.stderr.readline()).group(1))
        headers = {"Host": f"localhost:{port}", "Origin": f"http://localhost:{port}", "Content-Type": "application/json"}
        for url in ("https://youtu.be/a", "https://youtu.be/b", None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            if url:
                conn.request("POST", "/api/open", json.dumps({"url": url}), headers)
            else:
                conn.request("POST", "/api/stop", headers=headers)
            self.assertEqual(conn.getresponse().status, 200)
            conn.close()
        self.assertEqual(feed.wait(30), 0)
        self.assertEqual(opened.read_text().split(), ["https://youtu.be/a", "https://youtu.be/b"])

    def test_finds_hyprland_and_the_web_app_of_a_link(self):
        with mock.patch.dict(os.environ, {"HYPRLAND_INSTANCE_SIGNATURE": ""}):
            self.assertIsNone(server.Hyprland.here())
        self.assertIsNone(server.web_app("https://www.youtube.com/@theo"))
        self.assertEqual(server.web_app("https://youtu.be/aaa")[0], "YouTube")


if __name__ == "__main__":
    unittest.main()
