import re
from html.parser import HTMLParser
from urllib.request import urlopen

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
        if tag == "br":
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
        if tag == "h3" and "landmark" in classes:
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
            self.stack[-1][3].append(value + (" " if tag in ("p", "div") else ""))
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


def fetch(key, metadata=False):
    url = BASE + key + ("" if metadata else "?view_full_work=true")
    with urlopen(url, timeout=15) as response:
        html = response.read(500000 if metadata else 20000000).decode("utf8", "replace")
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

