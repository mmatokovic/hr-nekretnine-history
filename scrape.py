import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin
from http.client import HTTPException
from pathlib import Path
from zoneinfo import ZoneInfo

FEED = "https://hr-nekretnine.hr/vrsta-natjecaja/prodaja-nekretnina/feed/"
OUT = Path("natjecaji.json")
COMMIT_MSG = Path(tempfile.gettempdir()) / "commit.txt"
UA = {"User-Agent": "Mozilla/5.0 (compatible; git-scraper)"}


def ntfy(title, body, **headers):
    if topic := os.environ.get("NTFY_TOPIC"):
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode(), headers={"Title": title, **headers})
        urllib.request.urlopen(req, timeout=30)


def fail(error):
    print(error)
    ntfy("hr-nekretnine: scraper error", error, Tags="warning", Priority="high")
    raise SystemExit(1)


ZAGREB = ZoneInfo("Europe/Zagreb")


def published(value):
    if not value:
        return ""
    timestamp = parsedate_to_datetime(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(ZAGREB).date().isoformat()


LISTING = FEED.removesuffix("feed/")
MONTHS = ("siječnja veljače ožujka travnja svibnja lipnja srpnja kolovoza "
          "rujna listopada studenoga prosinca").split()


class ListingParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = {}
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.link = urljoin(LISTING, dict(attrs).get("href") or "")
            self.parts = []

    def handle_data(self, data):
        if self.link:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag != "a" or not self.link:
            return
        link, self.link = self.link, None
        if not link.startswith("https://hr-nekretnine.hr/natjecaji/"):
            return
        text = " ".join(" ".join(self.parts).split())
        title = re.search(r"Natječaj za prodaju nekretnina K-\d+/\d+", text, re.I)
        if not title:
            return
        date = re.search(r"Datum objave\s*:\s*(\d+)\.\s*(\w+)\s+(\d{4})", text, re.I)
        if not date:
            raise ValueError(f"Missing publication date for {link}")
        day, month, year = date.groups()
        stamp = datetime(int(year), MONTHS.index(month.lower()) + 1, int(day))
        self.items[link] = dict(title=title.group(), link=link, published=stamp.date().isoformat())


def fetch_listing():
    for attempt in range(3):
        try:
            parser = ListingParser()
            with urllib.request.urlopen(urllib.request.Request(LISTING, headers=UA), timeout=30) as response:
                parser.feed(response.read().decode("utf-8"))
            parser.close()
            if not parser.items:
                raise ValueError("No sale notices in official listing")
            return list(parser.items.values())
        except urllib.error.HTTPError as error:
            error.close()
            if error.code not in (408, 429, 500, 502, 503, 504) or attempt == 2:
                raise
            message = f"HTTP {error.code}"
        except (OSError, HTTPException) as error:
            if attempt == 2:
                raise
            message = type(error).__name__
        print(f"Listing attempt {attempt + 1} failed: {message}")
        time.sleep(2 ** (attempt + 1))


def parse_feed(data):
    root = ET.fromstring(data)
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("Missing RSS channel")
    return [
        {
            "title": item.findtext("title", "").strip(),
            "link": item.findtext("link", "").strip(),
            "published": published(item.findtext("pubDate")),
        }
        for item in root.findall("channel/item")
    ]


def fetch_page(page):
    url = FEED if page == 1 else f"{FEED}?paged={page}"
    for attempt in range(3):
        data = b""
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as response:
                mime = response.headers.get_content_type()
                data = response.read()
            if mime == "text/html" and re.match(br"\s*(?:<!doctype html|<html\b)", data, re.I):
                raise RuntimeError(f"{url}: received an HTML page instead of RSS")
            items = parse_feed(data)
            if page == 1 and not items:
                raise ValueError("feed has 0 items")
            if any(not item["link"] for item in items):
                raise ValueError("Missing item link")
            return items
        except urllib.error.HTTPError as error:
            error.close()
            if error.code == 404 and page > 1:
                return []
            message = f"{url}: HTTP {error.code}"
        except (OSError, ET.ParseError, ValueError, LookupError, HTTPException) as error:
            message = f"{url}: {type(error).__name__}: {error}"
            if data:
                print(f"Unexpected response type: {mime}")
        if attempt == 2:
            raise RuntimeError(message)
        print(f"Attempt {attempt + 1} failed: {message}")
        time.sleep(2 ** (attempt + 1))


first_run = not OUT.exists()
archive = {} if first_run else {i["link"]: i for i in json.loads(OUT.read_text(encoding="utf-8"))}
known = set(archive)
fetched = []

for page in range(1, 51):
    try:
        items = fetch_page(page)
    except RuntimeError as error:
        if page != 1:
            fail(str(error))
        print(f"{error}. Trying official listing: {LISTING}")
        try:
            fetched = fetch_listing()
        except (OSError, ValueError, HTTPException) as listing_error:
            fail(f"{error}; listing: {listing_error}")
        print(f"Using {len(fetched)} notices from official listing")
        break
    seen_now = known | {i["link"] for i in fetched}
    fetched += items
    if not any(i["link"] not in seen_now for i in items):
        break
    time.sleep(2)

new = {} if first_run else {i["link"]: i for i in fetched if i["link"] not in known}
archive |= {i["link"]: i for i in fetched}
OUT.write_text(
    json.dumps(sorted(archive.values(), key=lambda i: (i["published"], i["link"]), reverse=True),
               ensure_ascii=False, indent=2) + "\n",
    encoding="utf-8",
)

msg = [datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")]
if first_run:
    msg += ["", f"Initial archive: {len(archive)} items"]
if new:
    msg += ["", "New:"] + [f"- {i['title']} {i['link']}" for i in new.values()]
COMMIT_MSG.write_text("\n".join(msg) + "\n", encoding="utf-8")
print("\n".join(msg))

if new:
    body = "\n\n".join(f"{i['title']}\n{i['link']}" for i in new.values())
    ntfy(f"hr-nekretnine: {len(new)} new", body, Tags="house")
