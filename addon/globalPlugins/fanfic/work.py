import re
from html.parser import HTMLParser
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from email.utils import parsedate_to_datetime
from threading import Lock
import time

BASE = "https://archiveofourown.org/works/"
FIELDS = ("fandom", "relationship", "character", "freeform", "rating", "category", "byline")


class Work(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.parts = []
        self.tags = {key: [] for key in FIELDS}
        self.title = ""
        self.summary = ""
        self.finished = False
        self.chapter = 0
        self.published = 0

    def handle_starttag(self, tag, attrs):
        if tag in "img input link meta hr source wbr area base col embed param track".split():
            return
        if tag in ("br", "wbr"):
            self.handle_data(" ")
            return
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        kind = self.stack[-1][1] if self.stack else ""
        if re.fullmatch(r"chapter-\d+", a.get("id") or ""):
            self.chapter = int(a["id"][8:])
        if tag == "dd" or tag == "h3" and "byline" in classes:
            kind = next((k for k in (*FIELDS, "chapters") if k in classes), "")
        if tag == "h3" and "byline" in classes and not self.chapter:
            kind = "byline"
        if tag == "h2" and "title" in classes:
            kind = "work"
        if tag == "h3" and "title" in classes:
            kind = "heading"
        if "notes" in classes:
            kind = "notes"
        if "summary" in classes:
            kind = "summary"
        if "userstuff" in classes:
            if kind not in ("notes", "summary"):
                kind = "body" if self.chapter or any(x[2] == "chapters" for x in self.stack) else ""
            if kind == "body":
                self.chapter = self.chapter or 1
        if tag in ("h3", "h4") and "landmark" in classes:
            kind = ""
        self.stack.append((tag, kind, a.get("id"), []))

    def handle_data(self, data):
        if self.stack:
            self.stack[-1][3].append(data)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1][0] != tag:
            return
        _, kind, _, chunks = self.stack.pop()
        value = " ".join("".join(chunks).split())
        if self.stack and not (kind in ("body", "notes") and tag in ("p", "li", "blockquote", "div")):
            self.stack[-1][3].append("".join(chunks) + (" " if tag in ("p", "div") else ""))
        if not value:
            return
        if kind in FIELDS and tag == "a":
            self.tags[kind].append(value)
        elif kind == "work" and tag == "h2":
            self.title = value
        elif kind == "chapters" and tag == "dd":
            a, _, b = value.partition("/")
            self.finished = a == b
            if a.isdigit():
                self.published = int(a)
        elif kind == "summary" and tag == "blockquote" and not self.chapter:
            self.summary = value
        elif kind == "heading" and tag == "h3":
            self.parts.append((self.chapter or 1, kind, value))
        elif kind in ("body", "notes") and tag in ("p", "li", "blockquote", "div"):
            self.parts.append((self.chapter or 1, kind, value))


_downloadLock = Lock()
_nextRequest = 0


class RateLimit(Exception):
    pass


def retrySeconds(header):
    if header:
        try:
            return max(1, int(header))
        except ValueError:
            try:
                return max(1, parsedate_to_datetime(header).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
    return 300


def download(url, limit):
    global _nextRequest
    request = Request(url, headers={
        "User-Agent": "FanficReader/0.2.3 (NVDA accessibility add-on)",
        "Accept": "text/html, application/xhtml+xml",
    })
    with _downloadLock:
        if time.monotonic() < _nextRequest:
            raise RateLimit()
        try:
            with urlopen(request, timeout=15) as response:
                return response.read(limit).decode("utf8", "replace")
        except HTTPError as error:
            if error.code == 429:
                _nextRequest = time.monotonic() + retrySeconds(error.headers.get("Retry-After"))
                error.close()
                raise RateLimit() from None
            if error.code == 403:
                _nextRequest = time.monotonic() + 300
            raise


def fetch(key, metadata=False):
    url = BASE + key + ("" if metadata else "?view_full_work=true")
    html = download(url, 500000 if metadata else 20000000)
    work = Work()
    work.feed(html)
    if metadata:
        if not work.published:
            raise ValueError("Chapter count unavailable")
        work.chapter = work.published
        return work
    if work.published > work.chapter:
        raise ValueError("Incomplete download")
    if not any(kind == "body" for _, kind, _ in work.parts):
        raise ValueError("Work unavailable. Check AO3 access.")
    return work


def fromBrowser(text, title):
    """Read AO3 landmarks exposed by the browser's browse-mode buffer."""
    work = Work()
    work.title = title
    work.restricted = True
    work.partial = True
    inside = False
    chapter = 1
    single = False
    metadata = " ".join(text[:12000].split())
    stats = re.search(r"Chapters:\s*([0-9,]+)/([0-9,?]+)", metadata, re.I)
    if stats:
        work.published = int(stats[1].replace(",", ""))
        work.finished = stats[1] == stats[2]
    words = re.search(r"Words:\s*([0-9,]+)", metadata, re.I)
    if words:
        work.totalWords = int(words[1].replace(",", ""))
    heading = None
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        label = line.rstrip(":").casefold()
        match = re.fullmatch(r"Chapter (\d+)(?::\s*(.*))?", line, re.I)
        if match and (not inside or match[2] is not None):
            chapter = int(match[1])
            heading = line
            inside = False
            continue
        if label in ("chapter text", "work text"):
            if label == "work text":
                single = True
            elif not heading and work.parts:
                chapter = work.chapter + 1
            inside = True
            if heading:
                work.parts.append((chapter, "heading", heading))
                heading = None
            continue
        if label in ("chapter management", "chapter notes", "notes", "end notes", "work end notes",
                     "chapter end notes", "chapter summary", "chapter actions", "work actions"):
            inside = False
            continue
        if label == "chapter navigation":
            inside = False
            continue
        if label in ("actions", "kudos", "comments", "comment actions", "post comment", "add comment",
                     "footer", "work navigation") or line.startswith("Comments ("):
            if work.parts:
                break
            continue
        if inside:
            work.chapter = chapter
            work.parts.append((chapter, "body", line))
        elif not work.parts:
            count = re.fullmatch(r"Chapters:?\s*(\d+)/([\d?]+)", line, re.I)
            if count:
                work.published = int(count[1])
                work.finished = count[1] == count[2]
    if not any(kind == "body" for _, kind, _ in work.parts):
        raise ValueError("No chapter text in browse mode")
    loaded = {n for n, kind, _ in work.parts if kind == "body"}
    if work.published:
        work.partial = len(loaded) != work.published or min(loaded) != 1 or max(loaded) != work.published
    elif single and loaded == {1} and not heading and "chapter text" not in text.casefold():
        work.partial = False
    return work
