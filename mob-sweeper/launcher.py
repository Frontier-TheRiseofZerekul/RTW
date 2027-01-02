"""Local black-and-gold settings window. The runner itself remains headless."""
import json
from copy import deepcopy
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk

from control import DEFAULT_CONFIG, read_object
from launcher_fields import PAGES, SECTION_NAMES, TOOLTIPS
from launcher_model import LauncherProcess, Settings
from policy import OUTCOMES, VERIFIED_DIFFICULTIES, normalized


INK = "#141311"
SURFACE = "#211e19"
FIELD = "#2b2721"
BORDER = "#5c5040"
GOLD = "#e8bb68"
APP_TITLE = "RTA | Rise to Automate"
TEXT = "#f5eee1"
DIM = "#c7bba9"
RED = "#ffaaa1"
GREEN = "#b5d5a4"


def theme(root):
    root.configure(background=INK)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=SURFACE, foreground=TEXT, font=("Segoe UI", 10))
    style.configure("TFrame", background=SURFACE)
    style.configure("Shell.TFrame", background=INK)
    style.configure("TLabel", foreground=TEXT)
    style.configure("Hint.TLabel", foreground=DIM)
    style.configure("Title.TLabel", font=("Segoe UI", 22, "bold"), foreground=GOLD)
    style.configure("Amount.TLabel", font=("Segoe UI", 15, "bold"), foreground=GOLD)
    style.configure("TLabelframe", background=SURFACE, bordercolor=BORDER, borderwidth=1, relief="solid")
    style.configure("TLabelframe.Label", foreground=GOLD, font=("Segoe UI", 10, "bold"))
    style.configure("TNotebook", background=INK, borderwidth=0)
    style.configure("TNotebook.Tab", padding=(10, 8), foreground=DIM, background=FIELD, borderwidth=1)
    style.map("TNotebook.Tab", foreground=[("selected", GOLD), ("active", TEXT)],
              background=[("selected", SURFACE), ("active", "#383024")])
    style.configure("TButton", padding=(11, 6), bordercolor=BORDER, background=FIELD, foreground=TEXT)
    style.map("TButton", background=[("active", "#43372a"), ("pressed", "#51412e")],
              bordercolor=[("focus", GOLD)], foreground=[("disabled", "#a49480")])
    style.configure("Primary.TButton", background=GOLD, foreground=INK, font=("Segoe UI", 10, "bold"))
    style.map("Primary.TButton", background=[("active", "#f9ce86"), ("pressed", "#d9a34d")],
              foreground=[("disabled", "#58482e")], bordercolor=[("focus", TEXT)])
    style.configure("Stop.TButton", foreground=RED)
    for widget in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(widget, fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT,
                        background=FIELD, bordercolor=BORDER, padding=4)
        style.map(widget, bordercolor=[("focus", GOLD)],
                  fieldbackground=[("readonly", FIELD)], foreground=[("readonly", TEXT)])
    style.configure("Treeview", background=FIELD, foreground=TEXT, fieldbackground=FIELD,
                    rowheight=27, borderwidth=0)
    style.map("Treeview", foreground=[("selected", INK)], background=[("selected", GOLD)])
    style.configure("Vertical.TScrollbar", background=FIELD, troughcolor=INK, bordercolor=INK)
    root.option_add("*TCombobox*Listbox.background", FIELD)
    root.option_add("*TCombobox*Listbox.foreground", TEXT)


class Scrollable(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, background=SURFACE, highlightthickness=0, borderwidth=0)
        bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.content = ttk.Frame(self.canvas, padding=(14, 12))
        window = self.canvas.create_window(0, 0, window=self.content, anchor="nw")
        self.content.columnconfigure(0, weight=1)
        self.content.bind("<Configure>", lambda event: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(window, width=event.width))

    def scroll(self, event):
        self.canvas.yview_scroll(-int(event.delta / 120) or (-1 if event.delta > 0 else 1), "units")


class Tooltip:
    def __init__(self, widget, text):
        self.widget, self.text, self.window, self.timer = widget, text, None, None
        widget.bind("<Enter>", self.schedule, add="+")
        widget.bind("<FocusIn>", self.schedule, add="+")
        for event in ("<Leave>", "<FocusOut>", "<Destroy>"):
            widget.bind(event, self.hide, add="+")

    def schedule(self, _):
        if self.timer is None:
            self.timer = self.widget.after(650, self.show)

    def show(self):
        self.timer = None
        self.window = tk.Toplevel(self.widget)
        self.window.overrideredirect(True)
        self.window.geometry(f"+{self.widget.winfo_rootx()}+{self.widget.winfo_rooty() + self.widget.winfo_height() + 3}")
        ttk.Label(self.window, text=self.text, wraplength=300, padding=8, style="Hint.TLabel").pack()

    def hide(self, _):
        if self.timer is not None:
            self.widget.after_cancel(self.timer)
            self.timer = None
        if self.window is not None:
            self.window.destroy()
            self.window = None


class Table(ttk.Frame):
    def __init__(self, parent, kind, spec, choices, change):
        super().__init__(parent)
        self.kind, self.spec, self.choices, self.change = kind, spec, choices, change
        self.tree = ttk.Treeview(self, show="tree", height=3, selectmode="browse")
        self.tree.grid(row=0, column=0, columnspan=4, sticky="ew")
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=4, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.columnconfigure(0, weight=1)
        self.tree.bind("<Double-1>", lambda event: self.edit(True))
        for col, label, command in (
            (0, "Add", lambda: self.edit(False)), (1, "Edit", lambda: self.edit(True)),
            (2, "Remove", self.remove), (3, "Move up", self.up),
        ):
            ttk.Button(self, text=label, command=command).grid(row=1, column=col, padx=(0, 4), pady=(5, 0), sticky="ew")
        self.entries = []

    def set(self, value):
        if self.kind in ("records", "counts"):
            self.entries = list((value or {}).items())
        else:
            self.entries = list(value or [])
        self.display()

    def get(self):
        return dict(self.entries) if self.kind in ("records", "counts") else self.entries[:]

    def display(self, selection=None):
        self.tree.delete(*self.tree.get_children())
        for index, row in enumerate(self.entries):
            if self.kind == "counts":
                label = f"{row[0]}   {row[1]:,}"
            elif self.kind == "records":
                label = row[0]
            elif self.kind == "rows":
                label = row.get("commander", "Unnamed entry")
                if "allowed_difficulties" in self.spec:
                    low, high = row.get("min_level", 1), row.get("max_level", 99)
                    levels = str(low) if low == high else f"{low}–{high}"
                    allowed = row.get("allowed_difficulties")
                    difficulty = "Inherit difficulty" if allowed is None else ", ".join(allowed) or "Block all"
                    label = f"{label}  ·  Level {levels}  ·  {difficulty}"
            else:
                label = row
            self.tree.insert("", "end", iid=str(index), text=label)
        if selection is not None:
            self.tree.selection_set(str(selection))
        self.tree.configure(height=min(6, max(2, len(self.entries))))

    def selected(self):
        selection = self.tree.selection()
        return int(selection[0]) if selection else None

    def remove(self):
        pos = self.selected()
        if pos is not None:
            del self.entries[pos]
            self.display(min(pos, len(self.entries)-1) if self.entries else None)
            self.change()

    def up(self):
        pos = self.selected()
        if pos is not None and pos > 0:
            self.entries[pos-1], self.entries[pos] = self.entries[pos], self.entries[pos-1]
            self.display(pos-1)
            self.change()

    def edit(self, existing):
        index = self.selected() if existing else None
        if existing and index is None:
            return
        old = self.entries[index] if existing else None
        if self.kind == "counts":
            fields, values = {"name": ("Name", "text"), "count": ("Amount", "int")}, dict(zip(("name", "count"), old or ()))
        elif self.kind == "records":
            fields = {"name": ("Commander", "commander"), **self.spec}
            values = {"name": old[0], **old[1]} if existing else {}
        elif self.kind == "rows":
            fields, values = self.spec, old or {}
        else:
            scalar = {"names": "text", "commanders": "commander", "troops": "troop",
                      "difficulty": "known_difficulty", "outcomes": "outcome"}[self.kind]
            fields, values = {"name": ("Name", scalar)}, {"name": old or ""}

        def accept(values):
            name = values.pop("name", None) if self.kind != "rows" else values.get("commander")
            if not name:
                raise ValueError("Enter a name.")
            if self.kind == "counts" and "count" not in values:
                raise ValueError("Enter an amount.")
            value = (name, values["count"]) if self.kind == "counts" else (
                (name, values) if self.kind == "records" else values if self.kind == "rows" else name)
            others = [entry for pos, entry in enumerate(self.entries) if pos != index]
            for entry in others:
                key = entry[0] if self.kind in ("counts", "records") else entry.get("commander") if self.kind == "rows" else entry
                if name.casefold() == key.casefold():
                    raise ValueError("That entry is already in the list.")
            if index is None:
                self.entries.append(value)
            else:
                self.entries[index] = value
            self.display(index if index is not None else len(self.entries)-1)
            self.change()

        Dialog(self, "Edit entry" if existing else "Add entry", fields, values, self.choices, accept)


class DifficultyOverride(ttk.Frame):
    def __init__(self, parent, change):
        super().__init__(parent)
        self.inherit = tk.BooleanVar(self, value=True)
        self.change = change
        ttk.Checkbutton(self, text="Inherit plan default", variable=self.inherit,
                        command=self.inheritance_changed).pack(anchor="w")
        self.labels = {}
        for label in sorted(VERIFIED_DIFFICULTIES):
            selected = tk.BooleanVar(self)
            button = ttk.Checkbutton(self, text=label.capitalize(), variable=selected, command=change)
            button.pack(anchor="w", padx=(16, 0))
            self.labels[label] = selected, button
        ttk.Label(self, text="An override with no labels blocks dispatch.", style="Hint.TLabel").pack(anchor="w")

    def inheritance_changed(self):
        self.refresh()
        self.change()

    def refresh(self):
        for _, button in self.labels.values():
            button.state(["disabled"] if self.inherit.get() else ["!disabled"])

    def set(self, value):
        self.inherit.set(value is None)
        selected = {normalized(label) for label in value or ()}
        for label, (variable, _) in self.labels.items():
            variable.set(label in selected)
        self.refresh()

    def get(self):
        if self.inherit.get():
            return None
        return [label.capitalize() for label, (variable, _) in self.labels.items() if variable.get()]


class Form(ttk.Frame):
    def __init__(self, parent, fields, choices, change=lambda: None):
        super().__init__(parent)
        self.fields = fields
        self.controls = {}
        self.columnconfigure(1, weight=1)
        for row, (key, item) in enumerate(fields.items()):
            label, kind, *spec = item
            choices_for_value = spec[0] if kind == "choice" else None
            if kind in ("commander", "troop"):
                choices_for_value = choices(kind)
            elif kind == "known_difficulty":
                choices_for_value = [difficulty.capitalize() for difficulty in sorted(VERIFIED_DIFFICULTIES)]
            elif kind == "outcome":
                choices_for_value = OUTCOMES
            if kind == "difficulty_override":
                widget = DifficultyOverride(self, change)
                variable = None
            elif kind in ("counts", "records", "rows", "names", "commanders", "troops", "difficulty", "outcomes"):
                widget = Table(self, kind, spec[0] if spec else None, choices, change)
                variable = None
            elif kind == "bool":
                variable = tk.BooleanVar(self)
                widget = ttk.Checkbutton(self, text=label, variable=variable)
            else:
                variable = tk.StringVar(self)
                if choices_for_value is not None:
                    state = "readonly" if kind in ("choice", "known_difficulty", "outcome") else "normal"
                    widget = ttk.Combobox(self, values=["", *choices_for_value], textvariable=variable, state=state)
                elif kind == "int":
                    widget = ttk.Spinbox(self, textvariable=variable, from_=0, to=1_000_000_000, width=12)
                else:
                    widget = ttk.Entry(self, textvariable=variable)
            if kind == "bool":
                widget.grid(row=row, column=0, columnspan=2, sticky="w", pady=4)
            else:
                ttk.Label(self, text=label).grid(row=row, column=0, padx=(0, 14), pady=4, sticky="nw")
                widget.grid(row=row, column=1, sticky="ew", pady=4)
            if kind == "file":
                ttk.Button(self, text="Browse", command=lambda v=variable: self.browse(v)).grid(row=row, column=2, padx=5)
            if variable is not None:
                variable.trace_add("write", lambda *_: change())
            if key in TOOLTIPS:
                Tooltip(widget, TOOLTIPS[key])
            self.controls[key] = kind, variable, widget

    @staticmethod
    def browse(variable):
        path = filedialog.askopenfilename(title="Select the emulator's ADB executable")
        if path:
            variable.set(path)

    def set(self, values):
        self.original = values
        for key, (kind, variable, widget) in self.controls.items():
            value = values.get(key)
            if variable is None:
                widget.set(value)
            elif kind == "bool":
                variable.set(bool(value))
            else:
                variable.set("" if value is None else value)

    def get(self):
        values = {key: value for key, value in self.original.items() if key not in self.fields}
        for key, (kind, variable, widget) in self.controls.items():
            value = widget.get() if variable is None else variable.get()
            if kind == "difficulty_override":
                if value is not None:
                    values[key] = value
                continue
            if (value == "" or (value is False and key not in self.original and key != "search_from_stationed_armies")
                    or (not value and variable is None and key not in self.original)):
                continue
            if kind in ("int", "float"):
                try:
                    value = int(value) if kind == "int" else float(value)
                except ValueError:
                    raise ValueError(f"{self.fields[key][0]} requires {'a whole number' if kind == 'int' else 'a number'}.") from None
            values[key] = value
        return values


class Dialog:
    def __init__(self, parent, title, fields, values, choices, accept):
        self.window = tk.Toplevel(parent)
        self.window.title(title)
        self.window.configure(background=SURFACE)
        self.window.transient(parent.winfo_toplevel())
        self.window.minsize(500, 220)
        self.window.geometry("650x500")
        self.window.grab_set()
        panel = Scrollable(self.window)
        panel.pack(fill="both", expand=True)
        form = Form(panel.content, fields, choices)
        form.grid(sticky="ew")
        form.set(values)
        bar = ttk.Frame(self.window, padding=12)
        bar.pack(fill="x")
        self.message = ttk.Label(bar, foreground=RED, wraplength=390)
        self.message.pack(side="left", fill="x", expand=True)

        def save():
            try:
                accept(form.get())
            except ValueError as error:
                self.message.configure(text=str(error))
            else:
                self.window.destroy()

        ttk.Button(bar, text="Cancel", command=self.window.destroy).pack(side="right")
        ttk.Button(bar, text="Apply", style="Primary.TButton", command=save).pack(side="right", padx=6)
        self.window.bind("<Escape>", lambda event: self.window.destroy())


def branch(document, path):
    value = document
    for key in path.split(".") if path.strip() else ():
        value = value.get(key, {})
        if not isinstance(value, dict):
            return {}
    return value


def patch_branch(document, path, updated):
    if not path.strip():
        document.update(updated)
        return
    keys = path.split(".")
    for key in keys[:-1]:
        document = document.setdefault(key, {})
    if updated:
        document[keys[-1]] = updated


class Launcher:
    def __init__(self, root, folder):
        self.root, self.folder = root, Path(folder)
        self.settings = Settings(folder)
        self.runner = LauncherProcess(folder)
        self.pages, self.forms = {}, {}
        self.loading = self.advanced_dirty = self.form_dirty = False
        self.last_report = None
        self.launching_mode = None
        self.last_exit_shown = None

        theme(root)
        root.title(APP_TITLE)
        root.minsize(740, 610)
        root.geometry("1060x790")
        shell = ttk.Frame(root, padding=15, style="Shell.TFrame")
        shell.pack(fill="both", expand=True)
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(3, weight=1)
        header = ttk.Frame(shell, padding=(14, 10))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text=APP_TITLE, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        self.state = ttk.Label(header, style="Hint.TLabel")
        self.state.grid(row=1, column=0, sticky="w", pady=(3, 0))
        for column, title in ((1, "Mathom coins"), (2, "Gems"), (3, "Verified sweeps")):
            ttk.Label(header, text=title, style="Hint.TLabel").grid(row=0, column=column, sticky="sw", padx=(18, 0))
        self.mathom, self.gems, self.completed = (ttk.Label(header, text="--", style="Amount.TLabel") for _ in range(3))
        for column, label in enumerate((self.mathom, self.gems, self.completed), 1):
            label.grid(row=1, column=column, sticky="w", padx=(18, 0))

        actions = ttk.Frame(shell, padding=(10, 7))
        actions.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.start_button = ttk.Button(actions, text="Start", style="Primary.TButton", command=self.start)
        self.once_button = ttk.Button(actions, text="One sweep", command=lambda: self.start("--once"))
        self.dry_button = ttk.Button(actions, text="Dry run", command=lambda: self.start("--dry-run"))
        self.pause_button = ttk.Button(actions, text="Pause", command=self.toggle_pause)
        self.stop_button = ttk.Button(actions, text="Stop", style="Stop.TButton", command=self.stop)
        for button in (self.start_button, self.once_button, self.dry_button, self.pause_button, self.stop_button):
            button.pack(side="left", padx=(0, 5))
        ttk.Button(actions, text="Save", command=self.save).pack(side="right")
        ttk.Button(actions, text="Reload", command=self.reload).pack(side="right", padx=5)
        self.message = ttk.Label(shell, text=" ", padding=(10, 3), wraplength=725)
        self.message.grid(row=2, column=0, sticky="ew")

        self.tabs = ttk.Notebook(shell)
        self.tabs.grid(row=3, column=0, sticky="nsew")
        for page_name, sections in PAGES.items():
            scroll = Scrollable(self.tabs)
            self.pages[page_name] = scroll
            self.tabs.add(scroll, text=page_name)
            if page_name in ("Troops", "Apothecary", "Barracks"):
                ttk.Label(scroll.content, text="Planning controls. Live automation for these settings is pending verification.",
                          style="Hint.TLabel", wraplength=690).grid(row=0, column=0, sticky="w", pady=(0, 6))
            for index, (path, fields) in enumerate(sections.items(), 1):
                title = "BlueStacks and search" if page_name == "Connection" else SECTION_NAMES[path]
                group = ttk.LabelFrame(scroll.content, text=title, padding=11)
                group.grid(row=index, column=0, sticky="ew", pady=(0, 11))
                group.columnconfigure(0, weight=1)
                form = Form(group, fields, self.choices, self.form_changed)
                form.grid(sticky="ew")
                self.forms[page_name, path] = form
            if page_name in ("Troops", "Apothecary", "Barracks"):
                ttk.Button(scroll.content, text="Read open panel", command=lambda: self.start("--inspect-maintenance")).grid(
                    row=len(sections) + 1, column=0, sticky="w", pady=5)

        report = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(report, text="Activity")
        self.battle_inspect_button = ttk.Button(report, text="Read open battle", command=lambda: self.start("--inspect-battle"))
        self.battle_inspect_button.pack(anchor="w", pady=(0, 8))
        self.report_text = self.editor(report, readonly=True)
        self.report_text.pack(fill="both", expand=True)
        advanced = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(advanced, text="JSON")
        ttk.Label(advanced, text="Save applies the JSON on this tab. Both views use the same validator.",
                  style="Hint.TLabel").pack(anchor="w", pady=(0, 8))
        editors = ttk.Panedwindow(advanced, orient="horizontal")
        editors.pack(fill="both", expand=True)
        self.plan_editor = self.advanced_panel(editors, "Plan")
        self.config_editor = self.advanced_panel(editors, "Connection settings")
        for editor in (self.plan_editor, self.config_editor):
            editor.bind("<<Modified>>", self.json_changed)
        self.tabs.bind("<<NotebookTabChanged>>", self.tab_changed, add="+")
        self.root.bind("<MouseWheel>", self.on_wheel, add="+")
        self.root.bind("<Control-s>", lambda event: self.save())
        self.root.protocol("WM_DELETE_WINDOW", self.root.destroy)
        self.render_settings()
        self.refresh()

    @staticmethod
    def editor(parent, readonly=False):
        return tk.Text(parent, wrap="word", undo=not readonly, background=FIELD, foreground=TEXT,
                       insertbackground=GOLD, selectbackground=GOLD, selectforeground=INK, relief="flat",
                       padx=10, pady=8, font=("Consolas", 10), height=12, width=38,
                       state="disabled" if readonly else "normal")

    def advanced_panel(self, editors, title):
        panel = ttk.LabelFrame(editors, text=title, padding=7)
        target = self.editor(panel)
        target.pack(fill="both", expand=True)
        editors.add(panel, weight=1)
        return target

    @staticmethod
    def fill(widget, text, readonly=False):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.edit_modified(False)
        if readonly:
            widget.configure(state="disabled")

    def choices(self, kind):
        names = set()
        report = self.last_report or {}
        if kind == "commander":
            names.update(report.get("sweeping", {}).keys())
            names.update(report.get("armies_last_scan", {}).keys())
            names.update(self.settings.plan.get("selection", {}).get("include", []))
            names.update(row.get("commander", "") for row in self.settings.plan.get("sweep", []) if isinstance(row, dict))
        else:
            names.update(report.get("reserves_last_scan", {}).keys())
            troops = self.settings.plan.get("troops", {})
            if isinstance(troops, dict):
                names.update(troops.get("include", []))
        return sorted(name for name in names if isinstance(name, str) and name)

    def notice(self, message, failure=False):
        self.message.configure(text=message or " ", foreground=RED if failure else DIM)

    def form_changed(self):
        if not self.loading:
            self.form_dirty = True
            self.notice("Unsaved changes")

    def json_changed(self, event):
        if event.widget.edit_modified():
            if not self.loading:
                self.advanced_dirty = True
                self.notice("Unsaved JSON edits")
            event.widget.edit_modified(False)

    def tab_changed(self, _):
        if self.loading or self.tabs.tab(self.tabs.select(), "text") != "JSON":
            return
        if self.form_dirty and not self.advanced_dirty and not self.settings.errors:
            try:
                plan, config = self.form_settings()
            except (ValueError, TypeError) as error:
                self.notice(str(error), True)
                return
            self.loading = True
            self.fill(self.plan_editor, json.dumps(plan, indent=2, ensure_ascii=False))
            self.fill(self.config_editor, json.dumps(config, indent=2, ensure_ascii=False))
            self.loading = False

    def render_settings(self):
        self.loading = True
        plan, config = deepcopy(self.settings.plan), deepcopy(self.settings.config)
        selection = plan.get("selection")
        if isinstance(selection, dict) and "mode" in selection:
            selection.setdefault("auto_fill", selection["mode"] == "auto")
            del selection["mode"]
        for (page, path), form in self.forms.items():
            owner = config if page == "Connection" else plan
            current = branch(owner, path)
            fields = PAGES[page][path]
            if page == "Connection":
                current = {**DEFAULT_CONFIG, **current}
            values = {key: current[key] for key in fields if key in current}
            form.set(values)
        for editor, raw, valid in ((self.plan_editor, self.settings.plan_raw, self.settings.plan),
                                   (self.config_editor, self.settings.config_raw, self.settings.config)):
            text = raw.decode("utf-8-sig", errors="replace") if raw is not None else json.dumps(valid, indent=2)
            self.fill(editor, text)
        self.loading = self.advanced_dirty = self.form_dirty = False
        self.pause_button.configure(text="Resume" if self.settings.plan.get("paused") else "Pause")
        self.notice(" | ".join(self.settings.errors), bool(self.settings.errors))
        if self.settings.errors:
            self.tabs.select(len(self.tabs.tabs()) - 1)

    def reload(self):
        try:
            self.settings.reload()
            self.render_settings()
        except (ValueError, OSError) as error:
            self.notice(str(error), True)

    def current_settings(self):
        if self.tabs.tab(self.tabs.select(), "text") == "JSON":
            return (json.loads(self.plan_editor.get("1.0", "end-1c")),
                    json.loads(self.config_editor.get("1.0", "end-1c")))
        if self.settings.errors or self.advanced_dirty:
            raise ValueError("Save or reload your changes on the JSON tab first.")
        return self.form_settings()

    def form_settings(self):
        plan, config = {}, {}
        for (page, path), form in self.forms.items():
            patch_branch(config if page == "Connection" else plan, path, form.get())
        return plan, config

    def save(self):
        try:
            self.settings.save(*self.current_settings())
            self.render_settings()
        except (ValueError, OSError, TypeError) as error:
            self.notice(str(error), True)
            return False
        self.notice("Settings saved")
        return True

    def start(self, mode=None):
        if mode not in LauncherProcess.inspection_modes and not self.save():
            return
        if mode in (None, "--once") and self.settings.plan.get("paused"):
            self.notice("Resume the paused plan before starting.", True)
            return
        try:
            self.runner.start(mode)
        except (ValueError, OSError) as error:
            self.notice(str(error), True)
            return
        self.launching_mode = mode or "continuous"
        self.last_exit_shown = None
        messages = {"--dry-run": "Validating the plan", "--inspect-maintenance": "Reading the open maintenance panel",
                    "--inspect-battle": "Reading the open battle report or casualty chart"}
        self.notice(messages.get(mode, "Starting the background runner"))

    def toggle_pause(self):
        paused = not self.settings.plan.get("paused", False)
        try:
            self.settings.pause(paused)
        except (ValueError, OSError, TypeError) as error:
            self.notice(str(error), True)
            return
        self.loading = True
        self.forms["Commanders", ""].controls["paused"][1].set(paused)
        if not self.advanced_dirty:
            self.fill(self.plan_editor, json.dumps(self.settings.plan, indent=2, ensure_ascii=False))
        self.loading = False
        self.pause_button.configure(text="Resume" if paused else "Pause")
        self.notice("Plan paused. An army already marching will continue." if paused else "Plan resumed")

    def stop(self):
        self.runner.stop()
        self.notice("Stop requested. An army already marching will continue.")

    def on_wheel(self, event):
        name = self.tabs.tab(self.tabs.select(), "text")
        if name in self.pages and event.widget.winfo_toplevel() is self.root:
            self.pages[name].scroll(event)

    @staticmethod
    def premium_label(entry):
        if not entry or not entry["verified_receipts"]:
            return "Unknown" if entry and entry["unreadable_receipts"] else "—"
        value = f"{entry['known_total']:,}"
        if entry["unreadable_receipts"]:
            value += " known"
        return value

    def refresh(self):
        ended = self.runner.refresh()
        for button in (self.start_button, self.once_button, self.dry_button):
            button.state(["disabled"] if self.runner.running else ["!disabled"])
        self.stop_button.state(["!disabled"] if self.runner.running else ["disabled"])
        report = {}
        try:
            report = read_object(self.folder / "report.json", {})
            if report != self.last_report:
                self.last_report = report
                earnings = report.get("premium_from_sweeps", {})
                self.mathom.configure(text=self.premium_label(earnings.get("mathom_coins")))
                self.gems.configure(text=self.premium_label(earnings.get("gems")))
                self.completed.configure(text=report.get("verified_session", {}).get("completed", 0))
                summary = [report.get("state", "No run recorded")]
                levy = report.get("maintenance", {}).get("levy", {})
                if levy.get("status") and levy["status"] != "disabled":
                    if levy.get("claims") is None:
                        summary.append(f"Gold Levy   {levy['status']}")
                    else:
                        summary.append(f"Gold Levy   {levy['claims']:,} claims · {levy['gold']:,} gold · "
                                       f"{levy['gems_spent']:,} gems spent")
                for name, stats in report.get("sweeping", {}).items():
                    summary.append(f"{name}   {stats.get('waiting_for') or 'Eligible in last check'}")
                for key in ("verified_session", "pending_dispatch", "confirmed_marches", "maintenance", "timings"):
                    if key in report:
                        summary.extend(("", key.replace("_", " ").capitalize(),
                                        json.dumps(report[key], ensure_ascii=False, indent=2)))
                self.fill(self.report_text, "\n".join(summary), readonly=True)
        except (OSError, ValueError, TypeError):
            pass
        if ended is not None and ended != self.last_exit_shown:
            self.last_exit_shown = ended
            if ended not in (0, 130) or self.launching_mode in {"--dry-run"} | LauncherProcess.inspection_modes:
                output = ""
                if self.runner.log_path and self.runner.log_path.exists():
                    with self.runner.log_path.open("rb") as stream:
                        stream.seek(max(0, self.runner.log_path.stat().st_size - 8000))
                        output = stream.read().decode("utf-8", errors="replace").strip()
                self.fill(self.report_text, output, readonly=True)
                self.tabs.select(len(self.tabs.tabs()) - 2)
            message = "Runner stopped" if ended == 130 else f"Runner exited with code {ended}" if ended else "Run finished"
            self.notice(message, ended not in (0, 130))
        state = report.get("state") if self.runner.running else None
        self.state.configure(text=("Dry run" if self.runner.running and self.launching_mode == "--dry-run" else
                                   state or ("Paused" if self.settings.plan.get("paused") else
                                             "Background runner" if self.runner.running else "Idle")))
        self.root.after(750, self.refresh)


def main():
    root = tk.Tk()
    root.withdraw()
    Launcher(root, Path(__file__).resolve().parent)
    root.deiconify()
    root.mainloop()


if __name__ == "__main__":
    main()
