import wx
import gui


class History(wx.Dialog):
    def __init__(self, reader, title):
        super().__init__(gui.mainFrame, title=title, style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.reader = reader
        self.mode = title
        self.keys = []
        self.SetSizer(wx.BoxSizer(wx.VERTICAL))
        self.search = wx.TextCtrl(self, name="Search title, author or tags", size=(540, -1))
        self.status = wx.Choice(self, choices=["All", "Reading", "Completed", "Abandoned", "Subscribed"], name="Status")
        self.status.SetSelection(0)
        self.list = wx.ListBox(self, name=title, size=(540, 300))
        self.detail = wx.TextCtrl(self, name="Details", style=wx.TE_READONLY | wx.TE_MULTILINE, size=(540, 110))
        self.Sizer.Add(self.search, 0, wx.EXPAND)
        if title == "Reading history":
            self.Sizer.Add(self.status)
        else:
            self.status.Hide()
        self.Sizer.Add(self.list, 1, wx.EXPAND)
        self.Sizer.Add(self.detail, 0, wx.EXPAND)
        self.actions = {}
        for label in ("Open", "Start over", "Choose chapter", "Subscribe", "Abandon", "Delete"):
            if title != "Reading history" and label != "Open":
                continue
            button = wx.Button(self, label=label)
            button.Bind(wx.EVT_BUTTON, lambda event, name=label: self.act(name))
            self.actions[label] = button
            self.Sizer.Add(button)
        self.actions["Open"].SetDefault()
        self.search.Bind(wx.EVT_TEXT, self.refresh)
        self.status.Bind(wx.EVT_CHOICE, self.refresh)
        self.list.Bind(wx.EVT_LISTBOX, self.details)
        self.list.Bind(wx.EVT_LISTBOX_DCLICK, lambda event: self.act("Open"))
        self.list.Bind(wx.EVT_CHAR_HOOK, self.keyDown)
        self.refresh()
        self.list.SetFocus()

    def keyDown(self, event):
        if event.KeyCode == wx.WXK_DELETE and "Delete" in self.actions:
            self.act("Delete")
        elif event.KeyCode == wx.WXK_RETURN:
            self.act("Open")
        else:
            event.Skip()

    def refresh(self, event=None):
        query = self.search.Value.casefold().split()
        status = self.status.StringSelection
        old = max(0, self.list.Selection)
        self.keys.clear()
        labels = []
        field = "updated" if self.mode == "Updates" else "accessed"
        for key, r in sorted(self.reader.library.items(), key=lambda pair: pair[1].get(field, ""), reverse=True):
            if self.mode == "Continue reading" and r["status"] != "Reading":
                continue
            if self.mode == "Updates" and not r.get("update"):
                continue
            if status == "Subscribed":
                if not r.get("subscribe"):
                    continue
            elif status != "All" and status != r["status"]:
                continue
            text = " ".join([r["title"], *(v for tags in r["tags"].values() for v in tags)]).casefold()
            if not all(word in text for word in query):
                continue
            self.keys.append(key)
            chapter = r.get("update") if self.mode == "Updates" else r.get("chapter", 1)
            labels.append(f"{r['title']}, {r['status']}, chapter {chapter} of {r['count']}")
        self.list.Set(labels)
        if labels:
            self.list.SetSelection(min(old, len(labels)-1))
        self.details()

    def details(self, event=None):
        for button in self.actions.values():
            button.Enable(self.list.Selection >= 0)
        if self.list.Selection < 0:
            self.detail.ChangeValue("No matches")
            return
        r = self.reader.library[self.keys[self.list.Selection]]
        authors = ", ".join(r["tags"].get("byline", []))
        lines = [r["title"], authors, r["status"], "Last opened " + r["accessed"].replace("T", " "),
                 f"Paragraph {r.get('paragraph', r['pos']+1)}", f"Marks {len(r['marks'])}"]
        if r.get("subscribe"):
            lines.append("Subscribed")
        if r.get("update"):
            lines.append(f"New chapter {r['update']}")
        self.detail.ChangeValue("\n".join(filter(None, lines)))
        if "Subscribe" in self.actions:
            button = self.actions["Subscribe"]
            button.SetLabel("Unsubscribe" if r.get("subscribe") else "Subscribe")
            button.Enable(bool(r.get("subscribe") or not r["finished"]))
            self.actions["Abandon"].Enable(r["status"] == "Reading")

    def act(self, name):
        if self.list.Selection < 0:
            return
        key = self.keys[self.list.Selection]
        r = self.reader.library.get(key)
        if not r:
            self.refresh()
            return
        if name == "Delete":
            if wx.MessageBox("Delete " + r["title"] + " and its marks?", "Reading history",
                              wx.YES_NO | wx.NO_DEFAULT, self) != wx.YES:
                return
            self.reader.delete(key)
        elif name == "Subscribe":
            self.reader.toggle(key)
        elif name == "Abandon":
            if self.reader.key == key:
                self.reader.stop()
            r["status"] = "Abandoned"
            self.reader.dirty = True
        else:
            self.EndModal(wx.ID_OK)
            wx.CallAfter(self.reader.openWork, key, self.mode == "Updates", name)
            return
        self.refresh()
        self.list.SetFocus()
