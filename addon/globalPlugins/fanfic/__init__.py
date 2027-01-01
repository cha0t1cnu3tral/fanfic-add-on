import os
import datetime as dt
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from logHandler import log

import api
import globalPluginHandler
import globalVars
import gui
import speech
import textInfos
import ui
import wx
from scriptHandler import script, getLastScriptRepeatCount
from speech.commands import CallbackCommand, RateCommand, PitchCommand
from .browser import page
from .cache import WorkCache
from .history import History
from .work import RateLimit, fetch, fromBrowser
from synthDriverHandler import getSynth
from .timing import Estimate, capture, features

OPTIONS = {
    "Chapter numbers": True, "Chapter titles": True, "Author notes": True,
    "Work summary": False, "Work metadata": False, "Chapter time": False,
    "Work time": False, "Pause between chapters": False, "Announce latest chapter": True,
}


def duration(seconds):
    h, m = divmod(round(seconds / 60), 60)
    return (f"{h} hours " if h else "") + f"{m} minutes"


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    scriptCategory = "Fanfic Reader"

    def __init__(self):
        super().__init__()
        self.path = Path(globalVars.appArgs.configPath) / "fanfic.json"
        self.pool = ThreadPoolExecutor(1)
        self.alive = True
        self.key = self.book = self.pending = None
        self.playing = False
        self.token = self.deadline = self.last = 0
        self.dirty = False
        try:
            self.data = json.loads(self.path.read_text(encoding="utf8"))
        except FileNotFoundError:
            self.data = {}
        self.library = self.data.setdefault("works", {})
        self.settings = self.data.setdefault("settings", {})
        for option, default in dict(OPTIONS, skip=15, rate=0, pitch=0).items():
            self.settings.setdefault(option, default)
        self.days = self.data.setdefault("days", {})
        self.profiles = self.data.setdefault("speechTiming", {})
        self.sample = None
        self.pauseHook = getattr(speech, "post_speechPaused", None)
        if self.pauseHook is not None:
            self.pauseHook.register(self.invalidate)
        self.checking = set()
        self.timer = wx.CallLater(1000, self.tick)
        self.dialogOpen = False
        self.loadError = "Work unavailable"
        self.browserRetries = 0
        self.browserOnly = None
        self.retryAt = 0
        self.entireKey = None
        self.pageID = None
        self.request = 0
        self.pinned = False
        self.suppressed = None
        self.session = 0
        self.network = ThreadPoolExecutor(2)
        self.cache = WorkCache(self.path.parent / "fanficCache")
        self.disk = ThreadPoolExecutor(1)
        self.loading = {}
        self.missingSince = None
        self.updatesPool = ThreadPoolExecutor(1)
        self.tools = gui.mainFrame.sysTrayIcon.toolsMenu
        self.menu = wx.Menu()
        self.menuItem = self.tools.AppendSubMenu(self.menu, "Fanfic Reader")
        for label, action in (
            ("Refresh saved work", self.refreshWork),
            ("Open entire work in browser", self.entireWork),
            ("Reading history", self.script_history), ("Follow browser", self.follow), ("Continue reading", self.resume),
            ("Recent updates", self.script_updates), ("Toggle subscription", self.script_subscribe),
            ("Reading stats", self.script_stats), ("Reading progress", self.script_progress),
            ("Play or pause", self.script_play), ("Resume work", self.script_jump),
            ("Choose chapter", self.chapters), ("Rewind", lambda e: self.skipBy(-1)),
            ("Fast forward", lambda e: self.skipBy(1)), ("Sleep timer", self.script_timer),
            ("Decrease timer", lambda e: self.adjustBy(-1)), ("Increase timer", lambda e: self.adjustBy(1)),
            ("Mark position", self.addMark), ("Marks", self.listMarks),
            ("Search work", self.script_search), ("Settings", self.configure),
        ):
            item = self.menu.Append(wx.ID_ANY, label)
            self.menu.Bind(wx.EVT_MENU, lambda event, fn=action: wx.CallAfter(fn, None), item)
        self.check = time.monotonic() + 60

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf8")
        tmp.replace(self.path)

    def terminate(self):
        if self.pauseHook is not None:
            self.pauseHook.unregister(self.invalidate)
        self.alive = False
        self.timer.Stop()
        if hasattr(self, "markTimer"):
            self.markTimer.Stop()
        self.stop()
        self.tools.DestroyItem(self.menuItem)
        self.disk.shutdown(wait=False)
        self.network.shutdown(wait=False, cancel_futures=True)
        self.updatesPool.shutdown(wait=False, cancel_futures=True)
        self.pool.submit(self.save)
        self.pool.shutdown(wait=False)
        super().terminate()

    def storeWork(self, key, book):
        def save():
            try:
                self.cache.write(key, book)
            except OSError:
                log.exception("Fanfic Reader: could not save work")
        self.disk.submit(save)

    def refreshWork(self, event):
        key = self.key or self.pending
        if not key or key not in self.library:
            ui.message("No active work")
            return
        self.stop()
        def refreshed(book):
            if key == self.key or key == self.pending:
                self.activate(key, book)
                ui.message("Work refreshed")
        self.load(key, refreshed, refresh=True)

    def load(self, key, action, quiet=False, browserFallback=False, refresh=False, allowSaved=False):
        def deliver(book, reason):
            if book:
                action(book)
            elif browserFallback and self.pending == key and not self.key and not self.pinned and not self.suppressed:
                self.browserOnly = key
                self.loadError = reason
                self.visible(key)
            elif not quiet:
                self.unavailableKey = key
                ui.message(reason + ". Choose Open entire work in browser")

        if key in self.loading:
            self.loading[key].append(deliver)
            return
        listeners = self.loading[key] = [deliver]

        def finish(book, reason):
            if not self.alive or self.loading.get(key) is not listeners:
                return
            del self.loading[key]
            for callback in listeners:
                callback(book, reason)

        def downloaded(book, reason):
            if not self.alive or self.loading.get(key) is not listeners:
                return
            if book:
                self.storeWork(key, book)
            elif refresh and allowSaved:
                ui.message("Checking saved copy")
                self.disk.submit(lookup, reason)
                return
            finish(book, reason)

        def run():
            try:
                book = fetch(key)
            except RateLimit:
                reason = "AO3 download temporarily unavailable"
            except HTTPError as error:
                reason = f"AO3 returned HTTP {error.code}"
            except (URLError, TimeoutError, OSError):
                reason = "AO3 connection failed"
            except ValueError:
                reason = "No readable text in AO3 response"
            except Exception:
                log.exception("Fanfic Reader: work loading failed")
                reason = "Work parsing failed"
            else:
                self.prepare(book)
                wx.CallAfter(downloaded, book, "")
                return
            wx.CallAfter(downloaded, None, reason)

        def cached(book, failure):
            if not self.alive or self.loading.get(key) is not listeners:
                return
            if book or failure:
                finish(book, failure)
            elif browserFallback and self.pending == key and not self.pinned:
                def usePage(visible):
                    if not self.alive or self.loading.get(key) is not listeners:
                        return
                    if visible and not visible.partial:
                        downloaded(visible, "")
                    elif self.pending != key and len(listeners) == 1:
                        finish(None, "")
                    else:
                        self.network.submit(run)
                self.visible(key, usePage)
            else:
                self.network.submit(run)

        def lookup(failure=""):
            try:
                book = self.cache.read(key)
                if book:
                    self.prepare(book)
            except Exception:
                log.exception("Fanfic Reader: saved work unavailable")
                book = None
            wx.CallAfter(cached, book, failure)

        if refresh:
            self.network.submit(run)
        else:
            self.disk.submit(lookup)

    @staticmethod
    def prepare(book):
        try:
            book.timings = [features(value) for _, _, value in book.parts]
        except Exception:
            log.exception("Fanfic Reader: timing analysis unavailable")

    def tick(self):
        if not self.alive:
            return
        try:
            now = time.monotonic()
            if self.deadline and now >= self.deadline:
                self.deadline = 0
                self.stop()
                ui.message("Sleep timer ended")
            if self.dirty and (not hasattr(self, "saving") or self.saving.done()):
                self.dirty = False
                payload = json.dumps(self.data, ensure_ascii=False)
                self.saving = self.pool.submit(self.write, payload)
            if now >= self.check:
                self.check = now + 3600
                for key, record in list(self.library.items()):
                    if record.get("subscribe") and not record.get("restricted"):
                        self.checkUpdate(key)
            if not self.playing and not self.dialogOpen:
                self.observe()
        finally:
            if self.alive:
                self.timer = wx.CallLater(1000, self.tick)

    def write(self, payload):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf8")
        tmp.replace(self.path)

    def checkUpdate(self, key):
        if key in self.checking:
            return
        self.checking.add(key)
        def run():
            try:
                book = fetch(key, metadata=True)
            except Exception:
                book = None
            wx.CallAfter(done, book)

        def done(book):
            self.checking.discard(key)
            if self.alive and book:
                self.update(key, book)

        self.updatesPool.submit(run)

    def update(self, key, book):
        r = self.library.get(key)
        if r and r.get("subscribe") and book.chapter > r["count"]:
            r.setdefault("update", r["count"] + 1)
            r["updated"] = dt.datetime.now().isoformat(timespec="seconds")
            r["count"] = book.chapter
            r["finished"] = book.finished
            self.dirty = True
            ui.message("New chapter. " + r["title"])

    def entireWork(self, event):
        key = getattr(self, "unavailableKey", None) or self.key or self.pending
        self.unavailableKey = None
        if not key or not key.isdecimal():
            ui.message("No active work")
            return
        try:
            os.startfile("https://archiveofourown.org/works/" + key + "?view_full_work=true")
        except OSError:
            ui.message("Could not open browser")
            return
        self.stop()
        self.request += 1
        self.pinned = False
        self.entireKey = key
        self.browserRetries = 0
        self.waitedForFull = False
        self.suppressed = self.pending = self.key = None

    def follow(self, event):
        self.entireKey = None
        self.stop()
        self.request += 1
        self.pinned = False
        self.suppressed = self.pending = self.key = None
        self.observe()

    def observe(self):
        if self.pinned:
            return
        try:
            obj, location = page(api.getFocusObject(), api.getFocusAncestors())
        except Exception:
            return
        if not location:
            if self.missingSince is None:
                self.missingSince = time.monotonic()
            if time.monotonic() - self.missingSince < 2:
                return
            if self.pending or self.suppressed:
                self.pending = self.key = self.pageID = self.suppressed = None
                self.browser = None
            return
        self.missingSince = None
        key, chapter = location
        if key == self.suppressed:
            return
        self.suppressed = None
        newBuffer = getattr(self, "browser", None) is not obj
        self.browser = obj
        changed = self.pageID != location
        self.pageID = location
        if self.entireKey and key != self.entireKey:
            self.entireKey = None
        if self.entireKey == key and chapter:
            return
        if key != self.pending or (changed and getattr(self.book, "partial", False)):
            self.book = None
            self.pending = key
            self.key = None
            self.browserRetries = 0
            self.browserOnly = None
            self.retryAt = 0
        if self.key != key:
            if self.retryAt and self.retryAt != float("inf") and (changed or newBuffer):
                self.retryAt = 0
            if time.monotonic() >= self.retryAt:
                self.retryAt = float("inf")
                if self.browserOnly == key or (self.entireKey == key and not chapter):
                    self.loadError = "Entire work unavailable"
                    self.visible(key)
                    return
                def loaded(book):
                    if self.pending == key and not self.pinned and not self.suppressed:
                        self.activate(key, book)
                self.load(key, loaded, True, browserFallback=True)
            return

        # The URL identifies the work even when the focus is on a link or form.
        try:
            line = obj.makeTextInfo(textInfos.POSITION_CARET)
            line.expand(textInfos.UNIT_LINE)
            value = " ".join(line.text.split())
        except Exception:
            return
        if not value:
            return
        if self.record["status"] == "Abandoned":
            return
        if self.lastLine == value:
            return
        self.lastLine = value
        matches = [i for i, (_, kind, body) in enumerate(self.book.parts)
                   if kind == "body" and (value == body or len(value) >= 8 and value in body)]
        if len(matches) == 1 and matches[0] != self.record["pos"]:
            note = self.visit(matches[0])
            if not self.book.partial and self.book.finished and matches[0] == self.book.lastBody:
                self.record.update(status="Completed", completed=dt.date.today().isoformat())
            if note:
                ui.message(note)

    def activate(self, key, book):
        self.stop()
        self.unavailableKey = None
        self.key = self.pending = key
        self.book = book
        book.lastBody = max(i for i, part in enumerate(book.parts) if part[1] == "body")
        today = dt.date.today().isoformat()
        self.record = self.library.setdefault(key, dict(start=today, pos=0, words=0, seconds=0,
            marks={}, chapters=[], status="Reading", rereads=0))
        if getattr(book, "restricted", False):
            self.record["restricted"] = True
        else:
            self.record.pop("restricted", None)
            self.update(key, book)
        r = self.record
        book.partial = getattr(book, "partial", False)
        if book.partial and not r.get("partial"):
            r["fullMarks"] = r["marks"]
        if book.partial:
            r["marks"] = r.setdefault("localMarks", {}).setdefault(str(book.chapter), {})
        elif r.get("partial"):
            r["marks"] = r.pop("fullMarks", {})
        r["partial"] = book.partial
        if not book.partial:
            r["length"] = sum(len(v.split()) for _, kind, v in book.parts if kind == "body")
        elif getattr(book, "totalWords", 0):
            r["length"] = book.totalWords
        if not getattr(book, "restricted", False) or "tags" not in r:
            r["tags"] = book.tags
        if not book.partial or "title" not in r:
            r["title"] = book.title or key
        if not book.partial or book.published:
            if not r.get("update") or book.chapter >= r.get("count", 0):
                r.update(count=book.published or book.chapter, finished=book.finished)
        else:
            r.setdefault("finished", False)
            r["count"] = max(r.get("count", 0), book.chapter)
        r["accessed"] = dt.datetime.now().isoformat(timespec="seconds")
        savedChapter = r.get("chapter")
        savedParagraph = r.get("paragraph")
        if book.partial:
            r["pos"] = 0
        self.record["pos"] = max(0, min(self.record["pos"], len(book.parts)-1))
        self.record["chapter"] = book.parts[self.record["pos"]][0]
        self.offsets = []
        number = 0
        previous = None
        for chapter, kind, _ in book.parts:
            if chapter != previous:
                number = 0
                previous = chapter
            if kind == "body":
                number += 1
            self.offsets.append(max(1, number))
        if savedChapter and savedParagraph and (book.partial or r.get("browserPosition")):
            for i, (ch, kind, _) in enumerate(book.parts):
                if ch == savedChapter and kind == "body" and self.offsets[i] == savedParagraph:
                    r.update(pos=i, chapter=ch)
                    break
        r["browserPosition"] = bool(getattr(book, "restricted", False))
        if book.partial:
            r.setdefault("localOffsets", {})[str(book.chapter)] = {
                i: self.offsets[int(i)] for i in r["marks"] if int(i) < len(self.offsets)
            }
        else:
            positions = {(str(ch), self.offsets[i]): str(i) for i, (ch, kind, _) in enumerate(book.parts)
                         if kind == "body"}
            for n, notes in r.get("localMarks", {}).items():
                offsets = r.get("localOffsets", {}).get(n, {})
                for local, note in list(notes.items()):
                    target = positions.get((n, offsets.get(local)))
                    if target is not None and target not in r["marks"]:
                        r["marks"][target] = note
                        del notes[local]
        self.record["paragraph"] = self.offsets[self.record["pos"]]
        self.lastLine = None
        self.last = 0
        self.session = 0
        self.dirty = True

    def visit(self, index):
        r = self.record
        chapter, kind, value = self.book.parts[index]
        r.update(pos=index, chapter=chapter, paragraph=self.offsets[index], accessed=dt.datetime.now().isoformat(timespec="seconds"))
        now = time.monotonic()
        if 0 < now - self.last < 90:
            elapsed = now - self.last
            self.session += elapsed
            self.data["longestSession"] = max(self.session, self.data.get("longestSession", 0))
            r["seconds"] += elapsed
        else:
            self.session = 0
            self.data["sessions"] = self.data.get("sessions", 0) + 1
        self.last = now
        if kind == "body":
            words = len(value.split())
            r["words"] += words
            day = dt.date.today().isoformat()
            self.days[day] = self.days.get(day, 0) + words
            if chapter not in r["chapters"]:
                r["chapters"].append(chapter)
        self.dirty = True
        return r["marks"].get(str(index), "") or ("Mark" if str(index) in r["marks"] else "")

    def stop(self):
        self.invalidate()
        self.token += 1
        self.last = 0
        if self.playing:
            self.playing = False
            speech.cancelSpeech()

    def invalidate(self, **kwargs):
        self.sample = None

    def estimate(self):
        return Estimate(self.profiles, capture(getSynth(), self.settings))

    def partTime(self, estimate, index):
        part = self.book.parts[index]
        if part[1] == "body" and hasattr(self.book, "timings"):
            return estimate.predict(self.book.timings[index])
        return estimate.seconds(self.spokenPart(part))

    def spokenPart(self, part):
        _, kind, value = part
        if kind == "notes" and not self.settings["Author notes"]:
            return ""
        if kind == "heading":
            return re.sub(r"^Chapter \d+:?\s*", "", value) if self.settings["Chapter titles"] else ""
        return value

    def play(self, index, boundary=False):
        parts = self.book.parts
        cfg = self.settings
        estimate = self.estimate()
        intro = []
        while index < len(parts):
            chapter, kind, value = parts[index]
            if index == 0 or chapter != parts[index-1][0]:
                if boundary and cfg["Pause between chapters"]:
                    self.record.update(pos=index, chapter=chapter, paragraph=self.offsets[index])
                    self.playing = False
                    self.dirty = True
                    return
                if index == 0:
                    if cfg["Work metadata"]:
                        intro.extend(", ".join(tags) for tags in self.book.tags.values())
                    if cfg["Work summary"]:
                        intro.append(self.book.summary)
                    if cfg["Work time"] and not self.book.partial:
                        intro.append(duration(sum(self.partTime(estimate, i) for i in range(len(parts)))))
                if cfg["Chapter numbers"]:
                    intro.append(f"Chapter {chapter}")
                if cfg["Chapter time"]:
                    intro.append(duration(sum(self.partTime(estimate, i) for i, p in enumerate(parts) if p[0] == chapter)))
            value = self.spokenPart(parts[index])
            if value:
                break
            index += 1
        else:
            self.playing = False
            if self.book.partial:
                ui.message("End of loaded chapter")
                return
            if self.book.finished:
                self.record.update(status="Completed", completed=dt.date.today().isoformat())
            if cfg["Announce latest chapter"]:
                ui.message("Latest chapter reached")
            self.dirty = True
            return
        if self.record["status"] == "Completed" and index == 0:
            self.record["rereads"] += 1
        self.record["status"] = "Reading"
        self.playing = True
        token = self.token
        spoken = ". ".join(filter(None, intro + [self.visit(index), value]))
        sample = object()
        self.sample = sample
        started = None
        def begin():
            nonlocal started
            if self.sample is sample:
                started = time.monotonic()
        def advance(end):
            if self.alive and self.playing and token == self.token:
                if started is not None and self.sample is sample and self.estimate().profile == estimate.profile:
                    if estimate.learn(spoken, end - started):
                        self.dirty = True
                self.invalidate()
                self.play(index+1, True)
        speech.speak([RateCommand(offset=cfg["rate"]), PitchCommand(offset=cfg["pitch"]),
                      CallbackCommand(begin), spoken,
                      CallbackCommand(lambda: wx.CallAfter(advance, time.monotonic()))])

    def ready(self):
        if not self.playing and not self.pinned and not self.dialogOpen:
            self.observe()
        if self.key:
            return True
        if self.pending and not self.suppressed:
            if self.retryAt == float("inf"):
                ui.message("Loading work")
            else:
                ui.message(self.loadError)
        else:
            ui.message("No active work")
        return False

    @script(gesture="kb:NVDA+pause", description="Play or pause")
    def script_play(self, gesture):
        if self.playing:
            self.stop()
        elif self.ready():
            self.play(self.record["pos"])

    @script(gestures=["kb:NVDA+shift+rightArrow", "kb:NVDA+shift+leftArrow"], description="Skip")
    def script_skip(self, gesture):
        if not self.ready():
            return
        self.skipBy(1 if gesture.mainKeyName.lower() == "rightarrow" else -1)

    def skipBy(self, direction):
        if not self.ready():
            return
        self.stop()
        i = self.record["pos"]
        left = self.settings["skip"]
        estimate = self.estimate()
        while left > 0 and 0 <= i + direction < len(self.book.parts):
            i += direction
            left -= self.partTime(estimate, i)
        self.play(i)

    @script(gesture="kb:NVDA+shift+t", description="Sleep timer")
    def script_timer(self, gesture):
        self.deadline = 0 if self.deadline else time.monotonic()+1800
        ui.message("30 minutes" if self.deadline else "Timer off")

    @script(gestures=["kb:NVDA+leftArrow", "kb:NVDA+rightArrow"], description="Adjust timer")
    def script_adjust(self, gesture):
        if not self.deadline:
            gesture.send()
            return
        self.adjustBy(1 if gesture.mainKeyName.lower() == "rightarrow" else -1)

    def adjustBy(self, direction):
        if not self.deadline:
            ui.message("Timer off")
            return
        self.deadline += 300 * direction
        ui.message(duration(max(0, self.deadline-time.monotonic())))

    def dialog(self, title):
        d = wx.Dialog(gui.mainFrame, title=title, style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        d.SetSizer(wx.BoxSizer(wx.VERTICAL))
        return d

    def button(self, d, label, action):
        b = wx.Button(d, label=label)
        d.Sizer.Add(b, 0, wx.ALL, 5)
        def click(event):
            d.EndModal(wx.ID_OK)
            wx.CallAfter(action)
        b.Bind(wx.EVT_BUTTON, click)
        return b

    def show(self, d):
        d.Fit()
        self.dialogOpen = True
        gui.mainFrame.prePopup()
        try:
            d.ShowModal()
        finally:
            d.Destroy()
            self.dialogOpen = False
            gui.mainFrame.postPopup()

    def choose(self, title, rows, action, delete=None):
        if not rows:
            ui.message("No items")
            return
        d = self.dialog(title)
        box = wx.ListBox(d, choices=[label for label, key in rows], size=(520, 300))
        box.SetSelection(0)
        d.Sizer.Add(box, 1, wx.EXPAND)
        def selected(fn):
            key = rows[box.Selection][1]
            d.EndModal(wx.ID_OK)
            wx.CallAfter(fn, key)
        box.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: selected(action))
        b = wx.Button(d, label="Open")
        b.SetDefault()
        b.Bind(wx.EVT_BUTTON, lambda e: selected(action))
        d.Sizer.Add(b)
        if delete:
            remove = wx.Button(d, label="Delete")
            remove.Bind(wx.EVT_BUTTON, lambda e: selected(delete))
            d.Sizer.Add(remove)
        self.show(d)

    def configure(self, event):
        d = self.dialog("Fanfic settings")
        controls = {}
        for key in OPTIONS:
            c = wx.CheckBox(d, label=key)
            c.Value = self.settings[key]
            controls[key] = c
            d.Sizer.Add(c)
        for key, low, high in (("skip", 1, 300), ("rate", -50, 50), ("pitch", -50, 50)):
            d.Sizer.Add(wx.StaticText(d, label=key))
            c = wx.SpinCtrl(d, min=low, max=high, initial=self.settings[key], name=key)
            controls[key] = c
            d.Sizer.Add(c)
        def apply():
            self.settings.update({key: c.Value for key, c in controls.items()})
            self.dirty = True
        self.button(d, "Save", apply)
        self.show(d)

    def openWork(self, key, update=False, action="Open"):
        self.stop()
        self.request += 1
        request = self.request
        def start(book):
            if request != self.request or key not in self.library:
                return
            self.pinned = True
            self.activate(key, book)
            r = self.record
            if action == "Choose chapter":
                self.chapters(None)
                return
            if update:
                chapter = r.get("update")
                pos = next((i for i, p in enumerate(book.parts) if p[0] == chapter), None)
                if pos is None:
                    ui.message("Chapter unavailable")
                    return
                r.pop("update", None)
                r["pos"] = pos
            elif action == "Start over" or r["status"] == "Completed":
                if r["status"] == "Completed":
                    r["rereads"] += 1
                r.update(pos=0, status="Reading")
            self.play(r["pos"])
        if key == self.key and self.book and not update and not self.library[key].get("update"):
            start(self.book)
        else:
            self.load(key, start, refresh=bool(update or self.library[key].get("update")), allowSaved=True)

    def chapters(self, event):
        if not self.ready():
            return
        rows = {}
        for i, (chapter, kind, value) in enumerate(self.book.parts):
            rows.setdefault(chapter, [f"Chapter {chapter}", i])
            if kind == "heading":
                rows[chapter][0] = value
        self.choose("Chapters", list(rows.values()), self.jump)

    def delete(self, key):
        self.request += 1
        if key == self.key or key == self.pending:
            self.stop()
            self.key = self.book = None
            self.pinned = False
            self.suppressed = key
            self.pending = None
        if getattr(self, "unavailableKey", None) == key:
            self.unavailableKey = None
        self.loading.pop(key, None)
        self.disk.submit(self.cache.delete, key)
        self.library.pop(key, None)
        self.dirty = True

    def listing(self, title):
        if self.library:
            self.show(History(self, title))
        else:
            ui.message("No items")

    def resume(self, event):
        self.listing("Continue reading")

    @script(gesture="kb:NVDA+h", description="Reading history")
    def script_history(self, gesture):
        wx.CallAfter(self.listing, "Reading history")

    @script(gesture="kb:NVDA+i", description="Recent updates")
    def script_updates(self, gesture):
        wx.CallAfter(self.listing, "Updates")

    @script(gesture="kb:NVDA+e", description="Toggle subscription")
    def script_subscribe(self, gesture):
        if self.ready():
            self.toggle(self.key)

    def toggle(self, key):
        r = self.library[key]
        if r.get("restricted") and not r.get("subscribe"):
            ui.message("Updates unavailable for this work")
            return
        if r["finished"] and not r.get("subscribe"):
            ui.message("Work finished")
            return
        r["subscribe"] = not r.get("subscribe")
        if not r["subscribe"]:
            r.pop("update", None)
        if r["subscribe"]:
            self.checkUpdate(key)
        self.dirty = True
        ui.message("Subscribed" if r["subscribe"] else "Unsubscribed")

    def jump(self, index):
        self.stop()
        self.play(index)

    @script(gesture="kb:NVDA+control+j", description="Resume work")
    def script_jump(self, gesture):
        if self.ready():
            self.jump(self.record["pos"])

    def prompt(self, title, label, action):
        d = self.dialog(title)
        field = wx.TextCtrl(d, size=(400, -1), name=title)
        d.Sizer.Add(field)
        result = []
        self.button(d, label, lambda: action(result[0])).SetDefault()
        field.Bind(wx.EVT_TEXT, lambda e: result.__setitem__(0, field.Value))
        result.append("")
        self.show(d)

    @script(gesture="kb:NVDA+f3", description="Mark position or list marks")
    def script_mark(self, gesture):
        if getLastScriptRepeatCount():
            if hasattr(self, "markTimer"):
                self.markTimer.Stop()
            wx.CallAfter(self.listMarks, None)
        elif self.ready():
            self.markTimer = wx.CallLater(550, self.addMark, None, self.key, self.record["pos"])

    def addMark(self, event, key=None, index=None):
        if not self.ready() or key and key != self.key:
            return
        record = self.record
        pos = str(record["pos"] if index is None else index)
        def mark(note):
            record["marks"][pos] = note
            if record.get("partial"):
                record["localOffsets"][str(self.book.chapter)][pos] = self.offsets[int(pos)]
            self.dirty = True
        self.prompt("Note", "Mark", mark)

    def listMarks(self, event):
        if not self.ready():
            return
        marks = self.record["marks"]
        rows = [(f"Chapter {self.book.parts[int(i)][0]}, {int(i)+1} {note}", int(i))
                for i, note in marks.items() if int(i)<len(self.book.parts)]
        def remove(index):
            marks.pop(str(index), None)
            self.dirty = True
        self.choose("Marks", sorted(rows, key=lambda x:x[1]), self.jump, remove)

    @script(gesture="kb:NVDA+control+f", description="Search work")
    def script_search(self, gesture):
        if self.ready():
            def search(query):
                rows = [(f"{ch}. {body[:120]}", i) for i, (ch, _, body) in enumerate(self.book.parts)
                        if query and query.casefold() in body.casefold()]
                self.choose("Results", rows, self.jump)
            wx.CallAfter(self.prompt, "Search work", "Search", search)

    def progress(self):
        estimate = self.estimate()
        times = [self.partTime(estimate, i) for i in range(len(self.book.parts))]
        total = sum(times) or 1
        read = total if self.record["status"] == "Completed" else sum(times[:self.record["pos"]])
        if self.book.partial:
            return f"Chapter {self.book.chapter} only. {duration(total-read)} left, {round(read*100/total)} percent of chapter"
        return f"{duration(total-read)} left, {duration(read)} of {duration(total)} read, {round(read*100/total)} percent"

    @script(gesture="kb:NVDA+shift+p", description="Reading progress")
    def script_progress(self, gesture):
        if self.ready():
            ui.message(self.progress())

    @script(gesture="kb:NVDA+control+shift+s", description="Reading stats")
    def script_stats(self, gesture):
        wx.CallAfter(self.stats)

    def stats(self):
        d = self.dialog("Reading stats")
        self.button(d, "Stats for this work", self.individual)
        self.button(d, "Overall stats", self.overall)
        if self.key:
            def abandon():
                self.stop()
                self.record["status"] = "Abandoned"
                self.dirty = True
            self.button(d, "Abandon work", abandon)
        self.show(d)

    def individual(self):
        if self.ready():
            r = self.record
            gui.messageBox("\n".join([r["title"], self.progress(), duration(r["seconds"])] +
                [f"{k} {r.get(k, '-')}" for k in ("chapter", "words", "start", "completed", "accessed", "rereads")]), "Stats for this work")

    def overall(self):
        from collections import Counter
        records = list(self.library.values())
        seconds = sum(r["seconds"] for r in records)
        words = sum(r["words"] for r in records)
        completed = [r for r in records if r.get("completed")]
        lines = [f"Words {words}", f"Chapters {sum(len(r['chapters']) for r in records)}",
                 f"Started {len(records)}", f"Completed {len(completed)}", duration(seconds),
                 f"Average session {duration(seconds/max(1,self.data.get('sessions',0)))}",
                 f"Words per minute {round(words*60/max(1,seconds))}",
                 "Longest completed " + max(completed, key=lambda r:r.get("length", r["words"]), default={"title":"-"})["title"]]
        today = dt.date.today()
        for name, start in (("Today", today), ("Week", today-dt.timedelta(days=today.weekday())),
                            ("Month", today.replace(day=1)), ("Year", today.replace(month=1,day=1))):
            lines.append(f"{name} {sum(n for day,n in self.days.items() if day>=start.isoformat())}")
        streak = 0
        while (today-dt.timedelta(days=streak)).isoformat() in self.days:
            streak += 1
        lines.append(f"Streak {streak}")
        lines.append("Longest session " + duration(self.data.get("longestSession", 0)))
        lines.append(f"Abandoned {sum(r['status']=='Abandoned' for r in records)}")
        if records:
            pct = round(100*sum(r["finished"] for r in records)/len(records))
            lines.append(f"Finished works {pct} percent, unfinished {100-pct} percent")
            for key in records[0]["tags"]:
                counts = Counter(v for r in records for v in r["tags"][key])
                lines.append(key + " " + ", ".join(f"{v} {n}" for v,n in counts.most_common(5)))
        gui.messageBox("\n".join(lines), "Overall stats")


    def retryBrowser(self):
        self.browserRetries += 1
        self.retryAt = time.monotonic() + min(30, 2 ** min(5, self.browserRetries))
        self.loadError = "Chapter text unavailable. Open Entire Work in your browser"

    def visible(self, key, callback=None):
        # Only NVDA's main thread may access the browse buffer.
        browser = self.browser
        try:
            text = browser.makeTextInfo(textInfos.POSITION_ALL).text
            title = browser.rootNVDAObject.name or key
        except Exception:
            if callback:
                callback(None)
            else:
                self.retryBrowser()
            return
        self.retryAt = float("inf")

        def parse():
            try:
                book = fromBrowser(text, title)
                self.prepare(book)
            except ValueError:
                book = None
            except Exception:
                log.exception("Fanfic Reader: browser parsing failed")
                book = None
            wx.CallAfter(done, book)

        def done(book):
            if callback:
                callback(book if self.alive and self.browser is browser and self.pending == key else None)
                return
            if not self.alive or self.pinned or self.pending != key or self.suppressed or self.key:
                return
            if self.browser is not browser:
                self.retryAt = time.monotonic() + 1
            elif book:
                if book.partial and self.entireKey == key and not getattr(self, "waitedForFull", False):
                    self.waitedForFull = True
                    self.retryAt = time.monotonic() + 3
                    return
                self.entireKey = None
                if not book.partial:
                    self.storeWork(key, book)
                self.activate(key, book)
                if book.partial:
                    ui.message("Chapter only. Open entire work in browser")
            else:
                self.retryBrowser()

        self.network.submit(parse)
