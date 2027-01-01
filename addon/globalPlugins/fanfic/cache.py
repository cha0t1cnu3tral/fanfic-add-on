"""Local snapshots of complete works, accessed on a single worker."""
import json
from pathlib import Path
from .work import Work

FIELDS = ("title", "summary", "tags", "chapter", "published", "finished", "parts")


class WorkCache:
    def __init__(self, folder):
        self.folder = Path(folder)

    def path(self, key):
        if not key.isascii() or not key.isdecimal():
            raise ValueError("Invalid work ID")
        return self.folder / (key + ".json")

    def read(self, key):
        try:
            data = json.loads(self.path(key).read_text(encoding="utf8"))
            if data["version"] != 1 or data["id"] != key:
                return None
            book = Work()
            for name in FIELDS:
                setattr(book, name, data[name])
            book.restricted = data["browser"]
            if not isinstance(book.chapter, int) or book.chapter < 1 or not isinstance(book.tags, dict):
                return None
            if not isinstance(book.parts, list) or not isinstance(book.title, str):
                return None
            if not all(isinstance(ch, int) and isinstance(kind, str) and isinstance(value, str)
                       for ch, kind, value in book.parts):
                return None
            chapters = {ch for ch, kind, value in book.parts if kind == "body" and value}
            if len(chapters) != book.chapter or min(chapters) != 1 or max(chapters) != book.chapter:
                return None
            return book
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def write(self, key, book):
        if getattr(book, "partial", False):
            return
        chapters = {ch for ch, kind, text in book.parts if kind == "body" and text}
        if not chapters or len(chapters) != (book.published or book.chapter) or max(chapters) != book.chapter or min(chapters) != 1:
            return
        path = self.path(key)
        self.folder.mkdir(parents=True, exist_ok=True)
        data = {name: getattr(book, name) for name in FIELDS}
        data.update(version=1, id=key, browser=getattr(book, "restricted", False))
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)

    def delete(self, key):
        self.path(key).unlink(missing_ok=True)
