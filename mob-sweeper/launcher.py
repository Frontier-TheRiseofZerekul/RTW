"""Local black-and-gold settings window. The runner itself remains headless."""
import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk
from time import time
from weakref import WeakSet

from control import DEFAULT_CONFIG, action_status_lines, read_object
from launcher_fields import PAGES, SECTION_NAMES, TOOLTIPS
from launcher_model import LauncherProcess, Settings
from launcher_troops_model import troop_evidence, troop_preview
from overnight_telemetry import telemetry_lines
from policy import OUTCOMES, VERIFIED_DIFFICULTIES, normalized, outbound_marches, troop_key
from troop_ratios import ratio_shares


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
RATIO_LABELS = {"headcount": "Troop headcount", "command": "Command capacity"}
LIMIT_DEFAULT = "Default"
LIMIT_UNLIMITED = "Unlimited"
RATIO_FIELDS = {"troop_ratios", "troop_ratio_override"}
TROOP_TABLES = {"troop_amounts", *RATIO_FIELDS}
MAPPED_TABLES = {"counts", "records", *TROOP_TABLES}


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
    def __init__(self, parent, kind, spec, choices, change, troop_context=None):
        super().__init__(parent)
        self.kind, self.spec, self.choices, self.change = kind, spec, choices, change
        self.troop_context = troop_context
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
            if col == 3 and kind in TROOP_TABLES:
                continue
            ttk.Button(self, text=label, command=command).grid(row=1, column=col, padx=(0, 4), pady=(5, 0), sticky="ew")
        self.entries = []
        self.invalid_mapping = None
        if kind in TROOP_TABLES:
            self.tree.configure(show="tree headings", columns=("amount", "cost", "stock", "reserve", "available"))
            self.tree.heading("#0", text="Troop type")
            self.tree.column("#0", width=155, minwidth=100)
            for key, label in (("amount", "Share" if kind in RATIO_FIELDS else "Target"),
                               ("cost", "Cost / unit"), ("stock", "Stock"), ("reserve", "Keep"),
                               ("available", "Above keep")):
                self.tree.heading(key, text=label)
                self.tree.column(key, width=78, minwidth=55, stretch=False, anchor="e")
            self.details = ttk.Label(self, style="Hint.TLabel", wraplength=560, justify="left")
            self.details.grid(row=2, column=0, columnspan=5, sticky="w", pady=(5, 0))
        if kind == "troop_ratio_override":
            self.skip_ratios = tk.BooleanVar(self)
            self.skip_toggle = ttk.Checkbutton(self, text="Disable the plan's percentage mix for this commander",
                                               variable=self.skip_ratios, command=self.changed)
            self.skip_toggle.grid(row=3, column=0, columnspan=5, sticky="w")

    def set(self, value):
        self.invalid_mapping = value if self.kind in TROOP_TABLES and value is not None and not isinstance(value, dict) else None
        if self.kind == "troop_ratio_override":
            self.skip_ratios.set(value == {})
        if self.kind in MAPPED_TABLES:
            self.entries = list((value or {}).items()) if self.invalid_mapping is None else []
        else:
            self.entries = list(value or [])
        self.display()

    def get(self):
        if self.invalid_mapping is not None:
            return self.invalid_mapping
        if self.kind == "troop_ratio_override" and not self.entries and not self.skip_ratios.get():
            return None
        return dict(self.entries) if self.kind in MAPPED_TABLES else self.entries[:]

    def changed(self):
        self.invalid_mapping = None
        self.change()
        if self.kind in TROOP_TABLES:
            self.master.preview_key = None
            self.master.refresh_troops()

    def show_troop_data(self, evidence, reserves, message):
        def display_amount(value):
            return "Unknown" if value is None else f"{value:,}"

        for index, (name, value) in enumerate(self.entries):
            key = troop_key(name)
            cost = evidence.costs.get(key, (None, None))[1]
            stock = evidence.stock.get(key, (None, None))[1]
            reserve = reserves.get(key, 0)
            available = None if stock is None else max(0, stock - reserve)
            entered = f"{value:g}%" if self.kind in RATIO_FIELDS and type(value) in (int, float) else str(value)
            self.tree.item(str(index), values=(entered, *(display_amount(v) for v in (cost, stock, reserve, available))))
        self.details.configure(text=message)

    def display(self, selection=None):
        self.tree.delete(*self.tree.get_children())
        for index, row in enumerate(self.entries):
            if self.kind in TROOP_TABLES:
                label = row[0]
            elif self.kind == "counts":
                label = f"{row[0]}   {row[1]:,}"
            elif self.kind == "records":
                label = row[0]
            elif self.kind == "rows":
                label = row.get("commander", "Unnamed entry")
                if "allowed_difficulties" in self.spec:
                    low, high = row.get("min_level"), row.get("max_level")
                    if low is None and high is None:
                        levels = "Inherit levels"
                    elif low == high:
                        levels = f"Level {low}"
                    else:
                        levels = f"Levels {low or 'default'}–{high or 'default'}"
                    allowed = row.get("allowed_difficulties")
                    difficulty = row.get("difficulty_mode")
                    if difficulty is None:
                        difficulty = "Inherit difficulty" if allowed is None else ", ".join(allowed) or "Block all"
                    label = f"{label}  ·  {levels}  ·  {difficulty}"
            else:
                label = row
            self.tree.insert("", "end", iid=str(index), text=label)
        if selection is not None:
            self.tree.selection_set(str(selection))
        self.tree.configure(height=min(6, max(2, len(self.entries))))
        if self.kind == "troop_ratio_override":
            self.skip_toggle.state(["disabled"] if self.entries else ["!disabled"])

    def selected(self):
        selection = self.tree.selection()
        return int(selection[0]) if selection else None

    def remove(self):
        pos = self.selected()
        if pos is not None:
            del self.entries[pos]
            self.display(min(pos, len(self.entries)-1) if self.entries else None)
            self.changed()

    def up(self):
        pos = self.selected()
        if pos is not None and pos > 0:
            self.entries[pos-1], self.entries[pos] = self.entries[pos], self.entries[pos-1]
            self.display(pos-1)
            self.changed()

    def edit(self, existing):
        index = self.selected() if existing else None
        if existing and index is None:
            return
        old = self.entries[index] if existing else None
        if self.kind in TROOP_TABLES:
            is_ratio = self.kind in RATIO_FIELDS
            fields = {"name": ("Observed troop type", "verified_troop"),
                      "count": ("Percentage (%)" if is_ratio else "Exact target count",
                                "percent" if is_ratio else "int")}
            values = dict(zip(("name", "count"), old or ()))
            names = self.master.troop_names()
            if old and old[0] not in names:
                names.append(old[0])
            if not names:
                self.details.configure(text="No troop types are available. Read the open Outfit screen or load a verified roster.")
                return
        elif self.kind == "counts":
            fields, values = {"name": ("Name", "text"), "count": ("Amount", "int")}, dict(zip(("name", "count"), old or ()))
        elif self.kind == "records":
            fields = {"name": ("Commander", "commander"), **self.spec}
            values = {"name": old[0], **old[1]} if existing else {}
        elif self.kind == "rows":
            fields, values = self.spec, old or {}
        else:
            scalar = {"names": "text", "commanders": "commander", "troops": "troop", "mob_types": "mob_type",
                      "difficulty": "known_difficulty", "outcomes": "outcome"}[self.kind]
            fields, values = {"name": ("Name", scalar)}, {"name": old or ""}

        def accept(values):
            name = values.pop("name", None) if self.kind != "rows" else values.get("commander")
            if not name:
                raise ValueError("Enter a name.")
            if self.kind in {"counts", *TROOP_TABLES} and "count" not in values:
                raise ValueError("Enter an amount.")
            if self.kind in TROOP_TABLES:
                if name not in names:
                    raise ValueError("Select an observed troop type.")
                if self.kind == "troop_amounts" and not 0 <= values["count"] <= 1_000_000_000:
                    raise ValueError("Enter a target count from 0 to 1,000,000,000.")
            value = (name, values["count"]) if self.kind in {"counts", *TROOP_TABLES} else (
                (name, values) if self.kind == "records" else values if self.kind == "rows" else name)
            others = [entry for pos, entry in enumerate(self.entries) if pos != index]
            for entry in others:
                key = entry[0] if self.kind in MAPPED_TABLES else entry.get("commander") if self.kind == "rows" else entry
                if (troop_key(name) == troop_key(key) if self.kind in TROOP_TABLES else name.casefold() == key.casefold()):
                    raise ValueError("That entry is already in the list.")
            if index is None:
                self.entries.append(value)
            else:
                self.entries[index] = value
            if self.kind == "troop_ratio_override":
                self.skip_ratios.set(False)
            self.display(index if index is not None else len(self.entries)-1)
            self.changed()

        choices = (lambda kind: names if kind == "verified_troop" else self.choices(kind)) if self.kind in TROOP_TABLES else self.choices
        Dialog(self, "Edit entry" if existing else "Add entry", fields, values, choices, accept,
               troop_context=self.troop_context if self.kind == "records" else None)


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
    def __init__(self, parent, fields, choices, change=lambda: None, troop_context=None):
        super().__init__(parent)
        self.fields, self.troop_context = fields, troop_context
        self.controls = {}
        self.original = {}
        self.initial = {}
        self.preview_key = None
        self.loading = False
        self.override = "name" in fields
        self.troop_select = None
        self.columnconfigure(1, weight=1)
        has_troops = fields.get("manual", ("", ""))[1] == "troop_amounts"
        if has_troops and not self.override:
            self.troop_select = ttk.Combobox(self, state="readonly", postcommand=self.update_commander_choices)
            ttk.Label(self, text="Preview for commander").grid(row=0, column=0, sticky="w", pady=4)
            self.troop_select.grid(row=0, column=1, sticky="ew", pady=4)
            self.troop_select.bind("<<ComboboxSelected>>", lambda _: self.refresh_troops())
        for row, (key, item) in enumerate(fields.items(), 1):
            label, kind, *spec = item
            choices_for_value = spec[0] if kind == "choice" else None
            if kind in ("commander", "troop", "verified_troop", "mob_type"):
                choices_for_value = choices(kind)
            elif kind == "ratio_basis":
                choices_for_value = list(RATIO_LABELS.values())
            elif kind == "known_difficulty":
                choices_for_value = [difficulty.capitalize() for difficulty in sorted(VERIFIED_DIFFICULTIES)]
            elif kind == "outcome":
                choices_for_value = OUTCOMES
            if kind == "difficulty_override":
                widget = DifficultyOverride(self, change)
                variable = None
            elif kind in {*MAPPED_TABLES, "rows", "names", "commanders", "troops", "mob_types", "difficulty", "outcomes"}:
                widget = Table(self, kind, spec[0] if spec else None, choices, change, troop_context)
                variable = None
            elif kind == "bool":
                variable = tk.BooleanVar(self)
                widget = ttk.Checkbutton(self, text=label, variable=variable)
            else:
                variable = tk.StringVar(self)
                if kind == "commander_limit":
                    widget = ttk.Combobox(self, values=(LIMIT_DEFAULT, LIMIT_UNLIMITED),
                                          textvariable=variable, state="normal")
                elif kind == "session_limit":
                    widget = ttk.Combobox(self, values=(LIMIT_UNLIMITED,), textvariable=variable, state="normal")
                elif choices_for_value is not None:
                    state = "readonly" if kind in ("choice", "known_difficulty", "outcome", "verified_troop", "ratio_basis") else "normal"
                    widget = ttk.Combobox(self, values=["", *choices_for_value], textvariable=variable, state=state)
                    if kind == "mob_type":
                        def filter_mobs(_, selected=variable, dropdown=widget, choices=tuple(choices_for_value)):
                            needle = normalized(selected.get())
                            dropdown.configure(values=tuple(name for name in choices if needle in normalized(name)))

                        widget.bind("<KeyRelease>", filter_mobs)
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
                variable.trace_add("write", lambda *_: self.field_changed(change))
            if key in TOOLTIPS:
                Tooltip(widget, TOOLTIPS[key])
            self.controls[key] = kind, variable, widget
        if has_troops and troop_context is not None:
            troop_context.troop_forms.add(self)
        self.mob_rule_feedback = None
        if {"mob_include", "mob_exclude"} <= self.controls.keys():
            self.mob_rule_feedback = ttk.Label(self, wraplength=525)
            self.mob_rule_feedback.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="w")
            self.show_mob_conflicts()

    def field_changed(self, change):
        change()
        self.show_mob_conflicts()
        if not self.loading and self.troop_context is not None and "manual" in self.controls and "ratios" in self.controls:
            self.refresh_troops()

    def show_mob_conflicts(self):
        feedback = getattr(self, "mob_rule_feedback", None)
        if feedback is not None:
            included = {normalized(name): name for name in self.controls["mob_include"][2].get()}
            excluded = {normalized(name) for name in self.controls["mob_exclude"][2].get()}
            conflict = ", ".join(included[key] for key in sorted(included.keys() & excluded))
            feedback.configure(text=f"Excluded despite being included: {conflict}" if conflict else "")

    def update_commander_choices(self):
        self.troop_select.configure(values=("", *self.troop_context.choices("commander")))

    def troop_commander(self):
        return self.controls["name"][1].get() if self.override else self.troop_select.get()

    def troop_names(self):
        return self.troop_context.roster_for(self.troop_commander()).troop_names()

    def refresh_troops(self):
        if self.troop_context is None:
            return
        commander = self.troop_commander()
        evidence = self.troop_context.roster_for(commander)
        quantities = self.controls["manual"][2]
        ratios = self.controls["ratios"][2]
        try:
            draft = self.get()
            preview_key = self.troop_context.troop_preview_key(commander, evidence, draft, self.override)
            if preview_key == self.preview_key:
                return
            reserves, summary = troop_preview(*preview_key)
        except (ValueError, TypeError) as error:
            reserves, summary = {}, str(error)
        else:
            self.preview_key = preview_key
        values = ratios.get() or {}
        selected_basis = self.controls["ratio_basis"][1].get()
        inherited = self.troop_context.forms["Troops", "troops"].controls["ratio_basis"][1].get() if self.override else ""
        basis = selected_basis or inherited or RATIO_LABELS["headcount"]
        ratio_status = f"{basis}. Percentages must total 100%. Clear exact counts and turn off auto fill to use the mix."
        if values:
            total = None
            try:
                total = sum(Decimal(str(value)) for value in values.values())
                ratio_shares(values)
                ratio_status = f"{basis} · {total.normalize():f}% of 100% assigned."
            except (ArithmeticError, ValueError, AttributeError) as error:
                ratio_status = f"{total.normalize():f}% assigned. {error}" if total is not None else str(error)
        quantities.show_troop_data(evidence, reserves, f"{evidence.source}\n{summary}")
        ratios.show_troop_data(evidence, reserves, ratio_status + (f"\n{summary}" if values else ""))

    @staticmethod
    def browse(variable):
        path = filedialog.askopenfilename(title="Select the emulator's ADB executable")
        if path:
            variable.set(path)

    def set(self, values, defaults=None):
        self.preview_key = None
        self.loading = True
        self.original = values
        rendered = {**(defaults or {}), **values}
        for key, (kind, variable, widget) in self.controls.items():
            value = rendered.get(key)
            if variable is None:
                widget.set(value)
            elif kind == "bool":
                variable.set(bool(rendered.get(key, key == "difficulty_filter_enabled")))
            elif kind == "ratio_basis":
                variable.set(RATIO_LABELS.get(value, "" if value is None else str(value)))
            elif kind == "levy_sequence":
                variable.set(", ".join(value or []))
            elif kind == "commander_limit" and value is None:
                variable.set(LIMIT_UNLIMITED if key in values else LIMIT_DEFAULT)
            elif kind == "session_limit" and value is None:
                variable.set(LIMIT_UNLIMITED)
            else:
                variable.set("" if value is None else value)
        self.initial = deepcopy({key: widget.get() if variable is None else variable.get()
                                 for key, (_, variable, widget) in self.controls.items()})
        self.loading = False

    def get(self):
        values = dict(self.original)
        for key, (kind, variable, widget) in self.controls.items():
            value = widget.get() if variable is None else variable.get()
            if key in self.initial and value == self.initial[key]:
                continue
            values.pop(key, None)
            if kind in {"difficulty_override", "troop_ratio_override"}:
                if value is not None:
                    values[key] = value
                continue
            if value == "" or (not value and variable is None and key not in self.original):
                continue
            if kind == "ratio_basis":
                value = next((basis for basis, label in RATIO_LABELS.items() if label == value), value)
            if kind == "levy_sequence":
                value = [mode.strip().casefold() for mode in value.split(",")]
            if kind == "session_limit":
                value = value.strip()
                if value.casefold() == LIMIT_UNLIMITED.casefold():
                    if key in self.original:
                        values[key] = None
                    continue
                kind = "int"
            if kind == "commander_limit":
                value = value.strip()
                if not value or value.casefold() == LIMIT_DEFAULT.casefold():
                    continue
                if value.casefold() == LIMIT_UNLIMITED.casefold():
                    values[key] = None
                    continue
                label = self.fields[key][0]
                try:
                    value = int(value)
                except ValueError:
                    raise ValueError(f"{label} requires a positive whole number, Default, or Unlimited.") from None
                if value < 1:
                    raise ValueError(f"{label} requires a positive whole number, Default, or Unlimited.")
            if kind in ("int", "float", "percent"):
                try:
                    if kind == "percent":
                        percent = Decimal(value)
                        if not percent.is_finite() or not 0 < percent <= 100 or percent * 100 % 1:
                            raise ValueError
                        value = float(percent)
                    else:
                        value = int(value) if kind == "int" else float(value)
                except (ArithmeticError, ValueError):
                    if kind == "percent":
                        raise ValueError("Enter a percentage above 0 and at most 100, with up to two decimal places.") from None
                    raise ValueError(f"{self.fields[key][0]} requires {'a whole number' if kind == 'int' else 'a number'}.") from None
            values[key] = value
        return values


class Dialog:
    def __init__(self, parent, title, fields, values, choices, accept, troop_context=None):
        self.window = tk.Toplevel(parent)
        self.window.title(title)
        self.window.configure(background=SURFACE)
        self.window.transient(parent.winfo_toplevel())
        self.window.minsize(500, 220)
        self.window.geometry("650x500")
        self.window.grab_set()
        panel = Scrollable(self.window)
        panel.pack(fill="both", expand=True)
        form = Form(panel.content, fields, choices, troop_context=troop_context)
        form.grid(sticky="ew")
        form.set(values)
        if troop_context is not None and form in troop_context.troop_forms:
            form.refresh_troops()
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


def patch_branch(document, path, fields, updated):
    parent = None
    for key in path.split(".") if path.strip() else ():
        if key not in document and not updated:
            return
        parent, document = document, document.setdefault(key, {})
        if not isinstance(document, dict):
            raise ValueError(f"Correct {path} on the JSON tab.")
    had_values = bool(document)
    for field in fields.keys() - updated.keys():
        document.pop(field, None)
    document.update(updated)
    if parent is not None and had_values and not document:
        del parent[key]


class Launcher:
    def __init__(self, root, folder):
        self.root, self.folder = root, Path(folder).resolve()
        self.settings = Settings(folder)
        self.runner = LauncherProcess(folder)
        self.pages, self.forms = {}, {}
        self.loading = self.advanced_dirty = self.form_dirty = False
        self.last_report = None
        self.last_report_view = None
        self.outfit_observations = {}
        self.troop_forms = WeakSet()
        self.inspect_started = None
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
        source = self.runner.source
        build = "Build verification failed"
        if source:
            revision = source["git_revision"] or source["source_sha256"]
            kind = "Build" if source["git_revision"] else "Source"
            build = f"{kind} {revision[:12]}"
        ttk.Label(header, style="Hint.TLabel", text=build).grid(row=2, column=0, sticky="w", pady=(3, 0))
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
            if page_name == "Fort bases":
                ttk.Label(scroll.content, text="Fort movement and reinforcement require native verification.",
                          style="Hint.TLabel", wraplength=690).grid(row=0, column=0, sticky="w", pady=(0, 6))
            for index, (path, fields) in enumerate(sections.items(), 1):
                title = "BlueStacks and search" if page_name == "Connection" else SECTION_NAMES[path]
                group = ttk.LabelFrame(scroll.content, text=title, padding=11)
                group.grid(row=index, column=0, sticky="ew", pady=(0, 11))
                group.columnconfigure(0, weight=1)
                form = Form(group, fields, self.choices, self.form_changed,
                            troop_context=self if path == "troops" else None)
                form.grid(sticky="ew")
                self.forms[page_name, path] = form
            if page_name in ("Troops", "Apothecary", "Barracks"):
                label = "Read open Outfit screen" if page_name == "Troops" else "Read open panel"
                ttk.Button(scroll.content, text=label, command=lambda: self.start("--inspect-maintenance")).grid(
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
        self.poll()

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
            names.update(report.get("troop_roster", {}).keys())
            names.update(view["commander"] for view in self.outfit_observations.values())
            names.update(self.settings.plan.get("selection", {}).get("include", []))
            names.update(row.get("commander", "") for row in self.settings.plan.get("sweep", []) if isinstance(row, dict))
        elif kind == "mob_type":
            names.update(row.get("mob", "") for row in report.get("battle_receipts", []) if isinstance(row, dict))
            names.update(self.settings.plan.get("safety", {}).get("target_commanders", {}))
            for rule in [self.settings.plan.get("selection", {}).get("auto", {}), *self.settings.plan.get("sweep", [])]:
                names.update(rule.get("mob_include", []))
                names.update(rule.get("mob_exclude", []))
        else:
            names.update(report.get("reserves_last_scan", {}).keys())
            troops = self.settings.plan.get("troops", {})
            if isinstance(troops, dict):
                names.update(troops.get("include", []))
        return sorted(name for name in names if isinstance(name, str) and name)

    def roster_for(self, commander):
        return troop_evidence(self.last_report or {}, self.outfit_observations.get(normalized(commander)),
                              commander, time())

    def troop_preview_key(self, commander, evidence, draft, override):
        shared = self.forms["Troops", "troops"].get()
        refill = self.forms["Troops", "refill"].get()
        session = self.forms["Commanders", ""].get().get("session_id")
        report = self.last_report or {}
        ledger = {"session_id": report.get("session_id"),
                  "maintenance": {"refilled_troops": report.get("maintenance", {}).get("refilled_troops")}}
        return ledger, evidence, commander, shared, refill, session, draft if override else None

    def remember_outfit(self, output):
        try:
            view = json.loads(output)
        except ValueError:
            return
        if (isinstance(view, dict) and view.get("panel") in {"outfit_reserves", "troop_roster"}
                and isinstance(view.get("commander"), str) and view["commander"].strip()
                and self.inspect_started is not None):
            self.outfit_observations[normalized(view["commander"])] = {**view, "observed_at": self.inspect_started}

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
        for (page, path), form in self.forms.items():
            owner = config if page == "Connection" else plan
            current = branch(owner, path)
            fields = PAGES[page][path]
            values = {key: current[key] for key in fields if key in current}
            defaults = DEFAULT_CONFIG if page == "Connection" else {}
            if path == "selection" and "mode" in current:
                defaults = {"auto_fill": current["mode"] == "auto"}
            form.set(values, defaults)
        for editor, raw, valid in ((self.plan_editor, self.settings.plan_raw, self.settings.plan),
                                   (self.config_editor, self.settings.config_raw, self.settings.config)):
            text = raw.decode("utf-8-sig", errors="replace") if raw is not None else json.dumps(valid, indent=2)
            self.fill(editor, text)
        self.loading = self.advanced_dirty = self.form_dirty = False
        for form in self.troop_forms:
            if form.winfo_exists():
                form.refresh_troops()
        self.update_pause_label()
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
        plan, config = deepcopy(self.settings.plan), deepcopy(self.settings.config)
        for (page, path), form in self.forms.items():
            patch_branch(config if page == "Connection" else plan, path, form.fields, form.get())
        selection = plan.get("selection", {})
        saved_selection = self.settings.plan.get("selection", {})
        if "mode" in selection and selection.get("auto_fill") != saved_selection.get("auto_fill"):
            selection.pop("mode")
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
        if mode not in {"--dry-run", *LauncherProcess.inspection_modes} and not self.save():
            return
        if mode in (None, "--once") and self.settings.plan.get("paused"):
            self.notice("Resume the paused plan before starting.", True)
            return
        try:
            if mode == "--dry-run":
                self.runner.start(mode, draft=self.current_settings())
            else:
                if mode == "--inspect-maintenance":
                    self.inspect_started = time()
                self.runner.start(mode)
        except (ValueError, OSError, RuntimeError, TypeError) as error:
            self.notice(str(error), True)
            return
        self.launching_mode = mode or "continuous"
        self.last_exit_shown = None
        messages = {"--dry-run": "Validating draft settings without saving",
                    "--inspect-maintenance": "Reading the open maintenance panel",
                    "--inspect-battle": "Reading the open battle report or casualty chart"}
        self.notice(messages.get(mode, "Starting the background runner"))
        self.refresh()

    def last_runner_uses_different_plan(self):
        context = (self.last_report or {}).get("run_context") or {}
        recorded = context.get("plan_file")
        return isinstance(recorded, str) and bool(recorded) and Path(recorded) != self.folder / "plan.json"

    def update_pause_label(self):
        label = "Resume" if self.settings.plan.get("paused") else "Pause"
        if self.last_runner_uses_different_plan():
            label += " saved plan"
        self.pause_button.configure(text=label)

    def toggle_pause(self):
        paused = not self.settings.plan.get("paused", False)
        try:
            self.settings.pause(paused)
        except (ValueError, OSError, TypeError) as error:
            self.notice(str(error), True)
            return
        self.loading = True
        form = self.forms["Commanders", ""]
        form.controls["paused"][1].set(paused)
        form.original["paused"] = form.initial["paused"] = paused
        if not self.advanced_dirty:
            self.fill(self.plan_editor, json.dumps(self.settings.plan, indent=2, ensure_ascii=False))
        self.loading = False
        self.update_pause_label()
        message = "Saved plan paused" if paused else "Saved plan resumed"
        if self.last_runner_uses_different_plan():
            message += ". The last runner used a different plan."
        elif paused:
            message += ". An army already marching will continue."
        self.notice(message)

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
        running = self.runner.running
        for button in (self.start_button, self.once_button, self.dry_button):
            button.state(["disabled"] if running else ["!disabled"])
        self.stop_button.state(["!disabled"] if running else ["disabled"])
        try:
            report = read_object(self.folder / "report.json", {})
        except (OSError, ValueError):
            report = {}
        current = running and self.runner.owns_report(report)
        waiting = running and not current
        if waiting:
            report = {}
        marches = report.get("confirmed_marches")
        outbound = len(outbound_marches(marches, time())) if isinstance(marches, list) else None
        overnight = telemetry_lines(self.folder)
        view = report, current, waiting, outbound, overnight
        try:
            if view != self.last_report_view:
                self.last_report_view = view
                self.last_report = report
                self.update_pause_label()
                earnings = report.get("premium_from_sweeps", {})
                self.mathom.configure(text=self.premium_label(earnings.get("mathom_coins")))
                self.gems.configure(text=self.premium_label(earnings.get("gems")))
                self.completed.configure(text=report.get("verified_session", {}).get("completed", "—"))
                if waiting:
                    summary = ["Waiting for this runner's report."]
                elif report:
                    heading = report.get("state", "Unknown state")
                    summary = [heading if current else f"Last recorded run · {heading}"]
                else:
                    summary = ["No run recorded"]
                if source := report.get("runner_source"):
                    label = source.get("git_revision") or source.get("source_sha256") or "Unknown"
                    plan = report.get("effective_plan_revision") or "unavailable"
                    summary.append(f"Runner build {label[:12]} · Plan {plan[:12]}")
                if plan_file := (report.get("run_context") or {}).get("plan_file"):
                    summary.append(f"Runner plan {plan_file}")
                if "requested_concurrency" in report and type(report.get("confirmed_concurrency")) is int:
                    requested = report["requested_concurrency"]
                    label = LIMIT_UNLIMITED if requested is None else str(requested)
                    if outbound is None:
                        summary.append(f"Last reported marches {report['confirmed_concurrency']} · Requested limit {label}")
                    else:
                        summary.append(f"Outbound by last verified ETA {outbound} · Requested limit {label}")
                        if len(marches) > outbound:
                            summary.append(f"Retained other orders {len(marches) - outbound}")
                action_lines = tuple(action_status_lines(report))
                if action_lines:
                    summary.extend(("", "Action status", *action_lines, ""))
                if overnight:
                    summary.extend(("", *overnight))
                levy = report.get("maintenance", {}).get("levy", {})
                if levy.get("status") and levy["status"] != "disabled":
                    if levy.get("claims") is None:
                        summary.append(f"Gold Levy   {levy['status']}")
                    else:
                        summary.append(f"Gold Levy   {levy['claims']:,} claims · {levy['gold']:,} gold · "
                                       f"{levy['gems_spent']:,} gems spent")
                for name, stats in report.get("sweeping", {}).items():
                    summary.append(f"{name}   {stats.get('waiting_for') or 'No block recorded in the last army check'}")
                for key in ("run_context", "effective_plan", "verified_session", "pending_dispatch",
                            "confirmed_marches", "maintenance", "timings"):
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
                if ended == 0 and self.launching_mode == "--inspect-maintenance":
                    self.remember_outfit(output)
                if self.tabs.tab(self.tabs.select(), "text") != "Troops" or self.launching_mode != "--inspect-maintenance":
                    self.tabs.select(len(self.tabs.tabs()) - 2)
            message = "Runner stopped" if ended == 130 else f"Runner exited with code {ended}" if ended else "Run finished"
            self.notice(message, ended not in (0, 130))
        state = report.get("state") if current else None
        self.state.configure(text=("Dry run" if running and self.launching_mode == "--dry-run" else
                                   state or ("Paused" if self.settings.plan.get("paused") else
                                             "Starting runner" if running else "Idle")))
        for form in self.troop_forms:
            if form.winfo_exists():
                form.refresh_troops()

    def poll(self):
        self.refresh()
        self.root.after(750, self.poll)


def main():
    root = tk.Tk()
    root.withdraw()
    Launcher(root, Path(__file__).resolve().parent)
    root.deiconify()
    root.mainloop()


if __name__ == "__main__":
    main()
