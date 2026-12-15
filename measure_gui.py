#!/usr/bin/env python3
"""
Bench instrument GUI for:
  Siglent SPD3303X-E (PSU), Siglent SDM3045X (DMM),
  Siglent SDG1032X (generator), Tektronix TDS202B or Siglent SDS1202X-E (scope)

Needs measure_automation.py in the same folder (it provides the instrument classes).

Install:  pip install pyvisa numpy matplotlib
          plus a VISA backend: NI-VISA (recommended) or  pip install pyvisa-py pyusb
Run:      python measure_gui.py

Start on the "Connection" tab: press "Scan & auto-detect", then "Connect all".
Addresses are remembered in gui_config.json next to this file.
"""
import textwrap
import csv
import functools
import json
import math
import os
import queue
import re
import threading
import time
from datetime import datetime

import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from tkinter import colorchooser

try:
    import numpy as np
    import pyvisa
    import matplotlib
    matplotlib.use("TkAgg")
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
except ImportError as e:
    raise SystemExit(f"Missing package: {e.name}\nInstall with: pip install pyvisa numpy matplotlib")

import measure_automation as ma
import instrument_profiles as P


class TreeTip:
    """Pop-up with the full text of the row under the mouse (the columns are too narrow for long texts)."""

    def __init__(self, tree, text_for):
        self.tree, self.text_for = tree, text_for
        self.tip = None
        self.job = None
        self.last = None
        tree.bind("<Motion>", self.motion, add="+")
        tree.bind("<Leave>", self.leave, add="+")
        tree.bind("<ButtonPress>", self.leave, add="+")
        tree.bind("<MouseWheel>", self.leave, add="+")

    def motion(self, ev):
        iid = self.tree.identify_row(ev.y)
        if iid == self.last:
            return
        self.hide()
        self.last = iid
        if iid:
            self.job = self.tree.after(400, lambda: self.show(iid, ev.x_root, ev.y_root))

    def show(self, iid, x, y):
        text = self.text_for(iid)
        if not text:
            return
        self.tip = tk.Toplevel(self.tree)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x + 14}+{y + 18}")
        tk.Label(self.tip, text=text, justify="left", background="#ffffe1", foreground="black", relief="solid",
                 borderwidth=1, wraplength=560, padx=6, pady=4).pack()

    def hide(self):
        if self.job:
            self.tree.after_cancel(self.job)
            self.job = None
        if self.tip:
            self.tip.destroy()
            self.tip = None

    def leave(self, *_):
        self.hide()
        self.last = None


class InfoToolbar(NavigationToolbar2Tk):
    """Matplotlib toolbar whose save icon calls our own 'save picture with info' function."""
    on_save = None

    def save_figure(self, *args):
        if self.on_save is not None:
            self.on_save()
        else:
            super().save_figure(*args)

CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gui_config.json")

INSTRUMENTS = [
    ("psu", "SPD3303X-E power supply", ma.SPD3303X),
    ("dmm", "SDM3045X multimeter", ma.SDM3045X),
    ("gen", "SDG1032X generator", ma.SDG1032X),
    ("scope", "Scope (Tektronix TDS / Siglent SDS)", ma.TDS202B),
]
NAMES = {k: label for k, label, _ in INSTRUMENTS}

GEN_FUNITS = {"Hz": 1.0, "kHz": 1e3, "MHz":1e6}

SCOPE_MEAS = list(P.SCOPE_MEAS_ALL)
SCOPE_DEFAULT_SLOTS = [(1, "PK2pk"), (1, "FREQuency"), (1, "CRMs"), (2, "PK2pk"), (2, "CRMs")]


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def eng(x, unit, precision=5):
    """Format a number with an SI prefix."""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    if abs(x) >= 9e37:
        return "overload"
    if unit.startswith("°"):   # degrees: no SI prefix
        return f"{x:.5g} {unit}"
    if x == 0:
        return f"0 {unit}"
    for scale, p in [(1e9, "G"), (1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n")]:
        if abs(x) >= scale:
            return f"{x / scale:.{precision}g} {p}{unit}"
    return f"{x:.3g} {unit}"


def num(var, name, lo=None, hi=None, si=False):
    """Read a float from a Tk variable (accepts a decimal comma)."""
    raw = str(var.get()).strip().replace(",", ".")
    try:
        x = parse_si(raw) if si else float(raw)
    except ValueError:
        raise ValueError(f"{name}: '{raw}' is not a number")
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        raise ValueError(f"{name}: must be between {lo} and {hi}")
    return x


def ui_guard(fn):
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        try:
            return fn(self, *a, **k)
        except (ValueError, RuntimeError) as e:
            messagebox.showerror("Cannot do that", str(e))
    return wrapper


# ----------------------------------------------------------------------------
# scope setup lists, SI parsing, plot rendering (shared by the screen and the saved pictures)
# ----------------------------------------------------------------------------
VDIV_STEPS = [0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000]
VDIV_LABELS = [eng(v, "V") for v in VDIV_STEPS]
VDIV_BY_LABEL = dict(zip(VDIV_LABELS, VDIV_STEPS))
TDIV_STEPS = sorted(
    tv for e in range(-9, 2) for m in (1, 2.5, 5)
    if 5e-9 <= (tv := float(f"{m * 10.0 ** e:.3g}")) <= 50)
TDIV_LABELS = [eng(v, "s") for v in TDIV_STEPS]
TDIV_BY_LABEL = dict(zip(TDIV_LABELS, TDIV_STEPS))


def nearest_label(steps, labels, x):
    if not x or x <= 0:
        return labels[0]
    i = min(range(len(steps)), key=lambda k: abs(math.log(steps[k] / x)))
    return labels[i]


def var_values(var, app):
    """Values of the combobox that owns this variable (used to restore the scope's own spelling)."""
    for cb in app.trigger_cbs:
        if cb[0] is var:
            return list(cb[1]["values"])
    return []


def lookup(mapping, var, name):
    try:
        return mapping[var.get()]
    except KeyError:
        raise ValueError(f"{name}: pick a value from the list")


_SI = {"": 1.0, "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9}
_SI_RE = re.compile(
    r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([pnuµmkMG]?)\s*"
    r"(?:[sS]|[hH][zZ]|[vV]|[dD][bB])?\s*$"
)


def parse_si(text):
    """Parse SI values such as '1.5 ms', '2 kHz', '300 mV', or '12,5'."""
    m = _SI_RE.match(str(text).replace(",", "."))
    if not m:
        raise ValueError(f"'{text}' is not a number")
    return float(m.group(1)) * _SI[m.group(2)]


def fmt(x, unit):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    if unit == "dB":
        return f"{x:.2f} dB"
    return eng(x, unit, precision=3)


def fmt_fine(x, unit, dec=3):
    """Fixed number of decimals (so every digit can be scrolled): '1.200 ms', '-12.34 dB'."""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    if unit == "dB":
        return f"{x:.{dec - 1}f} dB"
    if x == 0:
        return f"{0:.{dec}f} {unit}"
    for scale, p in [(1e9, "G"), (1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n")]:
        if abs(x) >= scale or scale == 1e-9:
            return f"{x / scale:.{dec}f} {p}{unit}"


_NUMTXT = re.compile(r"^(\s*[-+]?)(\d*)([.,]?)(\d*)(.*)$")


def _unit_scale(text):
    """Multiplier of the prefix in a text like '1.2 ms' (1e-3); 1 if it cannot be read."""
    rest = _NUMTXT.match(text).group(5)
    try:
        return parse_si("1" + rest)
    except ValueError:
        return 1.0


def digit_exponent(text, idx):
    """Power of ten of the digit at character position idx in '12.345 ms' (None if that is not a digit)."""
    pre, ip, dot, fp, _ = _NUMTXT.match(text).groups()
    s0 = len(pre)
    d = s0 + len(ip)
    if s0 <= idx < d:
        return d - idx - 1
    if dot and d < idx <= d + len(fp):
        return -(idx - d)
    return None


def digit_index(text, exp):
    """Character position of the digit with weight 10**exp (clamped to the digits that exist)."""
    pre, ip, dot, fp, _ = _NUMTXT.match(text).groups()
    if not (ip or fp):
        return None
    s0 = len(pre)
    d = s0 + len(ip)
    if exp >= 0:
        return max(s0, d - 1 - exp) if ip else d + 1
    return d + min(-exp, len(fp)) if fp else max(s0, d - 1)


def wheel_step(text, exp, direction):
    """Raise (+1) or lower (-1) the digit of weight 10**exp in '12.345 ms'; decimals and unit stay."""
    pre, ip, dot, fp, rest = _NUMTXT.match(text).groups()
    val = float(f"{pre.strip()}{ip or '0'}.{fp or '0'}")
    return f"{val + direction * 10.0 ** exp:.{len(fp)}f}{rest}"


def pick_panel(ctx, src):
    """Which plot panel the cursors live on: the FFT panel for MATH+FFT, else the time panel."""
    panels = ctx["panels"]
    want = "fft" if (src == "MATH" and "fft" in panels) else "time"
    if want not in panels:
        want = next(iter(panels))
    return panels[want], want


def cursor_defaults(pn):
    ax = pn["ax"]
    xl = [v / pn["xscale"] for v in ax.get_xlim()]
    yl = ax.get_ylim()
    return {"x1": xl[0] + 0.25 * (xl[1] - xl[0]), "x2": xl[0] + 0.75 * (xl[1] - xl[0]),
            "y1": yl[0] + 0.25 * (yl[1] - yl[0]), "y2": yl[0] + 0.75 * (yl[1] - yl[0])}


def draw_cursors(pn, cur, mode):
    """Draw the cursor lines on the panel's axes; returns the artists by key."""
    ax, xs = pn["ax"], pn["xscale"]
    xl, yl = ax.get_xlim(), ax.get_ylim()
    xn = "T" if pn["xunit"] == "s" else "F"
    yn = "V" if pn["yunit"] == "V" else "L"
    arts = {}
    if mode in ("Time", "Both"):
        for k, col in (("x1", "tab:red"), ("x2", "tab:purple")):
            arts[k] = ax.axvline(cur[k] * xs, color=col, ls="--", lw=1.1)
            arts["lbl_" + k] = ax.text(cur[k] * xs, 0.98, f" {xn}{k[1]}", color=col, fontsize=8, ha="left",
                                       va="top", transform=ax.get_xaxis_transform(), clip_on=True)
    if mode in ("Voltage", "Both"):
        for k, col in (("y1", "tab:brown"), ("y2", "tab:olive")):
            arts[k] = ax.axhline(cur[k], color=col, ls=":", lw=1.1)
            arts["lbl_" + k] = ax.text(0.01, cur[k], f"{yn}{k[1]}", color=col, fontsize=8, ha="left",
                                       va="bottom", transform=ax.get_yaxis_transform(), clip_on=True)
    ax.set_xlim(xl)
    ax.set_ylim(yl)
    return arts


def cursor_readout(pn, cur, mode, src):
    """Text lines describing the cursor positions and the signal values under them."""
    xu, yu = pn["xunit"], pn["yunit"]
    xn = "T" if xu == "s" else "F"
    yn = "V" if yu == "V" else "L"
    lines = []
    if mode in ("Time", "Both"):
        x1, x2 = cur["x1"], cur["x2"]
        dx = x2 - x1
        lines.append(f"{xn}1 = {fmt(x1, xu)}   {xn}2 = {fmt(x2, xu)}")
        d = f"Δ{xn} = {fmt(dx, xu)}"
        if xu == "s" and dx != 0:
            d += f"   1/Δ{xn} = {fmt(1 / abs(dx), 'Hz')}"
        lines.append(d)
        ser = pn["series"].get(src)
        if ser is not None:
            xs_, ys_ = ser
            y1 = float(np.interp(x1, xs_, ys_))
            y2 = float(np.interp(x2, xs_, ys_))
            lines.append(f"{src} @{xn}1 = {fmt(y1, yu)}   @{xn}2 = {fmt(y2, yu)}")
            lines.append(f"Δ{src} = {fmt(y2 - y1, yu)}")
        else:
            lines.append(f"({src} is not in this capture)")
    if mode in ("Voltage", "Both"):
        y1, y2 = cur["y1"], cur["y2"]
        lines.append(f"{yn}1 = {fmt(y1, yu)}   {yn}2 = {fmt(y2, yu)}")
        lines.append(f"Δ{yn} = {fmt(y2 - y1, yu)}")
    return lines

SDS_PRESET = "Siglent SDS (geel / magenta)"
TDS_PRESET = "Tektronix TDS (geel / cyaan)"
CUSTOM = "Eigen"
COLOR_PRESETS = {
    SDS_PRESET: {1: "#FFD700", 2: "#FF00FF", "MATH": "#00D000"},
    TDS_PRESET: {1: "#FFD700", 2: "#00E5FF", "MATH": "#FF4040"},
    "Standaard (oranje / blauw)": {1: "#FF7F0E", 2: "#1F77B4", "MATH": "#2CA02C"},
}
WAVE_COLORS = dict(COLOR_PRESETS[SDS_PRESET])   # wordt aangepast door het Display-menu
WAVE_STYLE = {"dark": True}


def style_axes(ax):
    """Zwarte achtergrond met donkere rasterlijnen, zoals een scope (alleen als dat aan staat)."""
    if not WAVE_STYLE["dark"]:
        return
    ax.set_facecolor("black")
    ax.grid(True, color="#606060", alpha=0.6)
    for sp in ax.spines.values():
        sp.set_color("#808080")
    leg = ax.get_legend()
    if leg:
        leg.get_frame().set_facecolor("black")
        leg.get_frame().set_edgecolor("#808080")
        for t in leg.get_texts():
            t.set_color("white")

def cursor_link(pn, cur, key, src):
    """Keep an X/Y cursor pair on the selected waveform."""
    series = pn["series"].get(src)
    if series is None:
        return
    xs, ys = (np.asarray(values, dtype=float) for values in series)
    if len(xs) != len(ys):
        return
    finite = np.isfinite(xs) & np.isfinite(ys)
    xs, ys = xs[finite], ys[finite]
    if not len(xs):
        return
    pair = key[1]
    if key[0] == "x":
        cur["y" + pair] = float(np.interp(cur[key], xs, ys))
        return

    target, near_x = cur[key], cur["x" + pair]
    crossings = []
    for i in range(len(xs) - 1):
        x0, x1, y0, y1 = xs[i], xs[i + 1], ys[i], ys[i + 1]
        if y0 == y1:
            if target == y0:
                crossings.append(min(max(near_x, min(x0, x1)), max(x0, x1)))
        elif min(y0, y1) <= target <= max(y0, y1):
            crossings.append(x0 + (target - y0) * (x1 - x0) / (y1 - y0))
    if crossings:
        cur["x" + pair] = float(min(crossings, key=lambda x: abs(x - near_x)))
    else:
        cur["x" + pair] = float(xs[int(np.argmin(np.abs(ys - target)))])


def render_wave(fig, data, math_kind=None, rect=(0, 0, 1, 1)):
    """Draw captured waveforms (and FFT) on any Figure. Returns a context describing the panels."""
    fig.clear()
    chans = {k: v for k, v in data.items() if k != "MATH"}
    math_ = data.get("MATH")
    fft = math_ is not None and math_kind == "FFT"
    ax = axf = None
    if fft and chans:
        ax, axf = fig.add_subplot(211), fig.add_subplot(212)
    elif fft:
        axf = fig.add_subplot(111)
    else:
        ax = fig.add_subplot(111)
    panels = {}
    if ax is not None:
        series = {f"CH{ch}": v for ch, v in chans.items()}
        if math_ is not None and not fft:
            series["MATH"] = math_
        tmax = max(t[-1] for t, _ in series.values())
        scale, unit = next(((sc, u) for lim, sc, u in
                            [(1, 1, "s"), (1e-3, 1e3, "ms"), (1e-6, 1e6, "µs"), (0, 1e9, "ns")]
                            if tmax >= lim))
        for ch, (t, v) in chans.items():
            ax.plot(t * scale, v, label=f"CH{ch}", color=WAVE_COLORS[ch], lw=1.2)
        if math_ is not None and not fft:
            ax.plot(math_[0] * scale, math_[1], label="Math", color=WAVE_COLORS["MATH"], lw=1.2)
        ax.set_xlabel(f"Time ({unit})")
        ax.set_ylabel("Voltage (V)")
        ax.grid(True, alpha=0.3)
        ax.legend(loc="upper right")
        style_axes(ax)
        panels["time"] = {"ax": ax, "xscale": scale, "xunit": "s", "yunit": "V", "series": series}
    if axf is not None:
        f, db = math_
        fmax = f[-1] if len(f) else 0
        fscale, funit = (1, "Hz") if fmax < 1e3 else (1e-3, "kHz") if fmax < 1e6 else (1e-6, "MHz")
        axf.plot(f * fscale, db, color=WAVE_COLORS["MATH"], lw=1.2)
        axf.set_xlabel(f"Frequency ({funit})")
        axf.set_ylabel("FFT level (dB)")
        axf.grid(True, alpha=0.3)
        style_axes(axf)
        panels["fft"] = {"ax": axf, "xscale": fscale, "xunit": "Hz", "yunit": "dB", "series": {"MATH": (f, db)}}
    fig.tight_layout(rect=rect)
    return {"panels": panels}


def render_sweep(fig, kind, rows, rect=(0, 0, 1, 1)):
    fig.clear()
    ax = fig.add_subplot(111)
    ax.grid(True, alpha=0.3)
    ax2 = ax.twinx()
    x = [r[0] for r in rows]
    if kind == "psu":
        y = [r[2] if not math.isnan(r[2]) else r[1] for r in rows]
        ax.plot(x, y, "o-", color="tab:blue")
        ax.set_xlabel("Set voltage (V)")
        ax.set_ylabel("Measured voltage (V)", color="tab:blue")
        ax2.plot(x, [r[3] for r in rows], "s--", color="tab:red")
        ax2.set_ylabel("Current (A)", color="tab:red")
    else:
        ax.semilogx(x, [r[3] for r in rows], "o-", color="tab:blue")
        ax.set_xlabel("Frequency (Hz)")
        ax.set_ylabel("Gain (dB)", color="tab:blue")
        ax2.semilogx(x, [r[4] for r in rows], "s--", color="tab:red")
        ax2.set_ylabel("Phase (deg)", color="tab:red")
    fig.tight_layout(rect=rect)


def draw_info(fig, title, columns, top=0.27):
    """Info block under the plot: columns = [(heading, [lines]), ...]."""
    fig.text(0.5, 0.99, title, ha="center", va="top", fontsize=13, weight="bold")
    fig.add_artist(Line2D([0.02, 0.98], [top + 0.012, top + 0.012], transform=fig.transFigure,
                          color="gray", lw=0.6))
    n = len(columns)
    for i, (head, lines) in enumerate(columns):
        x = 0.02 + i * (0.96 / n)
        fig.text(x, top, head, ha="left", va="top", fontsize=9, weight="bold")
        fig.text(x, top - 0.028, "\n".join(lines), ha="left", va="top", fontsize=7.2,
                 family="monospace", linespacing=1.35)

CAP_ITEMS = [
    ("idn", "Scope-model"), ("time", "Datum en tijd"), ("timebase", "Time/div en H-positie"),
    ("channels", "Kanalen (V/div, coupling, probe)"), ("trigger", "Trigger"),
    ("acquire", "Acquire-modus"), ("math", "Math / FFT"), ("points", "Aantal punten"),
    ("cursors", "Cursors"), ("meas", "Metingen (laatst gelezen)"),
    ("psu", "Voeding"), ("gen", "Generator"), ("dmm", "Multimeter"),
]
CAP_FORMATS = {
    "Word staand (16 cm breed)": dict(w=6.3, plot_h=3.8, fs=7.5, ncol=2, dpi=200),
    "Breed (scherm / liggend)": dict(w=12.0, plot_h=5.5, fs=8.5, ncol=3, dpi=150),
}


def info_columns(blocks, ncol, width):
    """Verdeel de blokken (kop, regels) over ncol kolommen en breek lange regels af."""
    cols = [[] for _ in range(ncol)]
    for head, lines in blocks:
        wrapped = [t for line in lines for t in (textwrap.wrap(line, width, subsequent_indent="  ") or [""])]
        tgt = min(cols, key=len)
        if tgt:
            tgt.append("")
        tgt.append(f"[{head}]")
        tgt += wrapped
    return cols


def draw_caption(fig, title, cols, fs, bottom):
    """Titel bovenaan en de bijschriftkolommen onder het plot (bottom = hoogte van het plot in figuurfractie)."""
    figh = fig.get_figheight()
    fig.text(0.5, 1 - 0.06 / figh, title, ha="center", va="top", fontsize=fs + 4, weight="bold")
    if not cols or not any(cols):
        return
    fig.add_artist(Line2D([0.02, 0.98], [bottom, bottom], transform=fig.transFigure, color="gray", lw=0.6))
    n = len(cols)
    for i, c in enumerate(cols):
        fig.text(0.02 + i * (0.96 / n), bottom - 0.08 / figh, "\n".join(c), ha="left", va="top",
                 fontsize=fs, family="monospace", linespacing=1.35)

# ----------------------------------------------------------------------------
# application
# ----------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Bench instruments")
        self.geometry("1200x840")

        self.rm = None
        self.dev = {}
        self.locks = {k: threading.Lock() for k, _, _ in INSTRUMENTS}
        self.q = queue.Queue()
        self.stop_evt = threading.Event()
        self.sweep_running = False
        self.last_wave = None
        self.last_math_kind = None
        self.last_info = {}
        self.plot_ctx = None
        self.cur, self.cur_lines, self._drag, self.cur_panel_name = {}, {}, None, None
        self.applied, self.idns = {}, {}
        self.sweep_meta, self.last_sweep_rows, self.sweep_total = None, [], 0
        self._reset_settings = False
        # every supported instrument, for the closed "All supported instruments" list on the Instruments tab
        self.all_profiles = {
            "all_psu": P.default_profile("psu"), "all_dmm": P.default_profile("dmm"),
            "all_gen": P.default_profile("gen"),
            "all_tds": P.identify("TEKTRONIX,TDS 2002B,,", "scope"),
            "all_sds": P.identify("Siglent Technologies,SDS1202X-E,,", "scope")}
        self.all_kind = {"all_psu": "psu", "all_dmm": "dmm", "all_gen": "gen", "all_tds": "scope",
                         "all_sds": "scope"}
        self.all_label = {"all_psu": "Power supply", "all_dmm": "Multimeter", "all_gen": "Generator",
                          "all_tds": "Scope", "all_sds": "Scope"}
        for rp in self.all_profiles.values():
            rp["idn"] = ""
        self.profiles = {k: P.default_profile(k) for k, _, _ in INSTRUMENTS}
        self.verified = {}          # kind -> {capability id: (True / False / None, detail)}
        self.verified_store = {}    # saved in gui_config.json, key "kind|model|serial"
        self.dmm_sig = None         # the DMM commands last sent (so they are only re-sent when they change)
        self.dmm_stat = None
        self.con_history, self.con_pos = [], 0

        self.addr = dict(ma.RESOURCES)
        self.saved = {}
        self.persist = {}
        try:
            with open(CONFIG) as f:
                raw = json.load(f)
            self.addr.update({k: raw[k] for k in self.addr if isinstance(raw.get(k), str)})
            if isinstance(raw.get("settings"), dict):
                self.saved = raw["settings"]
            if isinstance(raw.get("verified"), dict):
                self.verified_store = raw["verified"]
        except Exception:
            pass

        self.status = tk.StringVar(value="Ready")
        ttk.Label(self, textvariable=self.status, relief="sunken", anchor="w").pack(side="bottom", fill="x")

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        tabs = {}
        for name in ("Connection", "Instruments", "Power supply", "Multimeter", "Generator", "Scope", "Sweeps",
                     "Console"):
            f = ttk.Frame(nb, padding=10)
            nb.add(f, text=name)
            tabs[name] = f

        self.build_conn(tabs["Connection"])
        self.build_inst(tabs["Instruments"])
        self.build_psu(tabs["Power supply"])
        self.build_dmm(tabs["Multimeter"])
        self.build_gen(tabs["Generator"])
        self.build_scope(tabs["Scope"])
        self.build_sweeps(tabs["Sweeps"])
        self.build_console(tabs["Console"])
        for k, _, _ in INSTRUMENTS:
            self.apply_profile(k)
        self.refresh_caps_view()

        self.after(50, self.pump)
        self.after(30000, self.autosave)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------------- plumbing ----------------
    def pump(self):
        while True:
            try:
                fn = self.q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as e:
                self.set_status(f"UI error: {e}")
        self.after(50, self.pump)

    def set_status(self, text):
        self.status.set(text)

    def run_bg(self, work, done):
        def target():
            res, err = None, None
            try:
                res = work()
            except Exception as e:
                err = e
            self.q.put(lambda: done(res, err))
        threading.Thread(target=target, daemon=True).start()

    def report(self, ok_text):
        return lambda res, err: self.set_status(f"Error: {err}" if err else ok_text)

    def need(self, *keys):
        for k in keys:
            if k not in self.dev:
                raise RuntimeError(f"{NAMES[k]} is not connected. Use the Connection tab.")

    def get_rm(self):
        if self.rm is None:
            try:
                self.rm = pyvisa.ResourceManager()
            except Exception as e:
                raise RuntimeError(f"No VISA backend found ({e}).\nInstall NI-VISA, or: pip install pyvisa-py pyusb")
        return self.rm

    def pvar(self, key, default):
        """A Tk variable whose value is restored from / saved to gui_config.json."""
        saved = self.saved.get(key, default)
        if isinstance(default, bool):
            var = tk.BooleanVar(value=bool(saved))
        else:
            var = tk.StringVar(value=str(saved))
        self.persist[key] = var
        return var

    def save_config(self):
        try:
            data = {k: v.get().strip() for k, v in self.addr_vars.items()}
            if not self._reset_settings:
                settings = {}
                for k, v in self.persist.items():
                    try:
                        settings[k] = v.get()
                    except Exception:
                        pass
                data["settings"] = settings
            if self.verified_store:
                data["verified"] = self.verified_store
            tmp = CONFIG + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, CONFIG)
        except Exception:
            pass

    def autosave(self):
        self.save_config()
        self.after(30000, self.autosave)

    def save_clicked(self):
        self._reset_settings = False
        self.save_config()
        self.set_status(f"Settings saved to {CONFIG}")

    def reset_settings(self):
        if not messagebox.askyesno("Reset saved settings",
                                   "Clear all saved settings? (VISA addresses are kept.)\n"
                                   "The defaults are used the next time you start the program."):
            return
        self._reset_settings = True
        self.save_config()
        self.set_status("Saved settings cleared. Restart the program to load the defaults.")

    def note_applied(self, key, **vals):
        """Remember what was actually sent to an instrument (used in saved pictures)."""
        self.applied.setdefault(key, {}).update(vals)

    def start_live(self, var, key, make_read, update, interval=700):
        """Poll an instrument while `var` is ticked. make_read runs on the UI thread."""
        state = {"busy": False}

        def tick():
            self.after(interval, tick)
            if not var.get() or key not in self.dev or state["busy"]:
                return
            try:
                read = make_read()
            except (ValueError, RuntimeError) as e:
                var.set(False)
                self.set_status(str(e))
                return
            state["busy"] = True

            def done(res, err):
                state["busy"] = False
                if err:
                    var.set(False)
                    self.set_status(f"{NAMES[key]}: {err}")
                else:
                    update(res)
            self.run_bg(read, done)
        tick()

    def read_once(self, key, make_read, update):
        self.need(key)
        read = make_read()
        self.run_bg(read, lambda res, err: self.set_status(f"Error: {err}") if err else update(res))

    def make_plot(self, parent, on_save=None):
        fig = Figure(figsize=(6, 3.2), dpi=100)
        canvas = FigureCanvasTkAgg(fig, master=parent)
        tb = InfoToolbar(canvas, parent, pack_toolbar=False)
        tb.on_save = on_save
        tb.pack(side="bottom", fill="x")
        canvas.get_tk_widget().pack(side="top", fill="both", expand=True)
        canvas.tb = tb
        return fig, canvas

    # ---------------- connection tab ----------------
    def build_conn(self, tab):
        self.addr_vars, self.addr_cbs, self.conn_lbl, self.conn_btn = {}, {}, {}, {}
        for r, (k, label, _) in enumerate(INSTRUMENTS):
            ttk.Label(tab, text=label).grid(row=r, column=0, sticky="w", pady=4)
            v = tk.StringVar(value=self.addr.get(k, ""))
            cb = ttk.Combobox(tab, textvariable=v, width=52)
            cb.grid(row=r, column=1, padx=8)
            b = ttk.Button(tab, text="Connect", command=lambda k=k: self.toggle(k))
            b.grid(row=r, column=2)
            lbl = ttk.Label(tab, text="not connected", foreground="gray")
            lbl.grid(row=r, column=3, sticky="w", padx=8)
            self.addr_vars[k], self.addr_cbs[k], self.conn_btn[k], self.conn_lbl[k] = v, cb, b, lbl

        bar = ttk.Frame(tab)
        bar.grid(row=len(INSTRUMENTS), column=0, columnspan=4, sticky="w", pady=12)
        ttk.Button(bar, text="Scan & auto-detect", command=self.scan).pack(side="left", padx=3)
        ttk.Button(bar, text="Connect all", command=self.connect_all).pack(side="left", padx=3)
        ttk.Button(bar, text="Disconnect all", command=self.disconnect_all).pack(side="left", padx=3)
        ttk.Button(bar, text="Save settings now", command=self.save_clicked).pack(side="left", padx=(20, 3))
        ttk.Button(bar, text="Reset saved settings…", command=self.reset_settings).pack(side="left", padx=3)

        self.scan_txt = tk.Text(tab, height=10, width=110, state="disabled")
        self.scan_txt.grid(row=len(INSTRUMENTS) + 1, column=0, columnspan=4, sticky="nsew")
        tab.rowconfigure(len(INSTRUMENTS) + 1, weight=1)
        ttk.Label(tab, text=f"Settings file: {CONFIG}", foreground="gray").grid(
            row=len(INSTRUMENTS) + 2, column=0, columnspan=4, sticky="w", pady=(6, 0))

    def log_scan(self, text):
        self.scan_txt.config(state="normal")
        self.scan_txt.delete("1.0", "end")
        self.scan_txt.insert("end", text)
        self.scan_txt.config(state="disabled")

    @ui_guard
    def scan(self):
        rm = self.get_rm()
        connected = {self.addr_vars[k].get().strip(): k for k in self.dev}
        self.log_scan("Scanning… (asks every USB/LAN instrument for *IDN?)")

        def work():
            found = []
            for res in rm.list_resources():
                if res in connected:
                    found.append((res, f"(already connected as {connected[res]})"))
                    continue
                if res.startswith("ASRL"):
                    found.append((res, "(serial port, skipped)"))
                    continue
                try:
                    inst = rm.open_resource(res)
                    inst.timeout = 3000
                    inst.read_termination = "\n"
                    inst.write_termination = "\n"
                    idn = inst.query("*IDN?").strip()
                    inst.close()
                except Exception as e:
                    idn = f"(no answer: {e.__class__.__name__})"
                found.append((res, idn))
            return found

        def done(found, err):
            if err:
                self.log_scan(f"Scan failed: {err}")
                return
            if not found:
                self.log_scan("No VISA resources found.\nCheck cables / drivers (NI-VISA), or use a LAN address.")
                return
            self.log_scan("\n".join(f"{r}\n    {i}" for r, i in found))
            for cb in self.addr_cbs.values():
                cb["values"] = [r for r, _ in found]
            for res, idn in found:
                kind = P.guess_kind(idn)
                if kind in self.addr_vars and kind not in self.dev:
                    self.addr_vars[kind].set(res)
            self.set_status(f"Found {len(found)} resource(s); matching instruments filled in.")

        self.run_bg(work, done)

    def toggle(self, k):
        if k in self.dev:
            self.disconnect(k)
        else:
            self.connect(k)

    def connect_all(self):
        for k, _, _ in INSTRUMENTS:
            if k not in self.dev:
                self.connect(k)

    def disconnect_all(self):
        for k in list(self.dev):
            self.disconnect(k)

    @ui_guard
    def connect(self, k):
        addr = self.addr_vars[k].get().strip()
        if not addr:
            raise ValueError("Enter a VISA address first (use Scan & auto-detect).")
        rm = self.get_rm()
        cls = next(c for kk, _, c in INSTRUMENTS if kk == k)
        self.conn_lbl[k].config(text="connecting…", foreground="gray")

        def work():
            with self.locks[k]:
                old = self.dev.pop(k, None)
                if old:
                    try:
                        old.close()
                    except Exception:
                        pass
                inst = cls(rm, addr, k)
                try:
                    idn = inst.idn()
                except Exception:
                    inst.close()
                    raise
                if k == "scope" and P.identify(idn, "scope").get("flavor") == "sds" \
                        and not isinstance(inst, ma.SDS1000XE):
                    inst.close()
                    inst = ma.SDS1000XE(rm, addr, k)
                self.dev[k] = inst
            return idn

        def done(idn, err):
            if err:
                self.conn_lbl[k].config(text=f"failed: {str(err)[:90]}", foreground="red")
                self.conn_btn[k].config(text="Connect")
            else:
                self.idns[k] = idn
                self.conn_btn[k].config(text="Disconnect")
                self.on_connected(k, idn)
        self.run_bg(work, done)

    def disconnect(self, k):
        def work():
            with self.locks[k]:
                inst = self.dev.pop(k, None)
                if inst:
                    inst.close()

        def done(res, err):
            self.conn_lbl[k].config(text="not connected", foreground="gray")
            self.conn_btn[k].config(text="Connect")
        self.run_bg(work, done)

    # ---------------- model detection, capability lists ----------------
    @staticmethod
    def sig_key(prof):
        return f"{prof['kind']}|{prof['model']}|{prof['serial']}"

    def cap_ok(self, k, cid):
        """False only when this capability was verified on the instrument and failed."""
        r = self.verified.get(k, {}).get(cid)
        return not (r and r[0] is False)

    def on_connected(self, k, idn):
        prof = P.identify(idn, k)
        self.profiles[k] = prof
        if k == "scope":
            name = {"sds": SDS_PRESET, "tds": TDS_PRESET}.get(prof.get("flavor"))
            if name and self.col_preset.get() != CUSTOM:
                self.col_preset.set(name)
                self.colors_preset_changed()
        stored = self.verified_store.get(self.sig_key(prof), {})
        self.verified[k] = {cid: tuple(v) for cid, v in stored.items() if isinstance(v, list) and len(v) == 2}
        text = prof["title"] + (f"   S/N {prof['serial']}" if prof["serial"] else "") + \
            (f"   FW {prof['firmware']}" if prof["firmware"] else "")
        warn = prof.get("warning")
        self.conn_lbl[k].config(text=(warn + "  " if warn else "") + text[:110],
                                foreground="green" if prof["matched"] and not warn else "orange")
        if k == "dmm":
            self.dmm_sig = None
        self.apply_profile(k)
        self.refresh_caps_view()
        self.save_config()
        self.set_status(f"{NAMES[k]}: {prof['title']}")

    def apply_profile(self, k):
        """Fill the function lists in the GUI from the instrument's profile (minus what failed verification)."""
        prof = self.profiles[k]
        ok = lambda cid: self.cap_ok(k, cid)   # noqa: E731
        if k == "dmm":
            self.dmm_funcs = [f for f in prof["funcs"] if ok("fn:" + f["key"])] or prof["funcs"]
            self.dmm_cb_fn.config(values=[f["label"] for f in self.dmm_funcs])
            self.dmm_fn_changed()
        elif k == "scope":
            self.scope_apply_profile(prof)
        elif k == "gen":
            waves = [w for w in prof["waves"] if ok("wave:" + w)] or ["SINE"]
            for c in (1, 2):
                self.gen_cb_wave[c].config(values=waves)
                if self.gen_vars[c]["wave"].get() not in waves:
                    self.gen_vars[c]["wave"].set(waves[0])
                self.gen_wave_changed(c)

    def profile_of(self, k):
        return self.profiles.get(k) or self.all_profiles[k]

    def verified_of(self, k):
        """Verification results for a tree key: the connected instrument's own, or (in the full list) those of the
        connected instrument when it is this very model."""
        if k in self.profiles:
            return self.verified.get(k, {})
        kind = self.all_kind[k]
        conn, mine = self.profiles[kind], self.all_profiles[k]
        if kind in self.dev and conn.get("flavor") == mine.get("flavor") and \
                conn["model"].upper().replace(" ", "") == mine["model"].upper().replace(" ", ""):
            return self.verified.get(kind, {})
        return {}

    def insert_instrument(self, parent, k, text, opened):
        tree = self.tree
        prof = self.profile_of(k)
        ver = self.verified_of(k)
        tree.insert(parent, "end", iid=k, text=text, open=opened)
        groups = {}
        for cap in prof["caps"]:
            g = groups.get(cap["group"])
            if g is None:
                g = f"{k}|g|{cap['group']}"
                tree.insert(k, "end", iid=g, text=cap["group"], open=False)
                groups[cap["group"]] = g
            st = P.cap_status(prof, ver, cap)
            r = ver.get(cap["id"])
            status = {"ok": "✓ verified", "failed": "✗ not supported",
                      "unverified": "· not verified" if not r else "· unverified"}[st]
            iid = f"{k}|c|{cap['id']}"
            tree.insert(g, "end", iid=iid, text=cap["label"], values=(status, cap["gui"], r[1] if r else ""))
            self.cap_index[iid] = (k, cap)

    def not_connected_keys(self):
        """Supported models that are not connected (a scope family counts as connected when that scope is)."""
        out = []
        for k, prof in self.all_profiles.items():
            kind = self.all_kind[k]
            if kind in self.dev and self.profiles[kind].get("flavor") == prof.get("flavor"):
                continue
            out.append(k)
        return out

    def refresh_caps_view(self):
        tree = self.tree
        for iid in tree.get_children():
            tree.delete(iid)
        self.cap_index = {}
        tree.insert("", "end", iid="sec_conn", text="Connected devices", open=True)
        shown = 0
        for k, label, _ in INSTRUMENTS:
            if k in self.dev:
                self.insert_instrument("sec_conn", k, f"{label}: {self.profiles[k]['title']}", True)
                shown += 1
        if not shown:
            tree.insert("sec_conn", "end", iid="conn_none",
                        text="(nothing connected yet: use the Connection tab)")
        tree.insert("", "end", iid="sec_all", text="Not connected (click to open the list of other supported instruments)",
                    open=False)
        for k in self.not_connected_keys():
            self.insert_instrument("sec_all", k, f"{self.all_label[k]}: {self.all_profiles[k]['title']}", False)

    def describe(self, iid):
        """Full text for a row of the Instruments tree (shown below the list and as a hover pop-up)."""
        if iid == "sec_conn":
            return "The instruments that are connected right now, with their functions. Verify tests them."
        if iid == "sec_all":
            return "Instruments this program supports that are not connected right now, with the functions they offer."
        if iid in self.cap_index:
            k, cap = self.cap_index[iid]
            r = self.verified_of(k).get(cap["id"])
            st = P.cap_status(self.profile_of(k), self.verified_of(k), cap)
            lines = [f"{cap['label']}", f"Group: {cap['group']}", f"Where in this program: {cap['gui']}",
                     "Status: " + {"ok": "verified on the instrument", "failed": "not supported by the instrument",
                                   "unverified": "not verified"}[st]]
            if cap["tests"]:
                lines.append("Test: " + "; ".join(t["cmd"] for t in cap["tests"]))
            else:
                lines.append("No automatic test: it would change an output or state, so it is not verified.")
            if cap["soft"]:
                lines.append("Command syntax is from memory, not the manual: a failure here only means 'unverified'.")
            if r:
                lines.append(f"Result: {r[1]}")
            if cap.get("note"):
                lines.append(cap["note"])
            return "\n".join(lines)
        parts = iid.split("|")
        k = parts[0]
        if k not in self.profiles and k not in self.all_profiles:
            return ""
        prof = self.profile_of(k)
        if len(parts) > 1:      # a group row
            names = [c["label"] for c in prof["caps"] if c["group"] == parts[2]]
            return f"{parts[2]}:\n" + "\n".join("  " + n for n in names)
        return "\n".join([prof["title"], prof["idn"] or "(reference list, not connected)"] + prof["notes"])

    def inst_select(self, _ev=None):
        sel = self.tree.selection()
        if sel:
            self.inst_info.set(self.describe(sel[0]))

    def build_inst(self, tab):
        self.inst_info = tk.StringVar(value="Connect the instruments, then press 'Verify all' to test on the "
                                            "instruments themselves which functions they accept.")
        bar = ttk.Frame(tab)
        bar.pack(fill="x")
        ttk.Button(bar, text="Verify connected instruments…", command=self.inst_verify_all).pack(side="left", padx=3)
        ttk.Button(bar, text="Verify selected instrument…", command=self.inst_verify_selected).pack(side="left", padx=3)
        ttk.Button(bar, text="Save list…", command=self.inst_save_list).pack(side="left", padx=3)
        ttk.Button(bar, text="Refresh", command=self.refresh_caps_view).pack(side="left", padx=3)
        frame = ttk.Frame(tab)
        frame.pack(fill="both", expand=True, pady=6)
        self.tree = ttk.Treeview(frame, columns=("status", "gui", "detail"), show="tree headings", height=22)
        self.tree.heading("#0", text="Instrument / group / function")
        self.tree.heading("status", text="Status")
        self.tree.heading("gui", text="Where in this program")
        self.tree.heading("detail", text="Detail")
        self.tree.column("#0", width=420)
        self.tree.column("status", width=120)
        self.tree.column("gui", width=260)
        self.tree.column("detail", width=300)
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.inst_select)
        self.tree_tip = TreeTip(self.tree, self.describe)
        ttk.Label(tab, textvariable=self.inst_info, justify="left", wraplength=1050).pack(fill="x", pady=4)
        ttk.Label(tab, text="Functions marked 'not supported' after a verification are hidden from the lists in the "
                            "other tabs. The result is remembered per instrument (model + serial number). "
                            "'Console only' functions are available in the Console tab.",
                  foreground="gray", wraplength=1050, justify="left").pack(fill="x")

    def inst_verify_selected(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showerror("Cannot do that", "Select an instrument (or one of its functions) in the list.")
            return
        k = sel[0].split("|")[0]
        if k not in self.dev:
            messagebox.showerror("Cannot do that", "Select a connected instrument (under 'Connected devices').")
            return
        self.inst_verify([k])

    def inst_verify_all(self):
        self.inst_verify(list(self.dev))

    @ui_guard
    def inst_verify(self, keys):
        keys = [k for k in keys if k in self.dev]
        if not keys:
            raise RuntimeError("Connect an instrument first (Connection tab).")
        if self.sweep_running:
            raise RuntimeError("A sweep is running. Wait for it to finish.")
        names = ", ".join(NAMES[k] for k in keys)
        if not messagebox.askyesno(
                "Verify functions",
                f"Test every function of: {names}\n\nThe instruments are asked to switch function / type / mode "
                "briefly and are then put back (the multimeter stays on its last tested function). Power-supply "
                "and generator outputs are never touched.\n\nTakes about a minute. Continue?"):
            return

        def work():
            res = {}
            for k in keys:
                with self.locks[k]:
                    inst = self.dev[k]
                    old = inst.inst.timeout
                    inst.inst.timeout = 3000
                    try:
                        def prog(i, n, label, k=k):
                            self.q.put(lambda: self.set_status(f"Verifying {NAMES[k]}: {i}/{n}  {label}"))
                        res[k] = P.run_caps(inst, self.profiles[k], prog)
                    finally:
                        inst.inst.timeout = old
            return res

        def done(res, err):
            if err:
                self.set_status(f"Verification failed: {err}")
                return
            bad = 0
            for k, r in res.items():
                self.verified[k] = r
                self.verified_store[self.sig_key(self.profiles[k])] = {cid: [v[0], v[1]] for cid, v in r.items()}
                bad += sum(1 for v in r.values() if v[0] is False)
                self.apply_profile(k)
            self.dmm_sig = None
            self.refresh_caps_view()
            self.save_config()
            self.set_status(f"Verification done: {bad} function(s) not supported by the instruments." if bad
                            else "Verification done: everything that could be tested is supported.")
        self.set_status("Verifying…")
        self.run_bg(work, done)

    @ui_guard
    def inst_save_list(self):
        fn = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[("Text", "*.txt")],
                                          initialfile=f"instruments_{datetime.now():%Y%m%d}.txt")
        if not fn:
            return
        L = [f"Instrument functions, {datetime.now():%Y-%m-%d %H:%M}", ""]
        conn = [(k, label) for k, label, _ in INSTRUMENTS if k in self.dev]
        L += ["CONNECTED DEVICES" if conn else "CONNECTED DEVICES: none", ""]
        for pass_name, items in (("c", conn), ("a", [(k, self.all_label[k]) for k in self.not_connected_keys()])):
            if pass_name == "a":
                L += ["NOT CONNECTED", ""]
            for k, label in items:
                self.write_list_block(L, k, label)
        with open(fn, "w", encoding="utf-8") as f:
            f.write("\n".join(L))
        self.set_status(f"Saved {fn}")

    def write_list_block(self, L, k, label):
        prof = self.profile_of(k)
        ver = self.verified_of(k)
        L += [f"== {label}: {prof['title']}", f"   IDN: {prof['idn'] or '(not connected)'}"]
        L += [f"   note: {n}" for n in prof["notes"]]
        for cap in prof["caps"]:
            st = {"ok": "verified", "failed": "NOT SUPPORTED", "unverified": "not verified"}[
                P.cap_status(prof, ver, cap)]
            L.append(f"   [{st:>13}] {cap['group']} / {cap['label']}   ({cap['gui']})")
        L.append("")

    # ---------------- console ----------------
    def build_console(self, tab):
        self.con_inst = tk.StringVar(value=NAMES["scope"])
        self.con_cmd = tk.StringVar()
        self.con_check = tk.BooleanVar(value=True)
        top = ttk.Frame(tab)
        top.pack(fill="x")
        ttk.Label(top, text="Instrument").pack(side="left")
        ttk.Combobox(top, textvariable=self.con_inst, values=[NAMES[k] for k, _, _ in INSTRUMENTS],
                     state="readonly", width=28).pack(side="left", padx=6)
        e = ttk.Entry(top, textvariable=self.con_cmd, width=60)
        e.pack(side="left", padx=6)
        e.bind("<Return>", lambda ev: self.console_send())
        e.bind("<Up>", lambda ev: self.console_hist(-1))
        e.bind("<Down>", lambda ev: self.console_hist(1))
        ttk.Button(top, text="Send", command=self.console_send).pack(side="left", padx=2)
        ttk.Button(top, text="Query", command=lambda: self.console_send("query")).pack(side="left", padx=2)
        ttk.Button(top, text="Write", command=lambda: self.console_send("write")).pack(side="left", padx=2)
        ttk.Button(top, text="Clear", command=self.console_clear).pack(side="left", padx=2)
        ttk.Checkbutton(tab, text="Check the instrument for errors after a write (*ESR?)",
                        variable=self.con_check).pack(anchor="w", pady=4)
        self.con_log = tk.Text(tab, height=30, state="disabled")
        self.con_log.pack(fill="both", expand=True)
        ttk.Label(tab, text="Enter sends the line: a query when it contains '?', otherwise a write. Up / Down recall "
                            "earlier commands. This reaches every function of the instruments, also the ones that "
                            "have no control in the other tabs (e.g. SDM: CALCulate:..., SDG: C1:MDWV ..., "
                            "scope: CURSor:..., HARDCopy:...). Be careful with the power supply and generator "
                            "outputs.", foreground="gray", wraplength=1050, justify="left").pack(fill="x", pady=4)

    def con_add(self, text):
        self.con_log.config(state="normal")
        self.con_log.insert("end", text + "\n")
        self.con_log.see("end")
        self.con_log.config(state="disabled")

    def console_clear(self):
        self.con_log.config(state="normal")
        self.con_log.delete("1.0", "end")
        self.con_log.config(state="disabled")

    def console_hist(self, d):
        if not self.con_history:
            return
        self.con_pos = max(0, min(len(self.con_history), self.con_pos + d))
        self.con_cmd.set(self.con_history[self.con_pos] if self.con_pos < len(self.con_history) else "")

    @ui_guard
    def console_send(self, mode=None):
        cmd = self.con_cmd.get().strip()
        if not cmd:
            return
        k = next(kk for kk, _, _ in INSTRUMENTS if NAMES[kk] == self.con_inst.get())
        self.need(k)
        if not self.con_history or self.con_history[-1] != cmd:
            self.con_history.append(cmd)
        self.con_pos = len(self.con_history)
        is_q = (mode == "query") or (mode is None and "?" in cmd)
        check = self.con_check.get()

        def work():
            with self.locks[k]:
                inst = self.dev[k]
                if is_q:
                    return inst.query(cmd), None
                if check:
                    inst.write("*CLS")
                inst.write(cmd)
                time.sleep(0.2)
                return None, (P.esr_errors(inst) if check else None)

        def done(res, err):
            self.con_add(f"{k}> {cmd}")
            if err:
                self.con_add(f"    ERROR: {err}")
            else:
                reply, errs = res
                if is_q:
                    self.con_add("    " + str(reply)[:4000].replace("\n", "\n    "))
                else:
                    self.con_add("    sent" + (f"; instrument reports: {', '.join(errs)}" if errs else
                                               ("; no errors" if errs == [] else "")))
            self.con_cmd.set("")
        self.run_bg(work, done)

    # ---------------- helpers for sending command lists ----------------
    @staticmethod
    def esr_note(inst):
        time.sleep(0.2)
        errs = P.esr_errors(inst)
        return f"  (the instrument reported: {', '.join(errs)})" if errs else ""

    def send_cmds(self, key, cmds, ok_text, pause=0.1, after=0.0, check=True, on_ok=None):
        """Write a list of SCPI commands in the background and report errors the instrument flags."""
        self.need(key)

        def work():
            with self.locks[key]:
                inst = self.dev[key]
                if check:
                    inst.write("*CLS")
                for c in cmds:
                    inst.write(c)
                    time.sleep(pause)
                if after:
                    time.sleep(after)
                return self.esr_note(inst) if check else ""

        def done(note, err):
            if err:
                self.set_status(f"Error: {err}")
                return
            if on_ok:
                on_ok()
            self.set_status(ok_text + (note or ""))
        self.run_bg(work, done)

    # ---------------- power supply tab ----------------
    PSU_TRACK = {"Independent": 0, "Series": 1, "Parallel": 2}

    def build_psu(self, tab):
        self.psu_vars = {c: {"v": self.pvar(f"psu{c}_v", "5.000"), "i": self.pvar(f"psu{c}_i", "0.100")}
                         for c in (1, 2)}
        self.psu_rb = {c: (tk.StringVar(value="—"), tk.StringVar(value="—")) for c in (1, 2)}
        self.psu_live = tk.BooleanVar(value=False)
        self.psu_track = self.pvar("psu_track", "Independent")

        big = ("TkDefaultFont", 22)
        for col, c in enumerate((1, 2)):
            f = ttk.LabelFrame(tab, text=f"Channel {c}", padding=10)
            f.grid(row=0, column=col, sticky="nw", padx=(0, 12))
            ttk.Label(f, text="Voltage (V, 0–32)").grid(row=0, column=0, sticky="w", pady=4)
            ttk.Entry(f, textvariable=self.psu_vars[c]["v"], width=12).grid(row=0, column=1, sticky="w", padx=6)
            ttk.Label(f, text="Current limit (A, 0–3.2)").grid(row=1, column=0, sticky="w", pady=4)
            ttk.Entry(f, textvariable=self.psu_vars[c]["i"], width=12).grid(row=1, column=1, sticky="w", padx=6)
            bar = ttk.Frame(f)
            bar.grid(row=2, column=0, columnspan=2, sticky="w", pady=8)
            ttk.Button(bar, text="Apply", command=lambda c=c: self.psu_apply(c)).pack(side="left", padx=2)
            ttk.Button(bar, text="Output ON", command=lambda c=c: self.psu_out(c, True)).pack(side="left", padx=2)
            ttk.Button(bar, text="Output OFF", command=lambda c=c: self.psu_out(c, False)).pack(side="left", padx=2)
            ttk.Label(f, text="Measured").grid(row=3, column=0, sticky="w", pady=(12, 0))
            ttk.Label(f, textvariable=self.psu_rb[c][0], font=big).grid(row=4, column=0, columnspan=2, sticky="w")
            ttk.Label(f, textvariable=self.psu_rb[c][1], font=big).grid(row=5, column=0, columnspan=2, sticky="w")

        f3 = ttk.LabelFrame(tab, text="Channel 3 and tracking", padding=10)
        f3.grid(row=0, column=2, sticky="nw")
        ttk.Label(f3, text="CH3 (fixed 2.5 / 3.3 / 5 V, 3.2 A; the voltage is chosen with the switch on the "
                           "front panel)", wraplength=230, justify="left").grid(row=0, column=0, columnspan=2,
                                                                                  sticky="w")
        b3 = ttk.Frame(f3)
        b3.grid(row=1, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Button(b3, text="CH3 ON", command=lambda: self.psu_ch3(True)).pack(side="left", padx=2)
        ttk.Button(b3, text="CH3 OFF", command=lambda: self.psu_ch3(False)).pack(side="left", padx=2)
        ttk.Label(f3, text="Mode").grid(row=2, column=0, sticky="w", pady=(12, 3))
        ttk.Combobox(f3, textvariable=self.psu_track, values=list(self.PSU_TRACK), state="readonly",
                     width=12).grid(row=2, column=1, sticky="w", padx=6, pady=(12, 3))
        ttk.Button(f3, text="Set mode", command=self.psu_set_track).grid(row=3, column=0, sticky="w")
        ttk.Label(f3, text="Series: CH1 + CH2 in series (CH1 settings rule both). Parallel: both channels give "
                           "the current of CH1. Switch the outputs off before changing the mode.",
                  wraplength=230, justify="left", foreground="gray").grid(row=4, column=0, columnspan=2,
                                                                          sticky="w", pady=4)

        ttk.Button(tab, text="Read now", command=self.psu_read_clicked).grid(row=1, column=0, sticky="w", pady=10)
        ttk.Checkbutton(tab, text="Live", variable=self.psu_live).grid(row=1, column=1, sticky="w")
        ttk.Label(tab, text="'Output ON' applies that channel's voltage and current limit first. Both channels' "
                            "settings are saved automatically and restored at start-up; outputs are never "
                            "switched on automatically.", foreground="gray", wraplength=700,
                  justify="left").grid(row=2, column=0, columnspan=2, sticky="w")

        self.start_live(self.psu_live, "psu", lambda: self.psu_read, self.psu_update)

    def psu_read(self):
        with self.locks["psu"]:
            p = self.dev["psu"]
            return {c: (p.meas_v(c), p.meas_i(c)) for c in (1, 2)}

    def psu_update(self, res):
        for c, (v, i) in res.items():
            self.psu_rb[c][0].set(eng(v, "V"))
            self.psu_rb[c][1].set(eng(i, "A"))

    @ui_guard
    def psu_read_clicked(self):
        self.read_once("psu", lambda: self.psu_read, self.psu_update)

    def psu_values(self, ch):
        return (num(self.psu_vars[ch]["v"], f"CH{ch} voltage", 0, 32),
                num(self.psu_vars[ch]["i"], f"CH{ch} current limit", 0, 3.2))

    @ui_guard
    def psu_apply(self, ch):
        self.need("psu")
        v, i = self.psu_values(ch)
        self.save_config()

        def work():
            with self.locks["psu"]:
                self.dev["psu"].set_output(ch, v, i)

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
            else:
                self.note_applied(("psu", ch), v=v, i=i)
                self.set_status(f"PSU CH{ch}: set {v:g} V, limit {i:g} A")
        self.run_bg(work, done)

    @ui_guard
    def psu_out(self, ch, on):
        self.need("psu")
        v, i = self.psu_values(ch)
        self.save_config()

        def work():
            with self.locks["psu"]:
                p = self.dev["psu"]
                if on:
                    p.set_output(ch, v, i)
                p.output(ch, on)

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
            else:
                self.note_applied(("psu", ch), out=on, **({"v": v, "i": i} if on else {}))
                self.set_status(f"PSU CH{ch} output {'ON' if on else 'OFF'}")
        self.run_bg(work, done)

    @ui_guard
    def psu_ch3(self, on):
        self.need("psu")

        def work():
            with self.locks["psu"]:
                self.dev["psu"].ch3(on)

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
            else:
                self.note_applied(("psu", 3), out=on)
                self.set_status(f"PSU CH3 output {'ON' if on else 'OFF'} (the supply gives no error if it ignores "
                                "this: check the output LED)")
        self.run_bg(work, done)

    @ui_guard
    def psu_set_track(self):
        self.need("psu")
        name = self.psu_track.get()
        mode = self.PSU_TRACK[name]
        self.save_config()

        def work():
            with self.locks["psu"]:
                self.dev["psu"].track(mode)

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
            else:
                self.note_applied(("psu", "track"), mode=name)
                self.set_status(f"PSU mode: {name} (check the tracking LEDs on the supply)")
        self.run_bg(work, done)

    # ---------------- multimeter tab ----------------
    def build_dmm(self, tab):
        pv = self.pvar
        self.dmm_funcs = list(self.profiles["dmm"]["funcs"])
        self.dmm_fn = pv("dmm_fn", "DC voltage")
        self.dmm_range = pv("dmm_range", "Auto")
        self.dmm_speed = pv("dmm_speed", P.NPLC_CHOICES[1][0])
        self.dmm_imp = pv("dmm_imp", P.IMP_CHOICES[0][0])
        self.dmm_null = pv("dmm_null", False)
        self.dmm_sensor = pv("dmm_sensor", "Type K")
        self.dmm_tunit = pv("dmm_tunit", P.TEMP_UNITS[0][0])
        self.dmm_val = tk.StringVar(value="—")
        self.dmm_stats = tk.StringVar(value="")
        self.dmm_live = tk.BooleanVar(value=False)

        w = {}
        ttk.Label(tab, text="Function").grid(row=0, column=0, sticky="w", pady=4)
        self.dmm_cb_fn = ttk.Combobox(tab, textvariable=self.dmm_fn, values=[f["label"] for f in self.dmm_funcs],
                                      state="readonly", width=28)
        self.dmm_cb_fn.grid(row=0, column=1, sticky="w", padx=6)
        self.dmm_cb_fn.bind("<<ComboboxSelected>>", lambda ev: self.dmm_fn_changed())
        rows = (("Range", "range", self.dmm_range), ("Speed", "speed", self.dmm_speed),
                ("Input impedance", "imp", self.dmm_imp), ("Sensor", "sensor", self.dmm_sensor),
                ("Temperature unit", "tunit", self.dmm_tunit))
        for r, (label, key, var) in enumerate(rows, start=1):
            ttk.Label(tab, text=label).grid(row=r, column=0, sticky="w", pady=3)
            w[key] = ttk.Combobox(tab, textvariable=var, state="readonly", width=18)
            w[key].grid(row=r, column=1, sticky="w", padx=6)
        w["speed"].config(values=[l for l, _ in P.NPLC_CHOICES])
        w["imp"].config(values=[l for l, _ in P.IMP_CHOICES])
        w["tunit"].config(values=[l for l, _ in P.TEMP_UNITS])
        w["null"] = ttk.Checkbutton(tab, text="Relative (null): subtract the first reading",
                                    variable=self.dmm_null)
        w["null"].grid(row=6, column=0, columnspan=2, sticky="w", pady=3)
        self.dmm_w = w
        ttk.Label(tab, textvariable=self.dmm_val, font=("TkDefaultFont", 40)).grid(
            row=7, column=0, columnspan=4, sticky="w", pady=14)
        bar = ttk.Frame(tab)
        bar.grid(row=8, column=0, columnspan=4, sticky="w")
        ttk.Button(bar, text="Apply to DMM", command=self.dmm_apply).pack(side="left", padx=2)
        ttk.Button(bar, text="Read now", command=self.dmm_read_clicked).pack(side="left", padx=2)
        ttk.Checkbutton(bar, text="Live", variable=self.dmm_live).pack(side="left", padx=8)
        ttk.Button(bar, text="Reset statistics", command=self.dmm_reset_stats).pack(side="left", padx=2)
        ttk.Label(tab, textvariable=self.dmm_stats, font="TkFixedFont").grid(
            row=9, column=0, columnspan=4, sticky="w", pady=6)
        ttk.Label(tab, text="The settings are sent to the DMM when you press Apply and automatically before a "
                            "reading when they changed. Slow speed (10 PLC) and auto-range make readings take "
                            "a second or more. Statistics (min / max / mean) are counted here, from the readings "
                            "you take.", foreground="gray", wraplength=700, justify="left").grid(
            row=10, column=0, columnspan=4, sticky="w")
        self.dmm_fn_changed()
        self.start_live(self.dmm_live, "dmm", lambda: functools.partial(self.dmm_read, self.dmm_settings()),
                        self.dmm_update, 800)

    def dmm_func(self):
        label = self.dmm_fn.get()
        for f in self.dmm_funcs:
            if f["label"] == label:
                return f
        return self.dmm_funcs[0]

    def dmm_fn_changed(self):
        f = self.dmm_func()
        self.dmm_fn.set(f["label"])
        w = self.dmm_w
        ranges = ["Auto"] + [l for l, _ in f.get("ranges", [])]
        if f.get("inrange"):
            w["range"].config(values=ranges)
        else:
            w["range"].config(values=ranges)
        if self.dmm_range.get() not in ranges:
            self.dmm_range.set("Auto")
        sensors = [l for l, _ in f.get("sensors", [])]
        if sensors:
            w["sensor"].config(values=sensors)
            if self.dmm_sensor.get() not in sensors:
                self.dmm_sensor.set(sensors[0])
        ok = lambda cid: self.cap_ok("dmm", cid)   # noqa: E731
        on = {"range": bool(f.get("ranges")), "speed": bool(f.get("nplc")) and ok("speed"),
              "imp": bool(f.get("imp")) and ok("imp"), "sensor": bool(sensors),
              "tunit": bool(f.get("temp")) and ok("tunit")}
        for key, enabled in on.items():
            w[key].config(state="readonly" if enabled else "disabled")
        w["null"].config(state="normal" if f.get("null") and ok("null") else "disabled")
        self.dmm_sig = None

    def dmm_unit(self, f):
        if f.get("temp"):
            return self.dmm_tunit.get()
        return f["unit"]

    def dmm_settings(self):
        f = self.dmm_func()
        ok = lambda cid: self.cap_ok("dmm", cid)   # noqa: E731
        nplc = dict(P.NPLC_CHOICES).get(self.dmm_speed.get()) if f.get("nplc") and ok("speed") else None
        imp = dict(P.IMP_CHOICES).get(self.dmm_imp.get()) if f.get("imp") and ok("imp") else None
        null = bool(self.dmm_null.get()) and bool(f.get("null")) and ok("null")
        tunit = self.dmm_tunit.get() if f.get("temp") and ok("tunit") else None
        cmds = P.dmm_commands(f, self.dmm_range.get(), nplc, imp, null, self.dmm_sensor.get(), tunit)
        return {"func": f, "cmds": cmds, "sig": tuple(cmds), "unit": self.dmm_unit(f)}

    def dmm_read(self, st):
        with self.locks["dmm"]:
            d = self.dev["dmm"]
            if st["sig"] != self.dmm_sig:
                d.write("*CLS")
                d.send(st["cmds"])
                self.dmm_sig = st["sig"]
                time.sleep(0.1)
            return d.read(), st["unit"], st["func"]["label"]

    def dmm_reset_stats(self):
        self.dmm_stat = None
        self.dmm_stats.set("")

    def dmm_update(self, res):
        v, unit = res[0], res[1]
        self.dmm_val.set(eng(v, unit))
        if isinstance(v, float) and not math.isnan(v) and abs(v) < 9e37:
            st = self.dmm_stat
            if st is None or st["fn"] != res[2]:
                st = self.dmm_stat = {"fn": res[2], "n": 0, "sum": 0.0, "min": v, "max": v}
            st["n"] += 1
            st["sum"] += v
            st["min"], st["max"] = min(st["min"], v), max(st["max"], v)
            self.dmm_stats.set(f"n={st['n']}  min {eng(st['min'], unit)}  max {eng(st['max'], unit)}  "
                               f"mean {eng(st['sum'] / st['n'], unit)}")

    @ui_guard
    def dmm_read_clicked(self):
        self.read_once("dmm", lambda: functools.partial(self.dmm_read, self.dmm_settings()), self.dmm_update)

    @ui_guard
    def dmm_apply(self):
        self.need("dmm")
        st = self.dmm_settings()
        self.save_config()

        def work():
            with self.locks["dmm"]:
                d = self.dev["dmm"]
                d.write("*CLS")
                d.send(st["cmds"])
                self.dmm_sig = st["sig"]
                return self.esr_note(d)
        self.run_bg(work, lambda note, err: self.set_status(
            f"Error: {err}" if err else f"DMM: {st['func']['label']} configured" + (note or "")))

    # ---------------- generator tab ----------------
    GEN_FIELDS = {   # which entry fields exist for which waveform
        "freq": ("SINE", "SQUARE", "RAMP", "PULSE"), "amp": ("SINE", "SQUARE", "RAMP", "PULSE"),
        "off": ("SINE", "SQUARE", "RAMP", "PULSE", "NOISE", "DC"),
        "ph": ("SINE", "SQUARE", "RAMP"), "duty": ("SQUARE",), "sym": ("RAMP",),
        "width": ("PULSE",), "rise": ("PULSE",), "fall": ("PULSE",), "std": ("NOISE",),
    }

    def build_gen(self, tab):
        pv = self.pvar
        defaults = {"wave": "SINE",
                    "freq": "1000",
                    "funit": "Hz",
                    "amp": "1.0",
                    "off": "0",
                    "load": "Hi-Z",
                    "ph": "0",
                    "duty": "50",
                    "sym": "50",
                    "width": "0.0002",
                    "rise": "1e-7",
                    "fall": "1e-7",
                    "std": "0.1",
                    "pol": "Normal"}
        self.gen_vars = {c: {k: pv(f"gen{c}_{k}", d) for k, d in defaults.items()} for c in (1, 2)}
        self.gen_cb_wave = {}
        self.gen_ent = {c: {} for c in (1, 2)}
        self.gen_cb_funit = {}
        self.gen_prev_unit = {c: self.gen_vars[c]["funit"].get() for c in (1, 2)}
        rows = (("freq", "Frequency"), ("amp", "Amplitude (Vpp)"), ("off", "Offset (V)  [noise: mean]"),
                ("ph", "Phase (°)"), ("duty", "Duty (%)"), ("sym", "Symmetry (%)"), ("width", "Pulse width (s)"),
                ("rise", "Rise time (s)"), ("fall", "Fall time (s)"), ("std", "Noise std. dev. (V)"))
        for col, c in enumerate((1, 2)):
            g = self.gen_vars[c]
            f = ttk.LabelFrame(tab, text=f"Channel {c}", padding=10)
            f.grid(row=0, column=col, sticky="nw", padx=(0, 12))
            ttk.Label(f, text="Waveform").grid(row=0, column=0, sticky="w", pady=4)
            cb = ttk.Combobox(f, textvariable=g["wave"], values=list(P.GEN_WAVES), state="readonly", width=10)
            cb.grid(row=0, column=1, sticky="w", padx=6)
            cb.bind("<<ComboboxSelected>>", lambda ev, c=c: self.gen_wave_changed(c))
            self.gen_cb_wave[c] = cb
            for r, (key, label) in enumerate(rows, start=1):
                ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=2)
                e = ttk.Entry(f, textvariable=g[key], width=14)
                e.grid(row=r, column=1, sticky="w", padx=6)
                self.gen_ent[c][key] = e
                if key == "freq":
                    cbu = ttk.Combobox(f, textvariable=g["funit"], values=list(GEN_FUNITS),
                                       state="readonly", width=5)
                    cbu.grid(row=r, column=2, sticky="w")
                    cbu.bind("<<ComboboxSelected>>", lambda ev, c=c: self.gen_funit_changed(c))
                    self.gen_cb_funit[c] = cbu
            r = len(rows) + 1
            ttk.Label(f, text="Load").grid(row=r, column=0, sticky="w", pady=3)
            ttk.Combobox(f, textvariable=g["load"], values=["Hi-Z", "50 Ω"], state="readonly",
                         width=8).grid(row=r, column=1, sticky="w", padx=6)
            ttk.Label(f, text="Polarity").grid(row=r + 1, column=0, sticky="w", pady=3)
            ttk.Combobox(f, textvariable=g["pol"], values=["Normal", "Inverted"], state="readonly",
                         width=8).grid(row=r + 1, column=1, sticky="w", padx=6)
            bar = ttk.Frame(f)
            bar.grid(row=r + 2, column=0, columnspan=2, sticky="w", pady=8)
            ttk.Button(bar, text="Apply", command=lambda c=c: self.gen_apply(c)).pack(side="left", padx=2)
            ttk.Button(bar, text="Output ON", command=lambda c=c: self.gen_out(c, True)).pack(side="left", padx=2)
            ttk.Button(bar, text="Output OFF", command=lambda c=c: self.gen_out(c, False)).pack(side="left", padx=2)
            self.gen_wave_changed(c)
        ttk.Label(tab, text="Only the fields that belong to the chosen waveform are active. Settings for both "
                            "channels are saved automatically and restored at start-up; outputs are never "
                            "switched on automatically. Modulation, sweep, burst and arbitrary waves: use the "
                            "Console tab.", foreground="gray", wraplength=700, justify="left").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=8)

    def gen_funit_changed(self, c):
        """ Rekent de waarde in het veld om, zodat de frequentie hetzelfde blijft (1000 Hz wordt 1 kHz)."""
        g = self.gen_vars[c]
        old, new = self.gen_prev_unit[c], g["funit"].get()
        try:
            hz = num(g["freq"], "frequency") * GEN_FUNITS[old]
            g["freq"].set(f"{hz / GEN_FUNITS[new]:.10g}")
        except ValueError:
            pass
        self.gen_prev_unit[c] = new
    
    def gen_wave_changed(self, c):
        wt = self.gen_vars[c]["wave"].get()
        for key, e in self.gen_ent[c].items():
            e.config(state="normal" if wt in self.GEN_FIELDS[key] else "disabled")
        self.gen_cb_funit[c].config(state="readonly" if wt in self.GEN_FIELDS["freq"] else "disabled")

    def gen_values(self, ch):
        g = self.gen_vars[ch]
        wt = g["wave"].get()
        p = dict(ch=ch, wt=wt, hiz=g["load"].get() == "Hi-Z", inv=g["pol"].get() == "Inverted",
                 f=1000.0, a=1.0, o=0.0, ph=0.0, duty=50.0, sym=50.0, width=1e-3, rise=1e-7, fall=1e-7, std=0.1)
        n = lambda key, label, lo, hi, si=False: num(g[key], f"C{ch} {label}", lo, hi, si)   # noqa: E731
        if wt in self.GEN_FIELDS["freq"]:
            p["f"] = n("freq", "frequency", 1e-6, 30e6, si=True)
            p["a"] = n("amp", "amplitude", 0.002, 20)
        p["o"] = n("off", "offset", -10, 10)
        if wt in self.GEN_FIELDS["ph"]:
            p["ph"] = n("ph", "phase", 0, 360)
        if wt == "SQUARE":
            p["duty"] = n("duty", "duty", 0.01, 99.99)
        if wt == "RAMP":
            p["sym"] = n("sym", "symmetry", 0, 100)
        if wt == "PULSE":
            p["width"] = n("width", "pulse width", 1e-8, 1e3, si=True)
            p["rise"] = n("rise", "rise time", 1e-8, 1e3, si=True)
            p["fall"] = n("fall", "fall time", 1e-8, 1e3, si=True)
        if wt == "NOISE":
            p["std"] = n("std", "noise std. dev.", 0, 10)
        return p

    @staticmethod
    def gen_send(g, p):
        g.write(f"C{p['ch']}:BSWV {P.gen_bswv(p)}")
        g.write(f"C{p['ch']}:OUTP LOAD,{'HZ' if p['hiz'] else '50'},PLRT,{'INVT' if p.get('inv') else 'NOR'}")

    @staticmethod
    def gen_extra_text(p):
        wt = p.get("wt")
        bits = []
        if wt in ("SINE", "SQUARE", "RAMP") and p.get("ph"):
            bits.append(f"phase {p['ph']:g}°")
        if wt == "SQUARE" and "duty" in p:
            bits.append(f"duty {p['duty']:g} %")
        if wt == "RAMP" and "sym" in p:
            bits.append(f"symmetry {p['sym']:g} %")
        if wt == "PULSE" and "width" in p:
            bits.append(f"width {eng(p['width'], 's')}, rise {eng(p['rise'], 's')}, fall {eng(p['fall'], 's')}")
        if wt == "NOISE" and "std" in p:
            bits.append(f"std. dev. {p['std']:g} V")
        if p.get("inv"):
            bits.append("inverted")
        return ", ".join(bits)

    @ui_guard
    def gen_apply(self, ch):
        self.need("gen")
        p = self.gen_values(ch)
        self.save_config()

        def work():
            with self.locks["gen"]:
                g = self.dev["gen"]
                g.write("*CLS")
                self.gen_send(g, p)
                return self.esr_note(g)

        def done(note, err):
            if err:
                self.set_status(f"Error: {err}")
            else:
                self.note_applied(("gen", ch), **p)
                self.set_status(f"Generator C{ch}: {p['wt']} {eng(p['f'], 'Hz')}, {p['a']:g} Vpp" + (note or ""))
        self.run_bg(work, done)

    @ui_guard
    def gen_out(self, ch, on):
        self.need("gen")
        p = self.gen_values(ch)
        self.save_config()

        def work():
            with self.locks["gen"]:
                g = self.dev["gen"]
                if on:
                    g.write("*CLS")
                    self.gen_send(g, p)
                g.output(ch, on, hiz=p["hiz"])
                return self.esr_note(g) if on else ""

        def done(note, err):
            if err:
                self.set_status(f"Error: {err}")
            else:
                self.note_applied(("gen", ch), out=on, **(p if on else {}))
                self.set_status(f"Generator C{ch} output {'ON' if on else 'OFF'}" + (note or ""))
        self.run_bg(work, done)

    # ---------------- scope tab ----------------
    def build_scope(self, tab):
        pv = self.pvar
        self.sc_ch = {1: pv("sc_cap1", True), 2: pv("sc_cap2", True), "MATH": pv("sc_capmath", False)}
        self.sc_math_op = pv("sc_math_op", "Off")
        self.sc_math_src = pv("sc_math_src", "CH1")
        self.sc_math_win = pv("sc_math_win", "Hanning")
        self.sc_math_vdiv = pv("sc_math_vdiv", eng(1, "V"))
        self.sc_fft_hz = pv("sc_fft_hz", "X1")
        self.sc_fft_hpos = pv("sc_fft_hpos", "50")
        self.sc_fft_vz = pv("sc_fft_vz", "X1")
        self.sc_fft_vpos = pv("sc_fft_vpos", "0")
        self.sc_live = tk.BooleanVar(value=False)
        labels = {t: label for t, label, _ in SCOPE_MEAS}
        self.sc_slot_ch = [pv(f"sc_slot{i}_ch", f"CH{ch}") for i, (ch, _) in enumerate(SCOPE_DEFAULT_SLOTS)]
        self.sc_slot_type = [pv(f"sc_slot{i}_type", labels[t]) for i, (_, t) in enumerate(SCOPE_DEFAULT_SLOTS)]
        self.sc_slot_val = [tk.StringVar(value="—") for _ in SCOPE_DEFAULT_SLOTS]
        self.sc_vdiv = {c: pv(f"sc_vdiv{c}", eng(0.2, "V")) for c in (1, 2)}
        self.sc_coup = {c: pv(f"sc_coup{c}", "DC") for c in (1, 2)}
        self.sc_tdiv = pv("sc_tdiv", eng(1e-3, "s"))
        self.sc_probe = {c: pv(f"sc_probe{c}", "(keep)") for c in (1, 2)}
        self.sc_inv = {c: pv(f"sc_inv{c}", "(keep)") for c in (1, 2)}
        self.sc_bwl = {c: pv(f"sc_bwl{c}", "(keep)") for c in (1, 2)}
        self.sc_vpos = {c: pv(f"sc_vpos{c}", "") for c in (1, 2)}
        self.sc_hpos = pv("sc_hpos", "")
        self.tr_type = pv("tr_type", "Edge")
        self.tr_src = pv("tr_src", "CH1")
        self.tr_slope = pv("tr_slope", "RISe")
        self.tr_coup = pv("tr_coup", "DC")
        self.tr_mode = pv("tr_mode", "AUTO")
        self.tr_level = pv("tr_level", "")
        self.tr_hold = pv("tr_hold", "")
        self.tr_pw = pv("tr_pw", "1 ms")
        self.tr_pol = pv("tr_pol", "POSitive")
        self.tr_when = pv("tr_when", "EQual")
        self.tr_state = tk.StringVar(value="")
        self.aq_mode = pv("aq_mode", "Sample")
        self.aq_avg = pv("aq_avg", "16")
        self.aq_persist = pv("aq_persist", "(keep)")
        self.aq_style = pv("aq_style", "(keep)")
        self.aq_format = pv("aq_format", "(keep)")
        self.cur_mode = pv("cur_mode", "Off")
        self.cur_src = pv("cur_src", "CH1")
        self.cur_vars = {k: tk.StringVar(value="") for k in ("x1", "x2", "y1", "y2")}
        self.cur_exp = {}   # k -> power of ten (in base units) of the digit chosen with the mouse
        self.cur_text = tk.StringVar(value="")

        self.col_preset = pv("col_preset", SDS_PRESET)
        self.col_dark = pv("col_dark", True)
        self.col_hex = {1: pv("col_1", COLOR_PRESETS[SDS_PRESET][1]),
                        2: pv("col_2", COLOR_PRESETS[SDS_PRESET][2]),
                        "MATH": pv("col_math", COLOR_PRESETS[SDS_PRESET]["MATH"])}
        self.col_swatch = {}

        self.cap_vars = {k: pv(f"cap_{k}", k != "points") for k, _ in CAP_ITEMS}
        self.cap_title = pv("cap_title", "")
        self.cap_note = pv("cap_note", "")
        self.cap_format = pv("cap_format", list(CAP_FORMATS)[0])

        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        nb = ttk.Notebook(body)
        nb.pack(side="left", fill="y", padx=(0, 8))
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True)

        # ---- Measure page
        pm = ttk.Frame(nb, padding=8)
        nb.add(pm, text="Measure")
        top = ttk.Frame(pm)
        top.pack(fill="x")
        ttk.Button(top, text="Read measurements", command=self.scope_read_clicked).pack(side="left", padx=3)
        ttk.Checkbutton(top, text="Live", variable=self.sc_live).pack(side="left", padx=6)
        ar = ttk.Frame(pm)
        ar.pack(fill="x", pady=4)
        ttk.Button(ar, text="Autorange CH1", command=lambda: self.scope_autorange(1)).pack(side="left", padx=3)
        ttk.Button(ar, text="Autorange CH2", command=lambda: self.scope_autorange(2)).pack(side="left", padx=3)
        tbl = ttk.Frame(pm)
        tbl.pack(fill="x", pady=8)
        self.sc_cb_type = []
        for c, h in enumerate(("Slot", "Channel", "Measurement", "Value")):
            ttk.Label(tbl, text=h, font=("TkDefaultFont", 10, "bold")).grid(row=0, column=c, sticky="w", padx=4)
        for i in range(len(SCOPE_DEFAULT_SLOTS)):
            ttk.Label(tbl, text=str(i + 1)).grid(row=i + 1, column=0, sticky="w", padx=4)
            ttk.Combobox(tbl, textvariable=self.sc_slot_ch[i], values=["CH1", "CH2", "MATH"], state="readonly",
                         width=6).grid(row=i + 1, column=1, padx=4, pady=1)
            cbt = ttk.Combobox(tbl, textvariable=self.sc_slot_type[i], values=[l for _, l, _ in SCOPE_MEAS],
                               state="readonly", width=10)
            cbt.grid(row=i + 1, column=2, padx=4, pady=1)
            self.sc_cb_type.append(cbt)
            ttk.Label(tbl, textvariable=self.sc_slot_val[i], width=14, font=("TkDefaultFont", 11)).grid(
                row=i + 1, column=3, sticky="w", padx=4)

        # ---- Setup page (vertical / horizontal)
        ps = ttk.Frame(nb, padding=8)
        nb.add(ps, text="Setup")
        heads = ("", "Volts/div", "Coupling", "Probe", "Invert", "BW limit", "Position (div)")
        for c, h in enumerate(heads):
            ttk.Label(ps, text=h, font=("TkDefaultFont", 10, "bold")).grid(row=0, column=c, sticky="w", padx=4)
        for r, ch in enumerate((1, 2), start=1):
            ttk.Label(ps, text=f"CH{ch}").grid(row=r, column=0, sticky="w", padx=4, pady=3)
            ttk.Combobox(ps, textvariable=self.sc_vdiv[ch], values=VDIV_LABELS, state="readonly",
                         width=9).grid(row=r, column=1, padx=4)
            ttk.Combobox(ps, textvariable=self.sc_coup[ch], values=["DC", "AC", "GND"], state="readonly",
                         width=6).grid(row=r, column=2, padx=4)
            ttk.Combobox(ps, textvariable=self.sc_probe[ch], values=["(keep)", "1", "10", "20", "50", "100", "500",
                                                                      "1000"], state="readonly",
                         width=6).grid(row=r, column=3, padx=4)
            ttk.Combobox(ps, textvariable=self.sc_inv[ch], values=["(keep)", "Off", "On"], state="readonly",
                         width=6).grid(row=r, column=4, padx=4)
            ttk.Combobox(ps, textvariable=self.sc_bwl[ch], values=["(keep)", "Off", "On"], state="readonly",
                         width=6).grid(row=r, column=5, padx=4)
            ttk.Entry(ps, textvariable=self.sc_vpos[ch], width=8).grid(row=r, column=6, padx=4)
        ttk.Label(ps, text="Time/div").grid(row=3, column=0, sticky="w", padx=4, pady=(10, 3))
        ttk.Combobox(ps, textvariable=self.sc_tdiv, values=TDIV_LABELS, state="readonly",
                     width=9).grid(row=3, column=1, padx=4, pady=(10, 3))
        ttk.Label(ps, text="Horizontal position").grid(row=3, column=2, columnspan=2, sticky="e", padx=4,
                                                       pady=(10, 3))
        ttk.Entry(ps, textvariable=self.sc_hpos, width=10).grid(row=3, column=4, padx=4, pady=(10, 3))
        bb = ttk.Frame(ps)
        bb.grid(row=4, column=0, columnspan=7, sticky="w", pady=10)
        ttk.Button(bb, text="Apply to scope", command=self.scope_setup_apply).pack(side="left", padx=3)
        ttk.Button(bb, text="Read from scope", command=self.scope_setup_read).pack(side="left", padx=3)
        ttk.Label(ps, text="'(keep)' and empty boxes leave that setting alone. Press 'Read from scope' first so "
                           "the boxes match the scope. Probe is the attenuation (10 = x10 probe); the V/div "
                           "the scope accepts depends on it. Horizontal position is in seconds (e.g. 2 ms). "
                           "The scope's actual settings are read at every capture and written into saved "
                           "pictures.", foreground="gray", wraplength=520,
                  justify="left").grid(row=5, column=0, columnspan=7, sticky="w")

        # ---- Math / FFT page
        pmath = ttk.Frame(nb, padding=8)
        nb.add(pmath, text="Math / FFT")
        ttk.Label(pmath, text="Operation").grid(row=0, column=0, sticky="w", pady=3)
        self.sc_cb_math = ttk.Combobox(pmath, textvariable=self.sc_math_op,
                                       values=["Off", "CH1+CH2", "CH1-CH2", "CH2-CH1", "FFT"],
                                       state="readonly", width=10)
        self.sc_cb_math.grid(row=0, column=1, sticky="w", padx=6)
        self.sc_cb_math.bind("<<ComboboxSelected>>", self.scope_math_vdiv_state)
        ttk.Label(pmath, text="FFT source").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Combobox(pmath, textvariable=self.sc_math_src, values=["CH1", "CH2"], state="readonly",
                     width=10).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(pmath, text="Window").grid(row=2, column=0, sticky="w", pady=3)
        self.sc_cb_win = ttk.Combobox(pmath, textvariable=self.sc_math_win,
                                      values=["Hanning", "Flattop", "Rectangular"], state="readonly", width=12)
        self.sc_cb_win.grid(row=2, column=1, sticky="w", padx=6)
        ttk.Label(pmath, text="Math V/div").grid(row=3, column=0, sticky="w", pady=3)
        self.sc_math_vdiv_cb = ttk.Combobox(pmath, textvariable=self.sc_math_vdiv, values=VDIV_LABELS,
                                            state="readonly", width=10)
        self.sc_math_vdiv_cb.grid(row=3, column=1, sticky="w", padx=6)
        ttk.Button(pmath, text="Apply to scope", command=self.scope_math_apply).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=8)
        zf = ttk.LabelFrame(pmath, text="FFT zoom", padding=6)
        zf.grid(row=5, column=0, columnspan=2, sticky="ew", pady=4)
        ttk.Label(zf, text="Horizontal zoom").grid(row=0, column=0, sticky="w", pady=2)
        ttk.Combobox(zf, textvariable=self.sc_fft_hz, values=["X1", "X2", "X5", "X10"], state="readonly",
                     width=6).grid(row=0, column=1, padx=6)
        ttk.Label(zf, text="Position (%)").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(zf, textvariable=self.sc_fft_hpos, width=8).grid(row=1, column=1, padx=6)
        ttk.Label(zf, text="Vertical zoom").grid(row=2, column=0, sticky="w", pady=2)
        ttk.Combobox(zf, textvariable=self.sc_fft_vz, values=["X0.5", "X1", "X2", "X5", "X10"],
                     state="readonly", width=6).grid(row=2, column=1, padx=6)
        ttk.Label(zf, text="Position (div)").grid(row=3, column=0, sticky="w", pady=2)
        ttk.Entry(zf, textvariable=self.sc_fft_vpos, width=8).grid(row=3, column=1, padx=6)
        ttk.Label(pmath, text="Math V/div is read on the Setup page; FFT uses its own vertical zoom. "
                              "Siglent math is computed in the PC.",
                  foreground="gray").grid(row=6, column=0, columnspan=2, sticky="w", pady=4)

        # ---- Trigger page
        self.trigger_cbs = []
        pt = ttk.Frame(nb, padding=8)
        nb.add(pt, text="Trigger")
        r = 0
        for label, var, vals, attr in (
                ("Type", self.tr_type, ["Edge", "Pulse width"], "tr_cb_type"),
                ("Source", self.tr_src, ["CH1", "CH2", "EXT", "EXT5", "LINE"], "tr_cb_src"),
                ("Slope (edge)", self.tr_slope, ["RISe", "FALL"], None),
                ("Coupling (edge)", self.tr_coup, ["DC", "AC", "HFRej", "LFRej", "NOISErej"], "tr_cb_coup"),
                ("Mode", self.tr_mode, ["AUTO", "NORMal"], None)):
            ttk.Label(pt, text=label).grid(row=r, column=0, sticky="w", pady=2)
            cb = ttk.Combobox(pt, textvariable=var, values=vals, state="readonly", width=11)
            cb.grid(row=r, column=1, sticky="w", padx=6)
            self.trigger_cbs.append((var, cb))
            if attr:
                setattr(self, attr, cb)
            r += 1
        for label, var in (("Level (V, empty = keep)", self.tr_level), ("Holdoff (s, empty = keep)", self.tr_hold)):
            ttk.Label(pt, text=label).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(pt, textvariable=var, width=13).grid(row=r, column=1, sticky="w", padx=6)
            r += 1
        pw = ttk.LabelFrame(pt, text="Pulse width trigger", padding=6)
        pw.grid(row=r, column=0, columnspan=2, sticky="ew", pady=4)
        ttk.Label(pw, text="Width").grid(row=0, column=0, sticky="w", pady=2)
        ttk.Entry(pw, textvariable=self.tr_pw, width=11).grid(row=0, column=1, padx=6)
        ttk.Label(pw, text="Polarity").grid(row=1, column=0, sticky="w", pady=2)
        cb = ttk.Combobox(pw, textvariable=self.tr_pol, values=["POSitive", "NEGative"], state="readonly",
                          width=10)
        cb.grid(row=1, column=1, padx=6)
        self.trigger_cbs.append((self.tr_pol, cb))
        ttk.Label(pw, text="When").grid(row=2, column=0, sticky="w", pady=2)
        cb = ttk.Combobox(pw, textvariable=self.tr_when, values=["EQual", "NOTEqual", "LESSThan", "MOREThan"],
                          state="readonly", width=10)
        cb.grid(row=2, column=1, padx=6)
        self.trigger_cbs.append((self.tr_when, cb))
        r += 1
        tb = ttk.Frame(pt)
        tb.grid(row=r, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Button(tb, text="Apply", command=self.scope_trigger_apply).pack(side="left", padx=2)
        ttk.Button(tb, text="Read", command=self.scope_trigger_read).pack(side="left", padx=2)
        ttk.Button(tb, text="Level to 50 %", command=self.scope_trigger_50).pack(side="left", padx=2)
        ttk.Button(tb, text="Force", command=self.scope_trigger_force).pack(side="left", padx=2)
        r += 1
        ttk.Label(pt, textvariable=self.tr_state, foreground="gray", wraplength=330,
                  justify="left").grid(row=r, column=0, columnspan=2, sticky="w")

        # ---- Acquire page
        pa = ttk.Frame(nb, padding=8)
        nb.add(pa, text="Acquire")
        ab = ttk.Frame(pa)
        ab.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        for text, cmd in (("Run", self.scope_run), ("Stop", self.scope_stop), ("Single", self.scope_single),
                          ("Autoset", self.scope_autoset)):
            ttk.Button(ab, text=text, command=cmd).pack(side="left", padx=2)
        ttk.Label(pa, text="Mode").grid(row=1, column=0, sticky="w", pady=2)
        self.aq_cb_mode = ttk.Combobox(pa, textvariable=self.aq_mode, values=[l for _, l in P.SCOPE_ACQ_MODES],
                                       state="readonly", width=12)
        self.aq_cb_mode.grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(pa, text="Average count").grid(row=2, column=0, sticky="w", pady=2)
        ttk.Combobox(pa, textvariable=self.aq_avg, values=["4", "16", "64", "128"], state="readonly",
                     width=12).grid(row=2, column=1, sticky="w", padx=6)
        for r2, (label, var, vals) in enumerate((
                ("Persistence", self.aq_persist, ["(keep)", "OFF", "1", "2", "5", "INFinite", "AUTO"]),
                ("Display style", self.aq_style, ["(keep)", "VECtors", "DOTs"]),
                ("Display format", self.aq_format, ["(keep)", "YT", "XY"])), start=3):
            ttk.Label(pa, text=label).grid(row=r2, column=0, sticky="w", pady=2)
            ttk.Combobox(pa, textvariable=var, values=vals, state="readonly", width=12).grid(
                row=r2, column=1, sticky="w", padx=6)
        ttk.Button(pa, text="Apply", command=self.scope_acq_apply).grid(row=6, column=0, sticky="w", pady=8)
        ttk.Label(pa, text="Run / Stop / Single act on the scope's acquisition. A capture stops the scope for a "
                           "moment and only restarts it if it was running.", foreground="gray", wraplength=330,
                  justify="left").grid(row=7, column=0, columnspan=2, sticky="w")

        # ---- Cursors page (software cursors on the captured plot)
        pc = ttk.Frame(nb, padding=8)
        nb.add(pc, text="Cursors")
        ttk.Label(pc, text="Mode").grid(row=0, column=0, sticky="w", pady=3)
        cb1 = ttk.Combobox(pc, textvariable=self.cur_mode, values=["Off", "Time", "Voltage", "Both"],
                           state="readonly", width=10)
        cb1.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(pc, text="Read value of").grid(row=1, column=0, sticky="w", pady=3)
        cb2 = ttk.Combobox(pc, textvariable=self.cur_src, values=["CH1", "CH2", "MATH"], state="readonly", width=10)
        cb2.grid(row=1, column=1, sticky="w", padx=6)
        cb1.bind("<<ComboboxSelected>>", self.cursor_refresh)
        cb2.bind("<<ComboboxSelected>>", self.cursor_refresh)
        for r, (k, label) in enumerate((("x1", "X1 (time / freq)"), ("x2", "X2"),
                                        ("y1", "Y1 (volts / dB)"), ("y2", "Y2")), start=2):
            ttk.Label(pc, text=label).grid(row=r, column=0, sticky="w", pady=3)
            e = ttk.Entry(pc, textvariable=self.cur_vars[k], width=18)
            e.grid(row=r, column=1, sticky="w", padx=6)
            e.bind("<Return>", lambda ev, k=k: self.cursor_entry(k))
            e.bind("<FocusOut>", lambda ev, k=k: self.cursor_entry(k))
            e.bind("<ButtonRelease-1>", lambda ev, k=k: self.cursor_click(k, ev))
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                e.bind(seq, lambda ev, k=k: self.cursor_wheel(k, ev))
        ttk.Button(pc, text="Reset cursors", command=self.cursor_reset).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Label(pc, text="Capture a waveform, set the mode, then drag the dashed lines on the plot with the "
                           "mouse, or type exact positions (e.g. 1.5 ms, 2k, 300 mV). With MATH + FFT the "
                           "cursors move to the FFT plot and read frequency and dB. For fine adjustment click "
                           "on a digit in a box and turn the mouse wheel: that digit goes up / down. Cursor "
                           "values are also written into saved pictures.", foreground="gray", wraplength=330,
                  justify="left").grid(row=7, column=0, columnspan=2, sticky="w")

        # ---- Display page (kleuren)
        pd = ttk.Frame(nb, padding=8)
        nb.add(pd, text="Display")
        ttk.Label(pd, text="Kleurenschema").grid(row=0, column=0, sticky="w", pady=3)
        cbp = ttk.Combobox(pd, textvariable=self.col_preset, values=list(COLOR_PRESETS) + [CUSTOM],
                           state="readonly", width=28)
        cbp.grid(row=0, column=1, columnspan=2, sticky="w", padx=6)
        cbp.bind("<<ComboboxSelected>>", self.colors_preset_changed)
        for r, (key, label) in enumerate(((1, "CH1"), (2, "CH2"), ("MATH", "Math / FFT")), start=1):
            ttk.Label(pd, text=label).grid(row=r, column=0, sticky="w", pady=3)
            sw = tk.Label(pd, width=4, background=self.col_hex[key].get(), relief="solid")
            sw.grid(row=r, column=1, sticky="w", padx=6)
            ttk.Button(pd, text="Kies…", command=lambda k=key: self.colors_pick(k)).grid(row=r, column=2)
            self.col_swatch[key] = sw
        ttk.Checkbutton(pd, text="Zwarte achtergrond (zoals de scope)", variable=self.col_dark,
                        command=self.colors_apply).grid(row=4, column=0, columnspan=3, sticky="w", pady=8)
        ttk.Label(pd, text="Bij het verbinden wordt het schema van de scope gekozen, tenzij je 'Eigen' "
                           "hebt ingesteld. De Math-kleur is een gok, pas die gerust aan naar jouw scope.",
                  foreground="gray", wraplength=330, justify="left").grid(row=5, column=0, columnspan=3,
                                                                          sticky="w")
        self.colors_apply(redraw=False)

        # ---- Bijschrift page
        pcp = ttk.Frame(nb, padding=8)
        nb.add(pcp, text="Bijschrift")
        ttk.Label(pcp, text="Formaat").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Combobox(pcp, textvariable=self.cap_format, values=list(CAP_FORMATS), state="readonly",
                     width=28).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(pcp, text="Titel (leeg = standaard)").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(pcp, textvariable=self.cap_title, width=32).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(pcp, text="Opmerking").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(pcp, textvariable=self.cap_note, width=32).grid(row=2, column=1, sticky="w", padx=6)
        for r, (k, label) in enumerate(CAP_ITEMS, start=3):
            ttk.Checkbutton(pcp, text=label, variable=self.cap_vars[k]).grid(
                row=r, column=0, columnspan=2, sticky="w")
        ttk.Label(pcp, text="Bepaalt wat er onder de opgeslagen plaatjes (Save picture) komt te staan.",
                  foreground="gray", wraplength=330, justify="left").grid(
            row=len(CAP_ITEMS) + 3, column=0, columnspan=2, sticky="w", pady=6)       

       # ---- right side: capture bar, plot, cursor readout
        bar = ttk.Frame(right)
        bar.pack(side="top", fill="x")
        ttk.Label(bar, text="Waveform capture:").pack(side="left", padx=3)
        ttk.Checkbutton(bar, text="CH1", variable=self.sc_ch[1]).pack(side="left")
        ttk.Checkbutton(bar, text="CH2", variable=self.sc_ch[2]).pack(side="left")
        ttk.Checkbutton(bar, text="Math", variable=self.sc_ch["MATH"]).pack(side="left")
        ttk.Button(bar, text="Capture", command=self.scope_capture).pack(side="left", padx=8)
        ttk.Button(bar, text="Save CSV…", command=self.scope_save).pack(side="left", padx=3)
        ttk.Button(bar, text="Save picture…", command=self.scope_save_picture).pack(side="left", padx=3)
        ttk.Label(right, textvariable=self.cur_text, justify="left", font="TkFixedFont").pack(
            side="bottom", fill="x", pady=(2, 0))
        plot = ttk.Frame(right)
        plot.pack(side="top", fill="both", expand=True, pady=4)
        self.fig_scope, self.canvas_scope = self.make_plot(plot, self.scope_save_picture)
        self.cursor_connect()

        self.start_live(self.sc_live, "scope", self.scope_make_read, self.scope_update, 800)

    def scope_slots(self):
        by_label = {label: (t, unit) for t, label, unit in SCOPE_MEAS}
        out = []
        for i in range(len(self.sc_slot_ch)):
            t, unit = by_label[self.sc_slot_type[i].get()]
            raw_ch = self.sc_slot_ch[i].get()
            out.append((i + 1, "MATH" if raw_ch == "MATH" else int(raw_ch[2]), t, unit))
        return out

    def scope_make_read(self):
        return functools.partial(self.scope_read, self.scope_slots())

    def scope_read(self, slots):
        with self.locks["scope"]:
            s = self.dev["scope"]
            vals = [s.slot_value(n, ch, t) for n, ch, t, _ in slots]
        return [(v, slots[i][3]) for i, v in enumerate(vals)]

    def scope_update(self, res):
        for i, (v, unit) in enumerate(res):
            self.sc_slot_val[i].set(eng(v, unit))

    @ui_guard
    def scope_read_clicked(self):
        self.read_once("scope", self.scope_make_read, self.scope_update)

    @ui_guard
    def scope_autorange(self, ch):
        self.need("scope")

        def work():
            with self.locks["scope"]:
                return self.dev["scope"].autorange(ch)
        self.run_bg(work, lambda v, err: self.set_status(
            f"Error: {err}" if err else f"CH{ch} set to {eng(v, 'V')}/div"))

    @staticmethod
    def read_curve(s):
        """Read a binary CURVe? block without depending on a terminator character."""
        s.write("CURVe?")
        try:
            buf = s.read_raw()
            while True:
                i = buf.index(b"#")
                nd = int(buf[i + 1:i + 2])
                n = int(buf[i + 2:i + 2 + nd])
                start = i + 2 + nd
                if len(buf) >= start + n:
                    return np.frombuffer(buf[start:start + n], dtype=np.int8).astype(float)
                buf += s.read_raw()
        except pyvisa.errors.VisaIOError as e:
            raise RuntimeError(f"no binary data after 'CURVe?' ({e.abbreviation})")
        except ValueError:
            raise RuntimeError("unexpected reply to 'CURVe?' (not a binary block)")

    @staticmethod
    def read_waveform(scope, chs, math_expr=None, fft_cmds=()):
        """Returns (data, errors). chs may contain 1, 2 and "MATH"; working channels are returned
        even if another one fails."""
        s = scope.inst
        old_timeout = s.timeout
        out, errors, info = {}, {}, {}
        stopped = False

        # scope setup, for the saved pictures (short timeout, gives up after two failures)
        s.timeout = 1500
        bad = 0
        time.sleep(0.1)

        def tq(key, cmd, conv=float):
            nonlocal bad
            if bad >= 2:
                return
            try:
                info[key] = conv(scope.query(cmd))
            except Exception:
                bad += 1
            time.sleep(0.03)

        tq("acq_state", "ACQuire:STATE?", str)
        for c in (1, 2):
            tq(f"vdiv{c}", f"CH{c}:SCAle?")
            tq(f"coup{c}", f"CH{c}:COUPling?", str)
            tq(f"probe{c}", f"CH{c}:PROBe?")
            tq(f"on{c}", f"SELect:CH{c}?", str)
        tq("tdiv", "HORizontal:MAIn:SCAle?")
        tq("hpos", "HORizontal:MAIn:POSition?")
        tq("acq", "ACQuire:MODe?", str)
        tq("trig_src", "TRIGger:MAIn:EDGE:SOUrce?", str)
        tq("trig_slope", "TRIGger:MAIn:EDGE:SLOpe?", str)
        tq("trig_level", "TRIGger:MAIn:LEVel?")
        s.timeout = 5000

        def w(cmd, pause=0.1):
            scope.write(cmd)
            time.sleep(pause)   # the TDS2000B needs a pause after writes before it answers queries

        def q(cmd, alt):
            err = None
            for c in (cmd, alt, cmd):   # prefixed form first, then the plain form
                try:
                    return float(scope.query(c))
                except ma.InstrumentError as e:
                    err = e
                    time.sleep(0.3)
            raise err

        def grab(ch):
            nonlocal stopped
            name = "MATH" if ch == "MATH" else f"CH{ch}"
            try:
                if scope.query(f"SELect:{name}?") in ("0", "OFF"):
                    raise RuntimeError(f"{name} is switched off on the scope")
            except ma.InstrumentError:
                pass   # could not tell, just try to read it
            w(f"DATa:SOUrce {name}", 0.3)
            w("DATa:ENCdg RIBinary")
            w("DATa:WIDth 1")
            w("DATa:STARt 1")
            w("DATa:STOP 2500")
            ymult = q(f"WFMPre:{name}:YMUlt?", "WFMPre:YMUlt?")
            yzero = q(f"WFMPre:{name}:YZEro?", "WFMPre:YZEro?")
            yoff = q(f"WFMPre:{name}:YOFf?", "WFMPre:YOFf?")
            xincr = q(f"WFMPre:{name}:XINcr?", "WFMPre:XINcr?")
            if not stopped:
                w("ACQuire:STATE STOP")
                stopped = True
            try:
                s.read_termination = None
                try:
                    raw = App.read_curve(s)
                finally:
                    s.read_termination = "\n"
            except RuntimeError as first:
                # binary read failed: clear the link and retry with plain-text data
                try:
                    s.clear()
                except Exception:
                    pass
                try:
                    w("DATa:ENCdg ASCIi")
                    raw = np.array(s.query_ascii_values("CURVe?"), dtype=float)
                except Exception as second:
                    raise RuntimeError(f"Binary: {first}. ASCII: {second}")
            vals = (raw - yoff) * ymult + yzero
            return np.arange(len(vals)) * xincr, vals

        try:
            if "MATH" in chs and math_expr:
                try:   # define and show the math waveform before stopping, so it has data
                    w(f'MATH:DEFINE "{math_expr}"', 0.3)
                    for c in fft_cmds:
                        w(c)
                    w("SELect:MATH ON", 0.7)
                except Exception as e:
                    errors["MATH"] = str(e)
            for ch in chs:
                if ch in errors:
                    continue
                try:
                    out[ch] = grab(ch)
                except Exception as e:
                    errors[ch] = str(e)
        finally:
            s.timeout = old_timeout
            if stopped and str(info.get("acq_state", "1")).strip().upper() not in ("0", "STOP"):
                try:
                    scope.write("ACQuire:STATE RUN")
                except Exception:
                    pass
        return out, errors, info

    def math_expr(self):
        op = self.sc_math_op.get()
        if op == "Off":
            return None
        if op == "FFT":
            return f"FFT ({self.sc_math_src.get()}, {self.sc_math_win.get().upper()})"
        return op

    def fft_cmds(self, expr):
        """SCPI commands for the FFT zoom settings (empty unless the operation is FFT)."""
        if not expr or not expr.startswith("FFT"):
            return []
        hz = float(self.sc_fft_hz.get()[1:])
        vz = float(self.sc_fft_vz.get()[1:])
        hpos = num(self.sc_fft_hpos, "FFT horizontal position", 0, 100)
        vpos = num(self.sc_fft_vpos, "FFT vertical position", -20, 20)
        return [f"MATH:FFT:HORizontal:SCAle {hz:g}", f"MATH:FFT:HORizontal:POSition {hpos:g}",
                f"MATH:FFT:VERtical:SCAle {vz:g}", f"MATH:FFT:VERtical:POSition {vpos:g}"]

    def math_cmds(self, expr):
        cmds = self.fft_cmds(expr)
        if expr and not expr.startswith("FFT"):
            vdiv = lookup(VDIV_BY_LABEL, self.sc_math_vdiv, "Math volts/div")
            cmds.append(f"MATH:VERTical:SCAle {vdiv:.3E}")
        return cmds

    def scope_math_vdiv_state(self, *_):
        state = "disabled" if self.scope_is_sds() or self.sc_math_op.get() == "FFT" else "readonly"
        self.sc_math_vdiv_cb.configure(state=state)

    @ui_guard
    def scope_math_apply(self):
        self.need("scope")
        if self.scope_is_sds():
            self.set_status("This scope: math / FFT is computed in the PC when you capture (tick 'Math' next to "
                            "Capture). Nothing needs to be sent to the scope; FFT zoom is not used.")
            return
        expr = self.math_expr()
        cmds = self.math_cmds(expr)
        self.save_config()

        def work():
            with self.locks["scope"]:
                sc = self.dev["scope"]
                if expr:
                    sc.write(f'MATH:DEFINE "{expr}"')
                    time.sleep(0.3)
                    for c in cmds:
                        sc.write(c)
                        time.sleep(0.1)
                    sc.write("SELect:MATH ON")
                else:
                    sc.write("SELect:MATH OFF")
        self.run_bg(work, self.report(f"Scope math: {expr or 'off'}"))

    @ui_guard
    def scope_capture(self):
        self.need("scope")
        chs = [c for c in (1, 2) if self.sc_ch[c].get()]
        expr = self.math_expr()
        fft_cmds = []
        if self.sc_ch["MATH"].get():
            if not expr:
                raise ValueError("Choose a math operation (not 'Off') to capture the math waveform.")
            fft_cmds = [] if self.scope_is_sds() else self.math_cmds(expr)
            chs.append("MATH")
        if not chs:
            raise ValueError("Tick CH1, CH2 and/or Math next to 'Waveform capture'.")
        kind = "FFT" if expr and expr.startswith("FFT") and "MATH" in chs else "time"
        if self.scope_is_sds():
            fft_cmds = []
        cap_gui = {"math": expr, "idn": self.idns.get("scope", ""),
                   "fft_zoom": (self.sc_fft_hz.get(), self.sc_fft_hpos.get(), self.sc_fft_vz.get(),
                                self.sc_fft_vpos.get()) if kind == "FFT" and "MATH" in chs
                   and not self.scope_is_sds() else None}

        def work():
            with self.locks["scope"]:
                if self.scope_is_sds():
                    return self.dev["scope"].capture(chs, expr)
                return self.read_waveform(self.dev["scope"], chs, expr, fft_cmds)

        def done(res, err):
            if err:
                self.set_status(f"Capture failed: {err}")
                messagebox.showerror("Capture failed", str(err))
                return
            data, errors, info = res
            if data:
                info.update(cap_gui)
                info["time"] = datetime.now()
                self.last_info = info
                self.last_wave = data
                self.last_math_kind = kind
                self.plot_wave(data, kind)
                self.set_status("Waveform captured." + (" Some channels failed." if errors else ""))
            if errors:
                msg = "\n".join(f"{k if isinstance(k, str) else f'CH{k}'}: {text}"
                                for k, text in sorted(errors.items(), key=lambda kv: str(kv[0])))
                if data:
                    messagebox.showwarning("Capture incomplete - plotted what worked", msg)
                else:
                    self.set_status("Capture failed.")
                    messagebox.showerror("Capture failed", msg)
        self.set_status("Capturing waveform… (waiting for the scope)")
        self.run_bg(work, done)

    def plot_wave(self, data, math_kind=None):
        self.plot_ctx = render_wave(self.fig_scope, data, math_kind)
        self.cur_lines = {}
        self.cursor_refresh()

    # ---------------- kleuren ----------------
    def colors_apply(self, redraw=True):
        for k, v in self.col_hex.items():
            WAVE_COLORS[k] = v.get()
            self.col_swatch[k].config(background=v.get())
        WAVE_STYLE["dark"] = bool(self.col_dark.get())
        if redraw and self.last_wave:
            self.plot_wave(self.last_wave, self.last_math_kind)

    def colors_preset_changed(self, *_):
        preset = COLOR_PRESETS.get(self.col_preset.get())
        if preset:
            for k, v in self.col_hex.items():
                v.set(preset[k])
        self.colors_apply()

    def colors_pick(self, key):
        rgb, hexcode = colorchooser.askcolor(color=self.col_hex[key].get(), parent=self,
                                             title="Kies een kleur")
        if hexcode:
            self.col_hex[key].set(hexcode)
            self.col_preset.set(CUSTOM)
            self.colors_apply()

    # ---------------- software cursors ----------------
    def cursor_panel(self, ctx=None):
        ctx = ctx or self.plot_ctx
        if not ctx or not ctx["panels"]:
            return None
        return pick_panel(ctx, self.cur_src.get())

    def cursor_refresh(self, *_):
        """Re-create the cursor lines on the current plot and update the readout."""
        for artist in self.cur_lines.values():
            if artist.axes is not None:
                artist.remove()
        self.cur_lines = {}
        info = self.cursor_panel()
        mode = self.cur_mode.get()
        if info is None:
            self.cur_text.set("")
            return
        pn, name = info
        if mode != "Off":
            if not self.cur or self.cur_panel_name != name:
                self.cur = cursor_defaults(pn)
                self.cur_panel_name = name
            self.cur_lines = draw_cursors(pn, self.cur, mode)
        self.cursor_sync()
        self.canvas_scope.draw_idle()

    def cursor_sync(self):
        info = self.cursor_panel()
        mode = self.cur_mode.get()
        if info is None or mode == "Off" or not self.cur:
            for v in self.cur_vars.values():
                v.set("")
            self.cur_text.set("")
            return
        pn, _ = info
        for k, v in self.cur_vars.items():
            v.set(fmt_fine(self.cur[k], pn["xunit"] if k[0] == "x" else pn["yunit"]))
        self.cur_text.set("\n".join(cursor_readout(pn, self.cur, mode, self.cur_src.get())))

    def cursor_reset(self):
        info = self.cursor_panel()
        if info is None:
            return
        self.cur = cursor_defaults(info[0])
        self.cur_panel_name = info[1]
        if self.cur_mode.get() == "Off":
            self.cur_mode.set("Both")
        self.cursor_refresh()

    def cursor_entry(self, k):
        if self.cur_mode.get() == "Off" or not self.cur:
            return
        try:
            self.cur[k] = parse_si(self.cur_vars[k].get())
        except ValueError:
            pass
        info = self.cursor_panel()
        if info is not None:
            cursor_link(info[0], self.cur, k, self.cur_src.get())
        self.cursor_refresh()

    def cursor_click(self, k, ev):
        """Clicking a digit selects it; the mouse wheel then changes just that digit."""
        e = ev.widget
        if self.cur_mode.get() == "Off" or not self.cur:
            return
        try:
            if e.selection_present() and e.index("sel.last") - e.index("sel.first") > 1:
                return    # the user is selecting text, leave it alone
        except Exception:
            pass
        text = e.get()
        idx = None
        for i in range(len(text)):
            bb = e.bbox(i)
            if bb and bb[0] <= ev.x < bb[0] + bb[2]:
                idx = i
                break
        exp = digit_exponent(text, idx) if idx is not None else None
        if exp is None:
            self.cur_exp.pop(k, None)
            return
        self.cur_exp[k] = round(exp + math.log10(_unit_scale(text)))
        e.selection_range(idx, idx + 1)
        e.icursor(idx)

    def cursor_wheel(self, k, ev):
        if self.cur_mode.get() == "Off" or not self.cur:
            return "break"
        e = ev.widget
        direction = 1 if getattr(ev, "num", 0) == 4 or getattr(ev, "delta", 0) > 0 else -1
        text = e.get()
        try:
            parse_si(text)
        except ValueError:
            return "break"
        scale = _unit_scale(text)
        if k in self.cur_exp:
            exp_abs = self.cur_exp[k]
        else:    # no digit chosen yet: use the finest one shown
            exp_abs = round(-len(_NUMTXT.match(text).group(4)) + math.log10(scale))
            self.cur_exp[k] = exp_abs
        try:
            self.cur[k] = parse_si(wheel_step(text, round(exp_abs - math.log10(scale)), direction))
        except ValueError:
            return "break"
        info = self.cursor_panel()
        if info is not None:
            cursor_link(info[0], self.cur, k, self.cur_src.get())
        self.cursor_refresh()
        t2 = e.get()
        idx = digit_index(t2, round(exp_abs - math.log10(_unit_scale(t2))))
        if idx is not None:
            e.selection_range(idx, idx + 1)
            e.icursor(idx)
        return "break"

    def cursor_move(self, k, pn):
        a = self.cur_lines
        if k not in a:
            return
        if k[0] == "x":
            x = self.cur[k] * pn["xscale"]
            a[k].set_xdata([x, x])
            a["lbl_" + k].set_x(x)
        else:
            y = self.cur[k]
            a[k].set_ydata([y, y])
            a["lbl_" + k].set_y(y)

    def cursor_connect(self):
        c = self.canvas_scope
        c.mpl_connect("button_press_event", self.cursor_press)
        c.mpl_connect("motion_notify_event", self.cursor_motion)
        c.mpl_connect("button_release_event", self.cursor_release)

    def cursor_press(self, ev):
        if self.cur_mode.get() == "Off" or not self.cur_lines or ev.inaxes is None or ev.button != 1:
            return
        tb = self.canvas_scope.tb
        if getattr(tb.mode, "value", tb.mode):   # zoom / pan tool active: leave the mouse to it
            return
        info = self.cursor_panel()
        if info is None or ev.inaxes is not info[0]["ax"]:
            return
        pn = info[0]
        ax, xs = pn["ax"], pn["xscale"]
        best, best_d = None, 10.0
        for k in self.cur_lines:
            if k.startswith("lbl_"):
                continue
            if k[0] == "x":
                d = abs(ax.transData.transform((self.cur[k] * xs, 0))[0] - ev.x)
            else:
                d = abs(ax.transData.transform((0, self.cur[k]))[1] - ev.y)
            if d < best_d:
                best, best_d = k, d
        self._drag = best

    def cursor_motion(self, ev):
        k = self._drag
        if not k or ev.inaxes is None:
            return
        info = self.cursor_panel()
        if info is None or ev.inaxes is not info[0]["ax"]:
            return
        pn = info[0]
        self.cur[k] = ev.xdata / pn["xscale"] if k[0] == "x" else ev.ydata
        cursor_link(pn, self.cur, k, self.cur_src.get())
        self.cursor_move(k, pn)
        self.cursor_move(("y" if k[0] == "x" else "x") + k[1], pn)
        self.cursor_sync()
        self.canvas_scope.draw_idle()

    def cursor_release(self, ev):
        self._drag = None

    # ---------------- scope setup: volts/div, coupling, time/div ----------------
    @ui_guard
    def scope_setup_apply(self):
        self.need("scope")
        cmds = []
        for c in (1, 2):
            v = lookup(VDIV_BY_LABEL, self.sc_vdiv[c], f"CH{c} volts/div")
            cmds += [f"CH{c}:COUPling {self.sc_coup[c].get()}", f"CH{c}:SCAle {v:g}"]
            if self.sc_probe[c].get() != "(keep)":
                cmds.append(f"CH{c}:PROBe {self.sc_probe[c].get()}")
            for var, name in ((self.sc_inv[c], "INVert"), (self.sc_bwl[c], "BANdwidth")):
                if var.get() in ("On", "Off"):
                    cmds.append(f"CH{c}:{name} {var.get().upper()}")
            if self.sc_vpos[c].get().strip():
                cmds.append(f"CH{c}:POSition {num(self.sc_vpos[c], f'CH{c} position', -50, 50):g}")
        tdiv = lookup(TDIV_BY_LABEL, self.sc_tdiv, "Time/div")
        cmds.append(f"HORizontal:MAIn:SCAle {tdiv:.3E}")
        if self.sc_hpos.get().strip():
            cmds.append(f"HORizontal:MAIn:POSition {parse_si(self.sc_hpos.get()):.3E}")
        if self.scope_is_sds():
            cmds = []
            for c in (1, 2):
                v = lookup(VDIV_BY_LABEL, self.sc_vdiv[c], f"CH{c} volts/div")
                if self.sc_probe[c].get() != "(keep)":
                    cmds.append(f"C{c}:ATTN {self.sc_probe[c].get()}")
                cmds += [f"C{c}:CPL {dict(DC='D1M', AC='A1M', GND='GND')[self.sc_coup[c].get()]}",
                         f"C{c}:VDIV {ma.sds_si(v, 'V')}"]
                if self.sc_inv[c].get() in ("On", "Off"):
                    cmds.append(f"C{c}:INVS {self.sc_inv[c].get().upper()}")
                if self.sc_bwl[c].get() in ("On", "Off"):
                    cmds.append(f"BWL C{c},{self.sc_bwl[c].get().upper()}")
                if self.sc_vpos[c].get().strip():
                    cmds.append(f"C{c}:OFST {ma.sds_si(-num(self.sc_vpos[c], f'CH{c} position', -50, 50) * v, 'V')}")
            cmds.append(f"TDIV {ma.sds_si(tdiv, 'S')}")
            if self.sc_hpos.get().strip():
                cmds.append(f"TRDL {ma.sds_si(parse_si(self.sc_hpos.get()), 'S')}")
        self.save_config()
        if not self.scope_is_sds():   # probe first, so the V/div that follows is valid for it
            cmds.sort(key=lambda c: 0 if ":PROBe" in c else 1)
        self.send_cmds("scope", cmds, "Scope setup applied (use 'Read from scope' to see what it accepted)",
                       pause=0.15, after=0.1)

    @ui_guard
    def scope_setup_read(self):
        self.need("scope")

        def work():
            res = {}
            with self.locks["scope"]:
                sc = self.dev["scope"]
                old = sc.inst.timeout
                sc.inst.timeout = 1500
                try:
                    if isinstance(sc, ma.SDS1000XE):
                        return sc.read_setup()
                    qs = []
                    for c in (1, 2):
                        qs += [(f"v{c}", f"CH{c}:SCAle?", float), (f"c{c}", f"CH{c}:COUPling?", str),
                               (f"p{c}", f"CH{c}:PROBe?", float), (f"i{c}", f"CH{c}:INVert?", str),
                               (f"b{c}", f"CH{c}:BANdwidth?", str), (f"y{c}", f"CH{c}:POSition?", float)]
                    qs += [("t", "HORizontal:MAIn:SCAle?", float), ("h", "HORizontal:MAIn:POSition?", float),
                           ("mv", "MATH:VERTical:SCAle?", float)]
                    for key, cmd, conv in qs:
                        try:
                            res[key] = conv(sc.query(cmd))
                        except Exception as e:
                            if key == "mv":
                                res["mv_error"] = str(e)
                        time.sleep(0.05)
                finally:
                    sc.inst.timeout = old
            return res

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
                return
            if not res:
                self.set_status("The scope did not answer. Try again.")
                return
            onoff = lambda x: "On" if x.strip().upper() in ("1", "ON") else "Off"   # noqa: E731
            for c in (1, 2):
                if f"v{c}" in res:
                    self.sc_vdiv[c].set(nearest_label(VDIV_STEPS, VDIV_LABELS, res[f"v{c}"]))
                if res.get(f"c{c}") in ("AC", "DC", "GND"):
                    self.sc_coup[c].set(res[f"c{c}"])
                if f"p{c}" in res:
                    self.sc_probe[c].set(f"{res[f'p{c}']:g}")
                if f"i{c}" in res:
                    self.sc_inv[c].set(onoff(res[f"i{c}"]))
                if f"b{c}" in res:
                    self.sc_bwl[c].set(onoff(res[f"b{c}"]))
                if f"y{c}" in res:
                    self.sc_vpos[c].set(f"{res[f'y{c}']:g}")
            if "t" in res:
                self.sc_tdiv.set(nearest_label(TDIV_STEPS, TDIV_LABELS, res["t"]))
            if "h" in res:
                self.sc_hpos.set(eng(res["h"], "s"))
            if "mv" in res:
                self.sc_math_vdiv.set(nearest_label(VDIV_STEPS, VDIV_LABELS, res["mv"]))
            self.save_config()
            status = "Scope setup read from the scope."
            if "mv_error" in res:
                status += f" Math V/div was not read: {res['mv_error']}"
            self.set_status(status)
        self.run_bg(work, done)

    # ---------------- scope: profile, trigger, acquire ----------------
    TRIG_TYPES = {"Edge": "EDGE", "Pulse width": "PULse"}
    ACQ_MODES = {label: scpi for scpi, label in P.SCOPE_ACQ_MODES}

    def scope_is_sds(self):
        return isinstance(self.dev.get("scope"), ma.SDS1000XE)

    def scope_apply_profile(self, prof):
        """Limit the scope lists in the GUI to what this scope model has (and what verified OK)."""
        self.sc_math_vdiv_cb.configure(
            state="disabled" if prof.get("flavor") == "sds" or self.sc_math_op.get() == "FFT" else "readonly")
        ok = lambda cid: self.cap_ok("scope", cid)   # noqa: E731
        has = {c["id"] for c in prof["caps"]}
        meas = [m for m in SCOPE_MEAS if m[0] in prof["meas"] and ok("meas:" + m[0])] or SCOPE_MEAS
        labels = [l for _, l, _ in meas]
        for cb in self.sc_cb_type:
            cb.config(values=labels)
        for var in self.sc_slot_type:
            if var.get() not in labels:
                var.set(labels[0])
        ops = [o for o in prof["math_ops"] if "CH3" not in o and "CH4" not in o and ok("math:" + o)]
        ops = ["Off"] + ops + (["FFT"] if ok("math:FFT") else [])
        self.sc_cb_math.config(values=ops)
        if self.sc_math_op.get() not in ops:
            self.sc_math_op.set("Off")
        types = [l for scpi, l in P.SCOPE_TRIGGER_TYPES
                 if scpi in ("EDGE", "PULse") and "trigtype:" + scpi in has and ok("trigtype:" + scpi)]
        self.tr_cb_type.config(values=types or ["Edge"])
        if self.tr_type.get() not in (types or ["Edge"]):
            self.tr_type.set("Edge")
        srcs = [x for x in prof["trig_sources"] if x in ("CH1", "CH2", "EXT", "EXT5", "LINE")]
        self.tr_cb_src.config(values=srcs)
        if self.tr_src.get() not in srcs:
            self.tr_src.set(srcs[0])
        modes = [l for scpi, l in P.SCOPE_ACQ_MODES if "acq:" + scpi in has and ok("acq:" + scpi)] or ["Sample"]
        coups = ["DC", "AC", "HFRej", "LFRej"] + ([] if prof.get("flavor") == "sds" else ["NOISErej"])
        self.tr_cb_coup.config(values=coups)
        if self.tr_coup.get() not in coups:
            self.tr_coup.set("DC")
        wins = prof.get("windows", ["Hanning", "Flattop", "Rectangular"])
        self.sc_cb_win.config(values=wins)
        if self.sc_math_win.get() not in wins:
            self.sc_math_win.set(wins[0])
        self.aq_cb_mode.config(values=modes)
        if self.aq_mode.get() not in modes:
            self.aq_mode.set(modes[0])

    @ui_guard
    def scope_trigger_apply(self):
        self.need("scope")
        ty = self.tr_type.get()
        if ty not in self.TRIG_TYPES:
            raise ValueError("Trigger type: pick a value from the list")
        src = self.tr_src.get()
        if self.scope_is_sds():
            return self.sds_trigger_apply(ty, src)
        pre = "TRIGger:MAIn:EDGE" if ty == "Edge" else "TRIGger:MAIn:PULse"
        cmds = [f"TRIGger:MAIn:TYPe {self.TRIG_TYPES[ty]}", f"{pre}:SOUrce {src}"]
        if ty == "Edge":
            cmds += [f"{pre}:SLOpe {self.tr_slope.get()}", f"{pre}:COUPling {self.tr_coup.get()}"]
        else:
            cmds += [f"{pre}:WIDth:WIDth {parse_si(self.tr_pw.get()):.3E}",
                     f"{pre}:WIDth:POLarity {self.tr_pol.get()}", f"{pre}:WIDth:WHEN {self.tr_when.get()}"]
        cmds.append(f"TRIGger:MAIn:MODe {self.tr_mode.get()}")
        if self.tr_level.get().strip() and src not in ("EXT", "EXT5", "LINE"):
            cmds.append(f"TRIGger:MAIn:LEVel {parse_si(self.tr_level.get()):g}")
        if self.tr_hold.get().strip():
            cmds.append(f"TRIGger:MAIn:HOLDOff:VALue {parse_si(self.tr_hold.get()):.3E}")
        self.save_config()
        self.send_cmds("scope", cmds, "Trigger applied", pause=0.15, after=0.1)

    def sds_trigger_apply(self, ty, src):
        if ty != "Edge":
            raise ValueError("Only edge triggers are in the GUI for this scope. Use the Console tab for others.")
        sr = {"CH1": "C1", "CH2": "C2", "CH3": "C3", "CH4": "C4", "EXT": "EX", "EXT5": "EX5", "LINE": "LINE"}[src]
        hold = f"HT,TI,HV,{ma.sds_si(parse_si(self.tr_hold.get()), 'S')}" if self.tr_hold.get().strip() \
            else "HT,OFF"
        cmds = [f"TRSE EDGE,SR,{sr},{hold}"]
        if sr != "LINE":
            cmds.append(f"{sr}:TRSL {'POS' if self.tr_slope.get().upper().startswith('RIS') else 'NEG'}")
        cmds.append(f"{sr}:TRCP {self.tr_coup.get().upper()}")
        cmds.append(f"TRMD {'AUTO' if self.tr_mode.get().upper().startswith('AUTO') else 'NORM'}")
        if self.tr_level.get().strip() and sr.startswith("C"):
            cmds.append(f"{sr}:TRLV {ma.sds_si(parse_si(self.tr_level.get()), 'V')}")
        self.save_config()
        self.send_cmds("scope", cmds, "Trigger applied (an empty hold-off box switches hold-off off)",
                       pause=0.15, after=0.1)

    @ui_guard
    def scope_trigger_read(self):
        self.need("scope")

        def work():
            res = {}
            with self.locks["scope"]:
                sc = self.dev["scope"]
                old = sc.inst.timeout
                sc.inst.timeout = 1500
                try:
                    if isinstance(sc, ma.SDS1000XE):
                        return sc.read_trigger()
                    qs = [("type", "TRIGger:MAIn:TYPe?"), ("mode", "TRIGger:MAIn:MODe?"),
                          ("level", "TRIGger:MAIn:LEVel?"), ("hold", "TRIGger:MAIn:HOLDOff:VALue?"),
                          ("state", "TRIGger:STATE?")]
                    ty = None
                    for key, cmd in qs:
                        try:
                            res[key] = sc.query(cmd).strip()
                            if key == "type":
                                ty = res[key].upper()
                        except Exception:
                            pass
                        time.sleep(0.05)
                    pre = "TRIGger:MAIn:PULse" if ty and ty.startswith("PUL") else "TRIGger:MAIn:EDGE"
                    more = [("src", f"{pre}:SOUrce?")]
                    if pre.endswith("EDGE"):
                        more += [("slope", f"{pre}:SLOpe?"), ("coup", f"{pre}:COUPling?")]
                    else:
                        more += [("pw", f"{pre}:WIDth:WIDth?"), ("pol", f"{pre}:WIDth:POLarity?"),
                                 ("when", f"{pre}:WIDth:WHEN?")]
                    for key, cmd in more:
                        try:
                            res[key] = sc.query(cmd).strip()
                        except Exception:
                            pass
                        time.sleep(0.05)
                finally:
                    sc.inst.timeout = old
            return res

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
                return
            if not res:
                self.set_status("The scope did not answer. Try again.")
                return
            up = lambda k: res.get(k, "").upper()   # noqa: E731
            if up("type").startswith("EDGE"):
                self.tr_type.set("Edge")
            elif up("type").startswith("PUL"):
                self.tr_type.set("Pulse width")
            if up("mode").startswith("AUTO"):
                self.tr_mode.set("AUTO")
            elif up("mode").startswith("NORM"):
                self.tr_mode.set("NORMal")
            for key, var, choices in (("src", self.tr_src, ["CH1", "CH2", "EXT5", "EXT", "LINE"]),
                                      ("slope", self.tr_slope, ["RISE", "FALL"]),
                                      ("coup", self.tr_coup, ["DC", "AC", "HFREJ", "LFREJ", "NOISEREJ"]),
                                      ("pol", self.tr_pol, ["POSITIVE", "NEGATIVE"]),
                                      ("when", self.tr_when, ["NOTEQUAL", "EQUAL", "LESSTHAN", "MORETHAN"])):
                for c in choices:
                    if up(key) == c:
                        cur = [v for v in var_values(var, self) if v.upper() == c]
                        if cur:
                            var.set(cur[0])
                        break
            for key, var in (("level", self.tr_level), ("hold", self.tr_hold)):
                try:
                    var.set(f"{float(res[key]):g}")
                except (KeyError, ValueError):
                    pass
            try:
                self.tr_pw.set(eng(float(res["pw"]), "s"))
            except (KeyError, ValueError):
                pass
            self.tr_state.set(f"Trigger state: {res['state']}" if "state" in res else "")
            self.save_config()
            self.set_status("Trigger read from the scope.")
        self.run_bg(work, done)

    @ui_guard
    def scope_trigger_50(self):
        self.need("scope")
        self.send_cmds("scope", ["SET50" if self.scope_is_sds() else "TRIGger:MAIn SETLevel"],
                       "Trigger level set to 50 %", after=0.2)

    @ui_guard
    def scope_trigger_force(self):
        self.need("scope")
        self.send_cmds("scope", ["FRTR" if self.scope_is_sds() else "TRIGger FORCe"], "Trigger forced", after=0.1)

    @ui_guard
    def scope_run(self):
        self.need("scope")
        self.send_cmds("scope", ["TRMD AUTO"] if self.scope_is_sds() else
                       ["ACQuire:STOPAfter RUNSTop", "ACQuire:STATE RUN"], "Scope running", after=0.1)

    @ui_guard
    def scope_stop(self):
        self.need("scope")
        self.send_cmds("scope", ["STOP" if self.scope_is_sds() else "ACQuire:STATE STOP"], "Scope stopped",
                       after=0.1)

    @ui_guard
    def scope_single(self):
        self.need("scope")
        self.send_cmds("scope", ["TRMD SINGLE"] if self.scope_is_sds() else
                       ["ACQuire:STOPAfter SEQuence", "ACQuire:STATE RUN"],
                       "Single acquisition armed (Stop or Run returns to normal)", after=0.1)

    @ui_guard
    def scope_autoset(self):
        if not messagebox.askyesno("Autoset", "Autoset changes the scope's vertical, horizontal and trigger settings. "
                                      "Continue?"):
            return
        self.need("scope")
        self.send_cmds("scope", ["ASET" if self.scope_is_sds() else "AUTOSet EXECute"], "Autoset done (press 'Read from scope' on the Setup page)",
                       after=2.0)

    @ui_guard
    def scope_acq_apply(self):
        self.need("scope")
        mode = self.ACQ_MODES.get(self.aq_mode.get())
        if not mode:
            raise ValueError("Acquire mode: pick a value from the list")
        if self.scope_is_sds():
            name = {scpi: n for scpi, _, n in P.SDS_ACQ_MODES}[mode]
            if mode == "AVErage":
                name += f",{int(num(self.aq_avg, 'Average count', 4, 256))}"
            self.save_config()
            self.send_cmds("scope", [f"ACQW {name}"], "Acquire mode applied (persistence / display options: use the "
                                                       "Console for this scope)", pause=0.15, after=0.1)
            return
        cmds = [f"ACQuire:MODe {mode}"]
        if mode == "AVErage":
            cmds.append(f"ACQuire:NUMAVg {int(num(self.aq_avg, 'Average count', 4, 128))}")
        for var, cmd in ((self.aq_persist, "DISplay:PERSistence"), (self.aq_style, "DISplay:STYle"),
                         (self.aq_format, "DISplay:FORMat")):
            if var.get() != "(keep)":
                cmds.append(f"{cmd} {var.get()}")
        self.save_config()
        self.send_cmds("scope", cmds, "Acquire settings applied", pause=0.15, after=0.1)

    # ---------------- saved pictures with all the info ----------------
    def bench_lines(self):
        def val(var):
            try:
                return f"{float(str(var.get()).replace(',', '.')):g}"
            except ValueError:
                return str(var.get())
        L, star = [], False
        for c in ((1, 2) if self.cap_on("psu") else ()):
            a = self.applied.get(("psu", c), {})
            if "v" in a:
                v, i, tag = f"{a['v']:g}", f"{a['i']:g}", ""
            else:
                v, i, tag, star = val(self.psu_vars[c]["v"]), val(self.psu_vars[c]["i"]), " *", True
            out = ""
            if a.get("out") is not None:
                out = "  output " + ("ON" if a["out"] else "OFF")
            L.append(f"PSU CH{c}: {v} V, limit {i} A{out}{tag}")
            rv, ri = self.psu_rb[c][0].get(), self.psu_rb[c][1].get()
            if rv != "—":
                L.append(f"   last read: {rv}, {ri}")
        for c in ((1, 2)if self.cap_on("gen") else ()):
            a = self.applied.get(("gen", c), {})
            g = self.gen_vars[c]
            if "wt" in a:
                wt, fr, am, of, hiz, tag = a["wt"], f"{a['f']:g}", f"{a['a']:g}", f"{a['o']:g}", a["hiz"], ""
            else:
                wt, fr, am, of = g["wave"].get(), val(g["freq"]), val(g["amp"]), val(g["off"])
                hiz, tag, star = g["load"].get() == "Hi-Z", " *", True
                try:
                    fr = f"{float(g['freq'].get().replace(',', '.')) * GEN_FUNITS.get(g['funit'].get(), 1.0):g}"
                except ValueError:
                    pass
            out = ""
            if a.get("out") is not None:
                out = "  output " + ("ON" if a["out"] else "OFF")
            L.append(f"GEN C{c}: {wt} {fr} Hz, {am} Vpp")
            L.append(f"   offset {of} V, {'Hi-Z' if hiz else '50 ohm'}{out}{tag}")
        if self.cap_on("dmm") and self.dmm_val.get() != "—":
            L.append(f"DMM {self.dmm_fn.get()}: {self.dmm_val.get()} (last read)")
        if star:
            L.append("* as entered in the GUI, not applied this session")
        return L

    def cap_on(self, k):
        return bool(self.cap_vars[k].get())

    def scope_info_lines(self):
        i = self.last_info or {}
        on = self.cap_on
        L = []
        if on("idn") and i.get("idn"):
            L.append(i["idn"])
        if on("time") and "time" in i:
            L.append(f"Captured {i['time']:%Y-%m-%d %H:%M:%S}")
        if on("timebase") and "tdiv" in i:
            s = f"Time/div: {eng(i['tdiv'], 's')}"
            if "hpos" in i:
                s += f"   H pos: {eng(i['hpos'], 's')}"
            L.append(s)
        if on("channels"):
            for c in (1, 2):
                vd = i.get(f"vdiv{c}")
                if vd is None:
                    continue
                s = f"CH{c}: {eng(vd, 'V')}/div"
                if f"coup{c}" in i:
                    s += f"  {i[f'coup{c}']}"
                if f"probe{c}" in i:
                    s += f"  probe {i[f'probe{c}']:g}x"
                if i.get(f"on{c}") in ("0", "OFF"):
                    s += "  (display off)"
                L.append(s)
        if on("trigger"):
            trig = [str(i[k]) for k in ("trig_src", "trig_slope") if k in i]
            if "trig_level" in i:
                trig.append(f"level {eng(i['trig_level'], 'V')}")
            if trig:
                L.append("Trigger: " + " ".join(trig))
        if on("acquire") and "acq" in i:
            L.append(f"Acquire: {i['acq']}")
        if on("math"):
            if i.get("math"):
                L.append(f"Math: {i['math']}")
            if i.get("fft_zoom"):
                hz, hp, vz, vp = i["fft_zoom"]
                L.append(f"FFT zoom: H {hz} @{hp}%   V {vz} @{vp} div")
        if on("points") and self.last_wave:
            L.append(f"Points: {len(next(iter(self.last_wave.values()))[0])}")
        return L

    @ui_guard
    def scope_save_picture(self):
        if not self.last_wave:
            raise RuntimeError("Capture a waveform first.")
        fn = filedialog.asksaveasfilename(
            defaultextension=".png", filetypes=[("PNG image", "*.png"), ("PDF", "*.pdf"), ("SVG", "*.svg")],
            initialfile=f"scope_{datetime.now():%Y%m%d_%H%M%S}.png")
        if not fn:
            return
        fm = CAP_FORMATS[self.cap_format.get()]
        w, plot_h, fs, ncol = fm["w"], fm["plot_h"], fm["fs"], fm["ncol"]
        fig = Figure(figsize=(w, plot_h + 1.0), dpi=fm["dpi"])
        ctx = render_wave(fig, self.last_wave, self.last_math_kind)   # eerst om de cursorinfo te kunnen maken

        blocks = []
        def add(head, lines):
            if lines:
                blocks.append((head, lines))
        note = self.cap_note.get().strip()
        if note:
            add("Opmerking", [note])
        add("Scope", self.scope_info_lines())
        if self.cap_on("cursors") and self.cur_mode.get() != "Off":
            add("Cursors", self.scope_cursor_info(ctx)[1:])
        if self.cap_on("meas"):
            add("Metingen", self.scope_measure_info())
        add("Bench", self.bench_lines())

        cols = info_columns(blocks, ncol, max(20, int(w * 72 * 0.96 / ncol / (fs * 0.6)) - 1))
        n = max((len(c) for c in cols), default=0)
        info_in = n * fs * 1.35 / 72 + 0.35 if n else 0.0
        total = plot_h + 0.45 + info_in
        fig.set_size_inches(w, total)
        bottom = info_in / total
        ctx = render_wave(fig, self.last_wave, self.last_math_kind, rect=(0, bottom, 1, 1 - 0.45 / total))
        mode = self.cur_mode.get()
        if self.cap_on("cursors") and mode != "Off" and self.cur:
            pn, name = pick_panel(ctx, self.cur_src.get())
            if self.cur_panel_name == name:
                draw_cursors(pn, self.cur, mode)
        when = self.last_info.get("time", datetime.now())
        title = self.cap_title.get().strip() or \
            "Oscilloscope capture" + (f" - {when:%Y-%m-%d %H:%M:%S}" if self.cap_on("time") else "")
        draw_caption(fig, title, cols, fs, bottom)
        fig.savefig(fn, dpi=fm["dpi"])
        self.set_status(f"Saved picture {fn}")

    def scope_cursor_info(self, ctx):
        mode = self.cur_mode.get()
        if mode == "Off" or not self.cur:
            return ["Cursors: off"]
        pn, name = pick_panel(ctx, self.cur_src.get())
        if self.cur_panel_name != name:
            return ["Cursors: off"]
        return [f"Cursors: {mode}, source {self.cur_src.get()}"] + cursor_readout(pn, self.cur, mode,
                                                                                 self.cur_src.get())

    def scope_measure_info(self):
        names = {t: label for t, label, _ in SCOPE_MEAS}
        L = []
        for idx, (n, ch, t, unit) in enumerate(self.scope_slots()):
            val = self.sc_slot_val[idx].get()
            if val != "—":
                chn = ch if isinstance(ch, str) else "CH%d" % ch
                L.append(f"{chn} {names[t]}: {val}")
        return L


    @ui_guard
    def scope_save(self):
        if not self.last_wave:
            raise RuntimeError("Capture a waveform first.")
        fn = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                          initialfile="waveform.csv")
        if not fn:
            return
        chs = sorted(k for k in self.last_wave if k != "MATH")
        math = self.last_wave.get("MATH")
        fft = math is not None and self.last_math_kind == "FFT"
        cols, header = [], []
        if chs:
            cols.append(self.last_wave[chs[0]][0])
            header.append("time_s")
            for c in chs:
                cols.append(self.last_wave[c][1])
                header.append(f"ch{c}_V")
        if math is not None:
            if fft or not chs:
                cols += [math[0], math[1]]
                header += ["fft_freq_Hz", "fft_dB"] if fft else ["math_time_s", "math_V"]
            else:
                cols.append(math[1])
                header.append("math_V")
        n = max(len(c) for c in cols)
        with open(fn, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            for i in range(n):
                w.writerow([c[i] if i < len(c) else "" for c in cols])
        self.set_status(f"Saved {fn}")

    # ---------------- sweeps tab ----------------
    def build_sweeps(self, tab):
        pv = self.pvar
        self.ps_ch, self.ps_start, self.ps_stop = pv("ps_ch", "1"), pv("ps_start", "0"), pv("ps_stop", "5")
        self.ps_step, self.ps_ilim, self.ps_settle = pv("ps_step", "0.5"), pv("ps_ilim", "0.1"), pv("ps_settle", "0.5")
        self.fs_ch, self.fs_start, self.fs_stop = pv("fs_ch", "1"), pv("fs_start", "100"), pv("fs_stop", "100000")
        self.fs_pts, self.fs_amp, self.fs_settle = pv("fs_pts", "20"), pv("fs_amp", "1.0"), pv("fs_settle", "0.8")
        self.fs_auto = pv("fs_auto", True)

        a = ttk.LabelFrame(tab, text="PSU voltage sweep (DMM or PSU readback)", padding=8)
        a.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        for r, (label, var) in enumerate([("PSU channel (1/2)", self.ps_ch), ("Start (V)", self.ps_start),
                                          ("Stop (V)", self.ps_stop), ("Step (V)", self.ps_step),
                                          ("Current limit (A)", self.ps_ilim), ("Settle (s)", self.ps_settle)]):
            ttk.Label(a, text=label).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(a, textvariable=var, width=10).grid(row=r, column=1, padx=6)
        ttk.Button(a, text="Start PSU sweep", command=self.start_psu_sweep).grid(row=6, column=0, columnspan=2, pady=6)

        b = ttk.LabelFrame(tab, text="Frequency sweep (gen → DUT → scope CH2, CH1 = reference)", padding=8)
        b.grid(row=0, column=1, sticky="nsew")
        for r, (label, var) in enumerate([("Generator channel (1/2)", self.fs_ch), ("Start (Hz)", self.fs_start),
                                          ("Stop (Hz)", self.fs_stop), ("Points (log)", self.fs_pts),
                                          ("Amplitude (Vpp)", self.fs_amp), ("Settle (s)", self.fs_settle)]):
            ttk.Label(b, text=label).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(b, textvariable=var, width=10).grid(row=r, column=1, padx=6)
        ttk.Checkbutton(b, text="Autorange scope each point (slow)", variable=self.fs_auto).grid(
            row=6, column=0, columnspan=2, sticky="w")
        ttk.Button(b, text="Start frequency sweep", command=self.start_freq_sweep).grid(
            row=7, column=0, columnspan=2, pady=6)

        ctl = ttk.Frame(tab)
        ctl.grid(row=1, column=0, columnspan=2, sticky="ew", pady=6)
        ttk.Button(ctl, text="Stop", command=self.stop_evt.set).pack(side="left")
        ttk.Button(ctl, text="Save picture…", command=self.sweep_save_picture).pack(side="left", padx=(10, 0))
        self.prog = ttk.Progressbar(ctl, length=260)
        self.prog.pack(side="left", padx=10)
        self.prog_txt = tk.StringVar(value="Idle")
        ttk.Label(ctl, textvariable=self.prog_txt).pack(side="left")

        plot = ttk.Frame(tab)
        plot.grid(row=2, column=0, columnspan=2, sticky="nsew")
        tab.rowconfigure(2, weight=1)
        tab.columnconfigure(0, weight=1)
        tab.columnconfigure(1, weight=1)
        self.fig_sweep, self.canvas_sweep = self.make_plot(plot, self.sweep_save_picture)

    def begin_sweep(self, work, label, meta=None):
        if self.sweep_running:
            raise RuntimeError("A sweep is already running.")
        self.sweep_meta = dict(meta or {}, started=datetime.now())
        self.last_sweep_rows, self.sweep_total = [], 0
        self.sweep_running = True
        self.stop_evt.clear()
        self.prog["value"] = 0
        self.prog_txt.set(f"{label} sweep running…")

        def done(fn, err):
            self.sweep_running = False
            if err:
                self.prog_txt.set(f"Failed: {err}")
                self.set_status(f"Sweep error: {err}")
            elif self.stop_evt.is_set():
                self.prog_txt.set(f"Stopped - partial data in {fn}")
            else:
                self.prog_txt.set(f"Done - saved {fn}")
                self.set_status(f"Saved {fn}")
        self.run_bg(work, done)

    def sweep_progress(self, kind, rows, n_done, total):
        self.prog["maximum"] = total
        self.prog["value"] = n_done
        self.prog_txt.set(f"{n_done}/{total}")
        self.last_sweep_rows, self.sweep_total = rows, total
        render_sweep(self.fig_sweep, kind, rows)
        self.canvas_sweep.draw_idle()

    def sweep_info_lines(self):
        m = self.sweep_meta or {}
        p = m.get("params", {})
        rows = self.last_sweep_rows
        L = []
        if "started" in m:
            L.append(f"Started {m['started']:%Y-%m-%d %H:%M:%S}")
        if m.get("kind") == "psu":
            src = "DMM (DC V)" if any(not math.isnan(r[2]) for r in rows) else "PSU readback"
            L += ["PSU voltage sweep",
                  f"CH{p['ch']}: {p['start']:g} V to {p['stop']:g} V, step {p['step']:g} V",
                  f"Current limit {p['ilim']:g} A, settle {p['settle']:g} s",
                  f"Voltage measured with: {src}"]
        else:
            load = "Hi-Z" if p.get("hiz") else "50 ohm"
            L += ["Frequency sweep (gen -> DUT -> scope)",
                  f"Generator C{p['ch']}: {p['amp']:g} Vpp, {load} load",
                  f"{p['start']:g} Hz to {p['stop']:g} Hz, {p['pts']} log points, settle {p['settle']:g} s",
                  "Scope autorange: " + ("on" if p.get("auto") else "off"),
                  "Gain = CH2/CH1 Vpp; phase from the scope"]
        n_done = len(rows)
        L.append(f"Points: {n_done} of {self.sweep_total}" + ("  (stopped early)" if n_done < self.sweep_total else ""))
        return L

    @ui_guard
    def sweep_save_picture(self):
        if not self.sweep_meta or not self.last_sweep_rows:
            raise RuntimeError("Run a sweep first.")
        fn = filedialog.asksaveasfilename(
            defaultextension=".png", filetypes=[("PNG image", "*.png"), ("PDF", "*.pdf"), ("SVG", "*.svg")],
            initialfile=f"sweep_{datetime.now():%Y%m%d_%H%M%S}.png")
        if not fn:
            return
        kind = self.sweep_meta.get("kind", "psu")
        fig = Figure(figsize=(12, 8.2), dpi=150)
        render_sweep(fig, kind, self.last_sweep_rows, rect=(0, 0.30, 1, 0.95))
        title = "PSU voltage sweep" if kind == "psu" else "Frequency sweep"
        draw_info(fig, f"{title} - {self.sweep_meta['started']:%Y-%m-%d %H:%M:%S}",
                  [("Sweep", self.sweep_info_lines()), ("Bench settings", self.bench_lines())])
        fig.savefig(fn, dpi=150)
        self.set_status(f"Saved picture {fn}")

    @ui_guard
    def start_psu_sweep(self):
        self.need("psu")
        p = dict(ch=int(num(self.ps_ch, "PSU channel", 1, 2)),
                 start=num(self.ps_start, "Start", 0, 32), stop=num(self.ps_stop, "Stop", 0, 32),
                 step=num(self.ps_step, "Step", 1e-3, 32), ilim=num(self.ps_ilim, "Current limit", 0, 3.2),
                 settle=num(self.ps_settle, "Settle", 0, 60))
        if p["stop"] < p["start"]:
            raise ValueError("Stop must be at least Start.")
        n = int(round((p["stop"] - p["start"]) / p["step"])) + 1
        if n > 5000:
            raise ValueError("Too many points (max 5000).")
        self.begin_sweep(lambda: self.psu_sweep_work(p, n), "PSU", {"kind": "psu", "params": p})

    def psu_sweep_work(self, p, n):
        psu, dmm = self.dev["psu"], self.dev.get("dmm")
        fn, f, w = ma.csv_writer("psu_sweep", ["set_V", "psu_V", "dmm_V", "psu_I_A"])
        rows = []
        try:
            with self.locks["psu"]:
                psu.set_output(p["ch"], p["start"], p["ilim"])
                psu.output(p["ch"], True)
            for i in range(n):
                if self.stop_evt.is_set():
                    break
                v = p["start"] + i * p["step"]
                with self.locks["psu"]:
                    psu.set_output(p["ch"], v, p["ilim"])
                time.sleep(p["settle"])
                with self.locks["psu"]:
                    pv, pi = psu.meas_v(p["ch"]), psu.meas_i(p["ch"])
                dv = float("nan")
                if dmm:
                    with self.locks["dmm"]:
                        dv = dmm.vdc()
                rows.append([v, pv, dv, pi])
                w.writerow(rows[-1])
                f.flush()
                self.q.put(lambda r=list(rows), k=i + 1: self.sweep_progress("psu", r, k, n))
        finally:
            try:
                with self.locks["psu"]:
                    psu.output(p["ch"], False)
                self.q.put(lambda c=p["ch"]: self.note_applied(("psu", c), out=False))
            finally:
                f.close()
        return os.path.abspath(fn)

    @ui_guard
    def start_freq_sweep(self):
        self.need("gen", "scope")
        gch = int(num(self.fs_ch, "Generator channel", 1, 2))
        p = dict(ch=gch,
                 start=num(self.fs_start, "Start", 1e-3, 30e6), stop=num(self.fs_stop, "Stop", 1e-3, 30e6),
                 pts=int(num(self.fs_pts, "Points", 2, 500)), amp=num(self.fs_amp, "Amplitude", 0.002, 20),
                 settle=num(self.fs_settle, "Settle", 0, 60), auto=self.fs_auto.get(),
                 hiz=self.gen_vars[gch]["load"].get() == "Hi-Z")
        if p["stop"] <= p["start"]:
            raise ValueError("Stop must be greater than Start.")
        self.begin_sweep(lambda: self.freq_sweep_work(p), "Frequency", {"kind": "freq", "params": p})

    def freq_sweep_work(self, p):
        gen, sc = self.dev["gen"], self.dev["scope"]
        ratio = (p["stop"] / p["start"]) ** (1.0 / (p["pts"] - 1))
        freqs = [p["start"] * ratio ** i for i in range(p["pts"])]
        fn, f, w = ma.csv_writer("freq_sweep", ["freq_Hz", "ch1_Vpp", "ch2_Vpp", "gain_dB", "phase_deg"])
        rows = []
        try:
            with self.locks["gen"]:
                gen.sine(p["ch"], freqs[0], p["amp"])
                gen.output(p["ch"], True, hiz=p["hiz"])
            with self.locks["scope"]:
                sc.setup_channel(1, p["amp"] / 4)
                sc.setup_channel(2, p["amp"] / 4)
                sc.set_averaging(16)
            for i, fr in enumerate(freqs):
                if self.stop_evt.is_set():
                    break
                with self.locks["gen"]:
                    gen.sine(p["ch"], fr, p["amp"])
                with self.locks["scope"]:
                    sc.set_timebase(ma._nice_timebase(fr, mults=sc.TB_MULTS))
                    time.sleep(p["settle"])
                    if p["auto"]:
                        sc.autorange(1)
                        sc.autorange(2)
                        time.sleep(p["settle"])
                    v1, v2 = sc.measure(1, "PK2pk"), sc.measure(2, "PK2pk")
                    ph = sc.phase(1,2)
                gain = 20 * math.log10(v2 / v1) if v1 > 0 and v2 > 0 else float("nan")
                rows.append([fr, v1, v2, gain, ph])
                w.writerow(rows[-1])
                f.flush()
                self.q.put(lambda r=list(rows), k=i + 1: self.sweep_progress("freq", r, k, p["pts"]))
        finally:
            try:
                with self.locks["gen"]:
                    gen.output(p["ch"], False)
                self.q.put(lambda c=p["ch"]: self.note_applied(("gen", c), out=False))
            finally:
                f.close()
        return os.path.abspath(fn)

    # ---------------- shutdown ----------------
    def on_close(self):
        self.stop_evt.set()
        self.save_config()
        for k in ("psu", "gen"):
            inst = self.dev.get(k)
            if inst and self.locks[k].acquire(timeout=2):
                try:
                    for ch in (1, 2):
                        inst.output(ch, False)
                except Exception:
                    pass
                finally:
                    self.locks[k].release()
        for inst in list(self.dev.values()):
            try:
                inst.close()
            except Exception:
                pass
        self.destroy()


if __name__ == "__main__":
    App().mainloop()