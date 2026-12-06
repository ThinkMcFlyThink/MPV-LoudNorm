#!/usr/bin/env python3
"""
LoudNorm settings window (opened from mpv, Shift+N by default).

Left: audio track, scanners, loudness targets and the mix levels, with a live
preview of the pan mix for the chosen track. Right: a top-down room showing
the speaker positions your system outputs; click the ones you actually have.

Prints one JSON line for main.lua: {"action": "apply", "stream": N} after
saving the settings, or {"action": "cancel"}.

Usage: loudnorm_gui.py --settings FILE [--stream N] [MEDIA]
"""

import argparse
import json
import math
import sys
from pathlib import Path

import loud_norm as ln

try:
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import ttk
except ImportError:
    print("LoudNorm: the settings window needs tkinter "
          "(Debian/Ubuntu: sudo apt install python3-tk)", file=sys.stderr)
    sys.exit(1)

# Top-down positions: (angle from straight ahead in degrees, distance factor)
ROOM_POS = {
    "FL": (-30, 1.0), "FC": (0, 1.0), "FR": (30, 1.0),
    "FLC": (-15, 1.0), "FRC": (15, 1.0),
    "SL": (-90, 1.0), "SR": (90, 1.0),
    "BL": (-145, 1.0), "BR": (145, 1.0), "BC": (180, 1.0),
    "LFE": (58, 1.25),
}
FULL_ROOM = ["FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"]   # when the system can't be asked

NAMES = {
    "FL": "Front left", "FR": "Front right", "FC": "Centre", "LFE": "Subwoofer (LFE)",
    "SL": "Side left", "SR": "Side right", "BL": "Back left", "BR": "Back right",
    "BC": "Back centre", "FLC": "Front left-of-centre", "FRC": "Front right-of-centre",
}
SHORT = {"FL": "L", "FR": "R", "FC": "C", "LFE": "SUB", "SL": "SL", "SR": "SR",
         "BL": "BL", "BR": "BR", "BC": "BC", "FLC": "LC", "FRC": "RC"}

LEVELS = [
    ("centre_level", "Centre → L/R", "when you have no centre speaker"),
    ("centre_extract", "L/R → centre", "when the source has no centre"),
    ("side_level", "Side surrounds → fronts", "when you have no side speakers"),
    ("back_level", "Back surrounds → fronts", "when you have no back speakers"),
    ("lfe_level", "LFE → mains", "when you have no subwoofer"),
]

# Colours
BG = "#f4f6f8"
FLOOR = "#e9edf2"
WALL = "#c3ccd6"
MUTED = "#6b7785"
TEXT = "#1f2933"
ACCENT = "#2563eb"
ACCENT_DARK = "#1d4ed8"
OFF_FILL = "#ffffff"
OFF_LINE = "#9aa5b1"
ERROR = "#b42318"

CANVAS_W, CANVAS_H = 400, 420


def track_label(s: dict) -> str:
    parts = [f"#{s['index']}"]
    if s["language"]:
        parts.append(s["language"])
    parts.append(s["layout"])
    parts.append(s["codec"])
    label = "  ".join(parts)
    if s["title"]:
        label += f"  — {s['title']}"
    if s["default"]:
        label += "  (default)"
    return label


def fmt_measurement(m) -> str:
    if not ln.is_complete(m):
        return "not measured yet"
    tp = m["input_tp"]
    tp_text = f"{tp:.1f}" if math.isfinite(tp) else "−∞"
    return f"{m['input_i']:.1f} LUFS · true peak {tp_text} dBTP".replace("-", "−")


class SettingsWindow:
    def __init__(self, root, settings_path, file, streams, current_index, system):
        self.root = root
        self.settings_path = settings_path
        self.file = file
        self.streams = streams
        self.s = ln.load_settings(settings_path)
        self.system_chans, self.system_desc = system
        self.result = {"action": "cancel"}
        self._refresh_pending = None

        sys_chans = self.system_chans or FULL_ROOM
        self.positions = [c for c in ln.order_channels(set(sys_chans) | set(self.s["speakers"]))
                          if c in ROOM_POS]
        self.selected = {c for c in self.s["speakers"] if c in self.positions}

        indices = [s["index"] for s in streams]
        self.stream_pos = indices.index(current_index) if current_index in indices else 0

        self._style()
        self._build()
        self._load_into_widgets(self.s)
        self.refresh()

    # ------------------------------------------------------------------ UI

    def _style(self):
        root = self.root
        root.configure(bg=BG)
        base = tkfont.nametofont("TkDefaultFont")
        base.configure(size=10)
        family = base.actual("family")
        # Desktops can scale fonts (e.g. 2x on a 4K screen) without telling Tk,
        # so size everything else from the measured text height.
        self.ui = max(1.0, base.metrics("linespace") / 18.0)
        self.u = lambda n: int(round(n * self.ui))
        # New fonts rather than base.copy(): copy() re-applies the desktop's
        # scaling to an already scaled size.
        self.font_small = tkfont.Font(family=family, size=9)
        self.font_bold = tkfont.Font(family=family, size=10, weight="bold")
        self.font_spk = tkfont.Font(family=family, size=9, weight="bold")
        self.font_mono = tkfont.Font(family="monospace", size=9)
        self.cw, self.ch = self.u(CANVAS_W), self.u(CANVAS_H)

        u = self.u
        st = ttk.Style(root)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=TEXT)
        for widget in ("TCheckbutton", "TRadiobutton"):
            st.configure(widget, indicatorsize=u(12), indicatormargin=(0, 0, u(5), 0))
            st.map(widget, background=[("active", BG), ("disabled", BG)])
        st.configure("TSpinbox", arrowsize=u(10))
        st.configure("TCombobox", arrowsize=u(12))
        st.configure("Horizontal.TScale", sliderlength=u(22), arrowsize=u(14))
        st.configure("TLabelframe", background=BG, bordercolor=WALL, relief="solid")
        st.configure("TLabelframe.Label", background=BG, foreground=TEXT, font=self.font_bold)
        st.configure("Muted.TLabel", foreground=MUTED, font=self.font_small)
        st.configure("Error.TLabel", foreground=ERROR)
        st.configure("Bold.TLabel", font=self.font_bold)
        st.configure("Accent.TButton", background=ACCENT, foreground="white",
                     bordercolor=ACCENT_DARK, focuscolor=ACCENT)
        st.map("Accent.TButton", background=[("active", ACCENT_DARK), ("disabled", WALL)])
        st.configure("Preset.TButton", padding=(u(6), u(2)))

    def _build(self):
        root = self.root
        outer = ttk.Frame(root, padding=self.u(12))
        outer.grid(sticky="nsew")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)

        left = ttk.Frame(outer)
        left.grid(row=0, column=0, sticky="nsew", padx=(self.u(0), self.u(12)))
        right = ttk.Frame(outer)
        right.grid(row=0, column=1, sticky="nsew")

        self._build_track(left)
        self._build_measure(left)
        self._build_loudness(left)
        self._build_mix(left)
        self._build_room(right)

        bottom = ttk.Frame(outer)
        bottom.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(self.u(12), self.u(0)))
        bottom.columnconfigure(0, weight=1)
        self.error_label = ttk.Label(bottom, text="", style="Error.TLabel")
        self.error_label.grid(row=0, column=0, sticky="w")
        ttk.Button(bottom, text="Defaults", command=self.defaults).grid(row=0, column=1, padx=self.u(4))
        ttk.Button(bottom, text="Cancel", command=self.cancel).grid(row=0, column=2, padx=self.u(4))
        ttk.Button(bottom, text="Apply", style="Accent.TButton",
                   command=self.apply).grid(row=0, column=3, padx=(self.u(4), self.u(0)))

        root.bind("<Escape>", lambda e: self.cancel())
        root.protocol("WM_DELETE_WINDOW", self.cancel)

    def _build_track(self, parent):
        box = ttk.LabelFrame(parent, text="Audio track", padding=self.u(8))
        box.grid(row=0, column=0, sticky="ew", pady=(self.u(0), self.u(8)))
        box.columnconfigure(1, weight=1)

        if self.file:
            ttk.Label(box, text=self.file.name, style="Muted.TLabel",
                      wraplength=self.u(400)).grid(row=0, column=0, columnspan=2, sticky="w", pady=(self.u(0), self.u(4)))
        self.track_var = tk.StringVar()
        values = [track_label(s) for s in self.streams] or ["No file loaded"]
        self.track_box = ttk.Combobox(box, textvariable=self.track_var, values=values,
                                      state="readonly" if self.streams else "disabled", width=52)
        self.track_box.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.track_box.current(self.stream_pos if self.streams else 0)
        self.track_box.bind("<<ComboboxSelected>>", lambda e: self.refresh())

        ttk.Label(box, text="Saved for this track and mix:", style="Muted.TLabel").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(self.u(6), self.u(0)))
        self.measure_labels = {}
        for r, name in enumerate(ln.SCANNERS, start=3):
            ttk.Label(box, text=f"{name}:").grid(row=r, column=0, sticky="w", padx=(self.u(8), self.u(6)))
            lbl = ttk.Label(box, text="")
            lbl.grid(row=r, column=1, sticky="w")
            self.measure_labels[name] = lbl

    def _build_measure(self, parent):
        box = ttk.LabelFrame(parent, text="Scanner", padding=self.u(8))
        box.grid(row=1, column=0, sticky="ew", pady=(self.u(0), self.u(8)))
        self.scan_vars = {}
        self.gain_from = tk.StringVar()
        self.gain_radios = {}
        ttk.Label(box, text="Measure with").grid(row=0, column=0, sticky="w")
        ttk.Label(box, text="Gain from").grid(row=1, column=0, sticky="w")
        for c, name in enumerate(ln.SCANNERS, start=1):
            var = tk.BooleanVar()
            self.scan_vars[name] = var
            ttk.Checkbutton(box, text=name, variable=var,
                            command=self._scanners_changed).grid(row=0, column=c, sticky="w", padx=self.u(8))
            rb = ttk.Radiobutton(box, text=name, value=name, variable=self.gain_from,
                                 command=self.refresh)
            rb.grid(row=1, column=c, sticky="w", padx=self.u(8))
            self.gain_radios[name] = rb
        ttk.Label(box, text="Both are measured in one pass and saved. ebur128 is much faster.",
                  style="Muted.TLabel").grid(row=2, column=0, columnspan=3, sticky="w", pady=(self.u(4), self.u(0)))

    def _build_loudness(self, parent):
        box = ttk.LabelFrame(parent, text="Loudness", padding=self.u(8))
        box.grid(row=2, column=0, sticky="ew", pady=(self.u(0), self.u(8)))
        self.target_var = tk.StringVar()
        self.tp_var = tk.StringVar()
        self.never_var = tk.BooleanVar()

        ttk.Label(box, text="Target").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(box, from_=-40, to=-5, increment=0.5, width=6,
                    textvariable=self.target_var).grid(row=0, column=1, padx=self.u(6))
        ttk.Label(box, text="LUFS").grid(row=0, column=2, sticky="w")
        ttk.Label(box, text="True-peak limit").grid(row=0, column=3, sticky="w", padx=(self.u(18), self.u(0)))
        ttk.Spinbox(box, from_=-9, to=0, increment=0.5, width=6,
                    textvariable=self.tp_var).grid(row=0, column=4, padx=self.u(6))
        ttk.Label(box, text="dBTP").grid(row=0, column=5, sticky="w")
        ttk.Checkbutton(box, text="Never turn down (leave louder audio as it is)",
                        variable=self.never_var).grid(row=1, column=0, columnspan=6,
                                                      sticky="w", pady=(self.u(6), self.u(0)))

    def _build_mix(self, parent):
        box = ttk.LabelFrame(parent, text="Mix to my speakers (pan)", padding=self.u(8))
        box.grid(row=3, column=0, sticky="ew")
        box.columnconfigure(1, weight=1)

        self.downmix_var = tk.BooleanVar()
        ttk.Checkbutton(box, text="Mix the source onto my speakers", variable=self.downmix_var,
                        command=self.refresh).grid(row=0, column=0, columnspan=3, sticky="w")

        self.level_vars = {}
        self.level_widgets = []
        for r, (key, label, hint) in enumerate(LEVELS, start=1):
            var = tk.DoubleVar()
            self.level_vars[key] = var
            name = ttk.Label(box, text=label)
            name.grid(row=r, column=0, sticky="w", pady=self.u(1))
            scale = ttk.Scale(box, from_=0.0, to=1.0, variable=var, length=self.u(170),
                              command=lambda v, k=key: self._level_moved(k))
            scale.grid(row=r, column=1, sticky="ew", padx=self.u(6))
            value = ttk.Label(box, width=5)
            value.grid(row=r, column=2, sticky="e")
            hint_lbl = ttk.Label(box, text=hint, style="Muted.TLabel")
            hint_lbl.grid(row=r, column=3, sticky="w", padx=(self.u(6), self.u(0)))
            self.level_widgets.append((key, name, scale, value, hint_lbl))

        self.normalize_var = tk.BooleanVar()
        ttk.Checkbutton(box, text="Normalise mixed channels (prevents clipping)",
                        variable=self.normalize_var,
                        command=self.refresh).grid(row=len(LEVELS) + 1, column=0,
                                                   columnspan=4, sticky="w", pady=(self.u(4), self.u(6)))

        self.preview_title = ttk.Label(box, text="", style="Bold.TLabel")
        self.preview_title.grid(row=len(LEVELS) + 2, column=0, columnspan=4, sticky="w")
        self.preview = tk.Text(box, height=4, width=60, wrap="char", font=self.font_mono,
                               relief="flat", background="#ffffff", foreground=TEXT,
                               highlightthickness=1, highlightbackground=WALL)
        self.preview.grid(row=len(LEVELS) + 3, column=0, columnspan=4, sticky="ew", pady=(self.u(2), self.u(0)))
        self.preview.configure(state="disabled")

    def _build_room(self, parent):
        box = ttk.LabelFrame(parent, text="My speakers", padding=self.u(8))
        box.grid(row=0, column=0, sticky="nsew")

        ttk.Label(box, text="Click the speakers you actually have.",
                  style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.canvas = tk.Canvas(box, width=self.cw, height=self.ch, bg=BG,
                                highlightthickness=0)
        self.canvas.grid(row=1, column=0, pady=(self.u(4), self.u(2)))
        self.hover_label = ttk.Label(box, text=" ", style="Muted.TLabel")
        self.hover_label.grid(row=2, column=0, sticky="w")

        if self.system_chans:
            sys_text = f"System output: {ln.layout_name(self.system_chans)} — {self.system_desc}"
        else:
            sys_text = f"System output: unknown ({self.system_desc}); showing a 7.1 room"
        ttk.Label(box, text=sys_text, style="Muted.TLabel",
                  wraplength=self.cw).grid(row=3, column=0, sticky="w", pady=(self.u(4), self.u(0)))
        self.selected_label = ttk.Label(box, text="", style="Bold.TLabel", wraplength=self.cw)
        self.selected_label.grid(row=4, column=0, sticky="w", pady=(self.u(2), self.u(6)))

        presets = ttk.Frame(box)
        presets.grid(row=5, column=0, sticky="w")
        ttk.Label(presets, text="Presets:").grid(row=0, column=0, padx=(self.u(0), self.u(4)))
        for c, (name, chans) in enumerate(self._presets(), start=1):
            ttk.Button(presets, text=name, style="Preset.TButton", width=4,
                       command=lambda ch=chans: self.set_speakers(ch)).grid(row=0, column=c, padx=self.u(2))

    def _presets(self):
        pos = set(self.positions)
        surround = ["SL", "SR"] if {"SL", "SR"} <= pos else ["BL", "BR"]
        candidates = [
            ("2.0", ["FL", "FR"]),
            ("2.1", ["FL", "FR", "LFE"]),
            ("3.0", ["FL", "FR", "FC"]),
            ("3.1", ["FL", "FR", "FC", "LFE"]),
            ("5.1", ["FL", "FR", "FC", "LFE"] + surround),
            ("7.1", ["FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"]),
            ("All", list(self.positions)),
        ]
        out, seen = [], set()
        for name, chans in candidates:
            key = frozenset(chans)
            if set(chans) <= pos and key not in seen:
                seen.add(key)
                out.append((name, chans))
        return out

    # --------------------------------------------------------------- room

    def draw_room(self):
        c = self.canvas
        c.delete("all")
        k = self.ui
        W, H = self.cw, self.ch
        c.create_rectangle(16 * k, 16 * k, W - 16 * k, H - 16 * k, fill=FLOOR, outline=WALL,
                           width=2 * k)
        c.create_rectangle(W / 2 - 90 * k, 24 * k, W / 2 + 90 * k, 31 * k, fill="#4b5563",
                           outline="")
        c.create_text(W / 2, 44 * k, text="screen", fill=MUTED, font=self.font_small)

        cx, cy = W / 2, H / 2 + 15 * k
        c.create_oval(cx - 20 * k, cy - 20 * k, cx + 20 * k, cy + 20 * k, fill="#dde3ea",
                      outline=WALL, width=k, tags=("you",))
        c.create_text(cx, cy, text="you", fill=MUTED, font=self.font_small, tags=("you",))

        R, r = 140 * k, 24 * k
        for ch in self.positions:
            ang, dist = ROOM_POS[ch]
            x = cx + R * dist * math.sin(math.radians(ang))
            y = cy - R * dist * math.cos(math.radians(ang))
            on = ch in self.selected
            in_system = not self.system_chans or ch in self.system_chans
            tags = ("spk", f"spk:{ch}")
            fill, line, text = (ACCENT, ACCENT_DARK, "white") if on else (OFF_FILL, OFF_LINE, MUTED)
            dash = () if in_system else (int(4 * k), int(3 * k))
            if on:   # a faint line from the listener to each selected speaker
                c.create_line(cx, cy, x, y, fill="#bfd0f5", width=2 * k)
            if ch == "LFE":
                c.create_rectangle(x - r * 1.1, y - r * 0.8, x + r * 1.1, y + r * 0.8, fill=fill,
                                   outline=line, width=2 * k, dash=dash, tags=tags)
            else:
                c.create_oval(x - r, y - r, x + r, y + r, fill=fill, outline=line, width=2 * k,
                              dash=dash, tags=tags)
            c.create_text(x, y, text=SHORT[ch], fill=text, font=self.font_spk, tags=tags)
        c.tag_raise("you")
        c.tag_raise("spk")

        c.tag_bind("spk", "<Enter>", self._hover)
        c.tag_bind("spk", "<Leave>", lambda e: (c.configure(cursor=""),
                                                self.hover_label.configure(text=" ")))
        c.tag_bind("spk", "<Button-1>", self._click)

    def _speaker_at(self, event):
        for item in self.canvas.find_withtag("current"):
            for tag in self.canvas.gettags(item):
                if tag.startswith("spk:"):
                    return tag[4:]
        return None

    def _hover(self, event):
        ch = self._speaker_at(event)
        if not ch:
            return
        self.canvas.configure(cursor="hand2")
        state = "selected" if ch in self.selected else "not selected"
        extra = "" if not self.system_chans or ch in self.system_chans \
            else " — not in your system's output"
        self.hover_label.configure(text=f"{NAMES[ch]} ({state}){extra}")

    def _click(self, event):
        ch = self._speaker_at(event)
        if ch:
            self.toggle_speaker(ch)
            self._hover(event)

    def toggle_speaker(self, ch):
        self.selected.symmetric_difference_update({ch})
        self.refresh()

    def set_speakers(self, chans):
        self.selected = {c for c in chans if c in self.positions}
        self.refresh()

    # ------------------------------------------------------------ settings

    def _load_into_widgets(self, s):
        for name, var in self.scan_vars.items():
            var.set(name in s["scanners"])
        self.gain_from.set(s["gain_from"])
        self.target_var.set(f"{s['target_i']:g}")
        self.tp_var.set(f"{s['tp_limit']:g}")
        self.never_var.set(s["never_attenuate"])
        self.downmix_var.set(s["downmix"])
        for key, var in self.level_vars.items():
            var.set(s[key])
        self.normalize_var.set(s["normalize"])
        self.selected = {c for c in s["speakers"] if c in self.positions}

    def _scanners_changed(self):
        chosen = [n for n in ln.SCANNERS if self.scan_vars[n].get()]
        if chosen and self.gain_from.get() not in chosen:
            self.gain_from.set(chosen[0])
        self.refresh()

    def _level_moved(self, key):
        self.level_vars[key].set(round(self.level_vars[key].get(), 2))
        self.refresh()

    def current_settings(self, strict=True) -> dict:
        """Settings from the widgets. strict: raise ValueError on bad input."""
        s = dict(self.s)
        scanners = [n for n in ln.SCANNERS if self.scan_vars[n].get()]
        if strict and not scanners:
            raise ValueError("Pick at least one scanner.")
        if strict and not self.selected:
            raise ValueError("Pick at least one speaker.")
        s["scanners"] = scanners or self.s["scanners"]
        s["gain_from"] = self.gain_from.get() if self.gain_from.get() in s["scanners"] \
            else s["scanners"][0]
        s["speakers"] = ln.order_channels(self.selected) or self.s["speakers"]

        for key, var, low, high, what in (("target_i", self.target_var, -70, -5, "Target"),
                                          ("tp_limit", self.tp_var, -9, 0, "True-peak limit")):
            try:
                value = float(var.get())
                if not low <= value <= high:
                    raise ValueError
                s[key] = value
            except ValueError:
                if strict:
                    raise ValueError(f"{what} must be a number from {low} to {high}.") from None
        s["never_attenuate"] = self.never_var.get()
        s["downmix"] = self.downmix_var.get()
        for key, var in self.level_vars.items():
            s[key] = round(var.get(), 2)
        s["normalize"] = self.normalize_var.get()
        return s

    def current_stream(self):
        if not self.streams:
            return None
        return self.streams[self.track_box.current()]

    # -------------------------------------------------------------- refresh

    def refresh(self):
        """Redraw after a change (coalesced, so dragging a slider stays smooth)."""
        if self._refresh_pending is None:
            self._refresh_pending = self.root.after(30, self._do_refresh)

    def _do_refresh(self):
        self._refresh_pending = None
        s = self.current_settings(strict=False)
        self.draw_room()

        chans = ln.order_channels(self.selected)
        if chans:
            names = ", ".join(SHORT[c] for c in chans)
            self.selected_label.configure(text=f"Selected: {ln.layout_name(chans)}  ({names})")
        else:
            self.selected_label.configure(text="Selected: nothing — pick at least one speaker")

        for name, rb in self.gain_radios.items():
            rb.configure(state="normal" if self.scan_vars[name].get() else "disabled")

        mix_on = self.downmix_var.get()
        for key, name, scale, value, hint in self.level_widgets:
            value.configure(text=f"{self.level_vars[key].get():.2f}")
            scale.state(["!disabled"] if mix_on else ["disabled"])
            name.state(["!disabled"] if mix_on else ["disabled"])

        stream = self.current_stream()
        if stream is None:
            pan = ""
            self.preview_title.configure(text="Mix preview (no file loaded)")
            self._set_preview("")
            for lbl in self.measure_labels.values():
                lbl.configure(text="—")
            return

        pan = ln.build_pan(stream["source"], s) if chans else ""
        target = ln.layout_name(chans) if chans else "?"
        if not mix_on:
            self.preview_title.configure(text=f"Mix preview: {stream['layout']} played as is")
            self._set_preview("No pan filter: mpv and your system do any mixing.")
        elif pan:
            self.preview_title.configure(text=f"Mix preview: {stream['layout']} → {target}")
            self._set_preview(pan)
        else:
            self.preview_title.configure(text=f"Mix preview: {stream['layout']} → {target}")
            self._set_preview("No mixing needed: the track already matches your speakers.")

        saved = ln.saved_measurements(self.file, self.streams, stream, pan)
        for name, lbl in self.measure_labels.items():
            lbl.configure(text=fmt_measurement(saved.get(name)))

    def _set_preview(self, text):
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", text)
        self.preview.configure(state="disabled")

    # -------------------------------------------------------------- actions

    def defaults(self):
        self._load_into_widgets(ln.load_settings(None))
        self.error_label.configure(text="")
        self.refresh()

    def apply(self):
        try:
            s = self.current_settings(strict=True)
        except ValueError as e:
            self.error_label.configure(text=str(e))
            return
        if not ln.save_settings(self.settings_path, s):
            self.error_label.configure(text=f"Couldn't save {self.settings_path}")
            return
        stream = self.current_stream()
        self.result = {"action": "apply", "stream": stream["index"] if stream else None}
        self.root.destroy()

    def cancel(self):
        self.result = {"action": "cancel"}
        self.root.destroy()


def show_window(settings_path, file, stream_index):
    streams = []
    note = None
    if file:
        try:
            streams = ln.probe_streams(file)
        except ln.ScanError as e:
            note = str(e)
    system = ln.system_speakers()

    root = tk.Tk()
    title = "LoudNorm settings" + (f" — {file.name}" if file else "")
    root.title(title)
    root.resizable(False, False)
    win = SettingsWindow(root, settings_path, file, streams, stream_index, system)
    if note:
        win.error_label.configure(text=note)

    # Centre on screen and come to the front, even over a fullscreen mpv.
    root.update_idletasks()
    w, h = root.winfo_reqwidth(), root.winfo_reqheight()
    x = max((root.winfo_screenwidth() - w) // 2, 0)
    y = max((root.winfo_screenheight() - h) // 3, 0)
    root.geometry(f"+{x}+{y}")
    root.attributes("-topmost", True)
    root.after(100, root.focus_force)
    return root, win


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="LoudNorm settings window.")
    parser.add_argument("file", type=Path, nargs="?", help="media file being played")
    parser.add_argument("--settings", required=True, help="settings JSON to edit")
    parser.add_argument("--stream", type=int, default=None, help="ffmpeg index of the playing track")
    args = parser.parse_args(argv)

    file = args.file if args.file and args.file.is_file() else None
    root, win = show_window(args.settings, file, args.stream)
    root.mainloop()
    print(json.dumps(win.result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
