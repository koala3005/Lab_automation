#!/usr/bin/env python3
"""
Bench instrument GUI for:
  Siglent SPD3303X-E (PSU), Siglent SDM3045X (DMM),
  Siglent SDG1032X (generator), and a scope: Tektronix TDS202B or Siglent SDS1202X-E
  (the scope type is detected from *IDN? when you connect)

Needs measure_automation.py in the same folder (it provides the instrument classes).

Install:  pip install pyvisa numpy matplotlib
          plus a VISA backend: NI-VISA (recommended) or  pip install pyvisa-py pyusb
Run:      python measure_gui.py

Start on the "Connection" tab: press "Scan & auto-detect", then "Connect all".
Addresses are remembered in gui_config.json next to this file.
"""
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
    ("scope", "Oscilloscope (TDS202B / SDS1202X-E)", ma.open_scope),
]
NAMES = {k: label for k, label, _ in INSTRUMENTS}
FS_METHODS = ["Scope measurements (fast)", "Waveform capture + sine fit (accurate)"]
IDN_MATCH = {"psu": "SPD3303", "dmm": "SDM3045", "gen": "SDG1032", "scope": ("TDS", "SDS")}

SCOPE_MEAS = [("PK2pk", "Vpp", "V"), ("CRMs", "RMS", "V"), ("MEAN", "Mean", "V"),
              ("FREQuency", "Frequency", "Hz"), ("PERIod", "Period", "s"),
              ("MAXImum", "Max", "V"), ("MINImum", "Min", "V")]
SCOPE_DEFAULT_SLOTS = [(1, "PK2pk"), (1, "FREQuency"), (1, "CRMs"), (2, "PK2pk"), (2, "CRMs")]

DMM_FUNCS = {
    "DC voltage": ("vdc", "V"), "AC voltage": ("vac", "V"), "DC current": ("idc", "A"),
    "Resistance": ("res", "Ω"), "Frequency": ("freq", "Hz"),
}


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def eng(x, unit):
    """Format a number with an SI prefix."""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    if abs(x) >= 9e37:
        return "overload"
    if x == 0:
        return f"0 {unit}"
    for scale, p in [(1e9, "G"), (1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n")]:
        if abs(x) >= scale:
            return f"{x / scale:.5g} {p}{unit}"
    return f"{x:.3g} {unit}"


def num(var, name, lo=None, hi=None):
    """Read a float from a Tk variable (accepts a decimal comma)."""
    raw = str(var.get()).strip().replace(",", ".")
    try:
        x = float(raw)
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
VDIV_STEPS = [0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50]
VDIV_LABELS = [eng(v, "V") for v in VDIV_STEPS]
VDIV_BY_LABEL = dict(zip(VDIV_LABELS, VDIV_STEPS))
TDIV_STEPS = sorted(set(ma.TDS202B.TDIV_STEPS) | set(ma.SDS1202XE.TDIV_STEPS))
TDIV_LABELS = [eng(v, "s") for v in TDIV_STEPS]
TDIV_BY_LABEL = dict(zip(TDIV_LABELS, TDIV_STEPS))


def nearest_label(steps, labels, x):
    if not x or x <= 0:
        return labels[0]
    i = min(range(len(steps)), key=lambda k: abs(math.log(steps[k] / x)))
    return labels[i]


def lookup(mapping, var, name):
    try:
        return mapping[var.get()]
    except KeyError:
        raise ValueError(f"{name}: pick a value from the list")


_SI = {"": 1.0, "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9}
_SI_RE = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([pnuµmkMG]?)\s*(?:s|Hz|V|dB)?\s*$")


def parse_si(text):
    """'1.5 ms', '2k', '300 mV', '12,5' -> float in base units."""
    m = _SI_RE.match(str(text).replace(",", "."))
    if not m:
        raise ValueError(f"'{text}' is not a number")
    return float(m.group(1)) * _SI[m.group(2)]


def fmt(x, unit):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    if unit == "dB":
        return f"{x:.2f} dB"
    return eng(x, unit)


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
            ax.plot(t * scale, v, label=f"CH{ch}", color="tab:orange" if ch == 1 else "tab:blue", lw=1.2)
        if math_ is not None and not fft:
            ax.plot(math_[0] * scale, math_[1], label="Math", color="tab:green", lw=1.2)
        ax.set_xlabel(f"Time ({unit})")
        ax.set_ylabel("Voltage (V)")
        ax.grid(True, alpha=0.3)
        ax.legend(loc="upper right")
        panels["time"] = {"ax": ax, "xscale": scale, "xunit": "s", "yunit": "V", "series": series}
    if axf is not None:
        f, db = math_
        fmax = f[-1] if len(f) else 0
        fscale, funit = (1, "Hz") if fmax < 1e3 else (1e-3, "kHz") if fmax < 1e6 else (1e-6, "MHz")
        axf.plot(f * fscale, db, color="tab:green", lw=1.2)
        axf.set_xlabel(f"Frequency ({funit})")
        axf.set_ylabel("FFT level (dB)")
        axf.grid(True, alpha=0.3)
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


def sine_fit(t, y, f):
    """Least-squares fit of y = a*cos(wt) + b*sin(wt) + c at the known frequency f.

    Returns (amplitude [peak], phase [rad, y ~ A*cos(wt + phase)], offset, rms residual)."""
    t = np.asarray(t, float)
    y = np.asarray(y, float)
    w = 2 * np.pi * f * t
    A = np.column_stack((np.cos(w), np.sin(w), np.ones_like(w)))
    coef = np.linalg.lstsq(A, y, rcond=None)[0]
    resid = y - A @ coef
    a, b, c = coef
    return float(np.hypot(a, b)), float(np.arctan2(-b, a)), float(c), float(np.sqrt(np.mean(resid ** 2)))


def fft_db(t, v, window="HANNING"):
    """One-sided spectrum in dBV rms (what the scope's FFT shows). -> (freq_Hz, dB)."""
    n = len(v)
    if n < 8:
        raise ValueError("too few points for an FFT")
    dt = float(t[1] - t[0])
    name = window.upper()
    k = np.arange(n)
    if name.startswith("FLAT"):
        a = (0.21557895, 0.41663158, 0.277263158, 0.083578947, 0.006947368)
        x = 2 * np.pi * k / (n - 1)
        w = a[0] - a[1] * np.cos(x) + a[2] * np.cos(2 * x) - a[3] * np.cos(3 * x) + a[4] * np.cos(4 * x)
    elif name.startswith("RECT"):
        w = np.ones(n)
    else:
        w = np.hanning(n)
    amp = np.abs(np.fft.rfft(np.asarray(v, float) * w)) * 2.0 / np.sum(w)   # peak amplitude per bin
    amp[0] /= 2.0                                                           # DC bin is not doubled
    rms = amp / np.sqrt(2.0)
    return np.fft.rfftfreq(n, dt), 20 * np.log10(np.maximum(rms, 1e-12))


def soft_math(expr, chans):
    """Evaluate the GUI's math expression ('CH1-CH2', 'FFT (CH1, HANNING)', ...) on captured data.

    chans = {1: (t, v), 2: (t, v)}. Returns (t, v) or, for an FFT, (freq, dB)."""
    e = expr.upper().replace(" ", "")
    m = re.fullmatch(r"FFT\(CH([12]),?(\w*)\)", e)
    if m:
        t, v = chans[int(m.group(1))]
        return fft_db(t, v, m.group(2) or "HANNING")
    m = re.fullmatch(r"CH([12])([+-])CH([12])", e)
    if m:
        (ta, va), (_, vb) = chans[int(m.group(1))], chans[int(m.group(3))]
        n = min(len(va), len(vb))
        return ta[:n], (va[:n] + vb[:n] if m.group(2) == "+" else va[:n] - vb[:n])
    raise ValueError(f"unsupported math expression '{expr}'")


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

        self.addr = dict(ma.RESOURCES)
        self.saved = {}
        self.persist = {}
        try:
            with open(CONFIG) as f:
                raw = json.load(f)
            self.addr.update({k: raw[k] for k in self.addr if isinstance(raw.get(k), str)})
            if isinstance(raw.get("settings"), dict):
                self.saved = raw["settings"]
        except Exception:
            pass

        self.status = tk.StringVar(value="Ready")
        ttk.Label(self, textvariable=self.status, relief="sunken", anchor="w").pack(side="bottom", fill="x")

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        tabs = {}
        for name in ("Connection", "Power supply", "Multimeter", "Generator", "Scope", "Sweeps"):
            f = ttk.Frame(nb, padding=10)
            nb.add(f, text=name)
            tabs[name] = f

        self.build_conn(tabs["Connection"])
        self.build_psu(tabs["Power supply"])
        self.build_dmm(tabs["Multimeter"])
        self.build_gen(tabs["Generator"])
        self.build_scope(tabs["Scope"])
        self.build_sweeps(tabs["Sweeps"])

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
                for k, pat in IDN_MATCH.items():
                    pats = (pat,) if isinstance(pat, str) else pat
                    if any(p in idn.upper() for p in pats) and k not in self.dev:
                        self.addr_vars[k].set(res)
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
                self.dev[k] = inst
            return idn

        def done(idn, err):
            if err:
                self.conn_lbl[k].config(text=f"failed: {str(err)[:90]}", foreground="red")
                self.conn_btn[k].config(text="Connect")
            else:
                self.conn_lbl[k].config(text=idn[:90], foreground="green")
                self.idns[k] = idn
                self.conn_btn[k].config(text="Disconnect")
                if k == "scope":
                    self.update_scope_lists()
                self.save_config()
        self.run_bg(work, done)

    def update_scope_lists(self):
        """Offer only the time/div steps the connected scope has (1-2.5-5 on the TDS, 1-2-5 on the SDS)."""
        sc = self.dev.get("scope")
        if sc is None:
            return
        steps = sc.TDIV_STEPS
        labels = [eng(v, "s") for v in steps]
        self.sc_tdiv_cb["values"] = labels
        cur = TDIV_BY_LABEL.get(self.sc_tdiv.get())
        if cur is not None and self.sc_tdiv.get() not in labels:
            self.sc_tdiv.set(nearest_label(steps, labels, cur))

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

    # ---------------- power supply tab ----------------
    def build_psu(self, tab):
        self.psu_vars = {c: {"v": self.pvar(f"psu{c}_v", "5.000"), "i": self.pvar(f"psu{c}_i", "0.100")}
                         for c in (1, 2)}
        self.psu_rb = {c: (tk.StringVar(value="—"), tk.StringVar(value="—")) for c in (1, 2)}
        self.psu_live = tk.BooleanVar(value=False)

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

    # ---------------- multimeter tab ----------------
    def build_dmm(self, tab):
        self.dmm_fn = self.pvar("dmm_fn", "DC voltage")
        self.dmm_val = tk.StringVar(value="—")
        self.dmm_live = tk.BooleanVar(value=False)
        ttk.Label(tab, text="Function").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Combobox(tab, textvariable=self.dmm_fn, values=list(DMM_FUNCS), state="readonly",
                     width=16).grid(row=0, column=1, sticky="w")
        ttk.Label(tab, textvariable=self.dmm_val, font=("TkDefaultFont", 40)).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=20)
        ttk.Button(tab, text="Read now", command=self.dmm_read_clicked).grid(row=2, column=0, sticky="w")
        ttk.Checkbutton(tab, text="Live", variable=self.dmm_live).grid(row=2, column=1, sticky="w")
        ttk.Label(tab, text="Auto-range readings can take a second or two.", foreground="gray").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=8)
        self.start_live(self.dmm_live, "dmm",
                        lambda: functools.partial(self.dmm_read, self.dmm_fn.get()), self.dmm_update, 800)

    def dmm_read(self, fn):
        method, unit = DMM_FUNCS[fn]
        with self.locks["dmm"]:
            return getattr(self.dev["dmm"], method)(), unit

    def dmm_update(self, res):
        self.dmm_val.set(eng(res[0], res[1]))

    @ui_guard
    def dmm_read_clicked(self):
        self.read_once("dmm", lambda: functools.partial(self.dmm_read, self.dmm_fn.get()), self.dmm_update)

    # ---------------- generator tab ----------------
    def build_gen(self, tab):
        self.gen_vars = {c: {"wave": self.pvar(f"gen{c}_wave", "SINE"), "freq": self.pvar(f"gen{c}_freq", "1000"),
                             "amp": self.pvar(f"gen{c}_amp", "1.0"), "off": self.pvar(f"gen{c}_off", "0"),
                             "load": self.pvar(f"gen{c}_load", "Hi-Z")} for c in (1, 2)}
        for col, c in enumerate((1, 2)):
            g = self.gen_vars[c]
            f = ttk.LabelFrame(tab, text=f"Channel {c}", padding=10)
            f.grid(row=0, column=col, sticky="nw", padx=(0, 12))
            ttk.Label(f, text="Waveform").grid(row=0, column=0, sticky="w", pady=4)
            ttk.Combobox(f, textvariable=g["wave"], values=["SINE", "SQUARE", "RAMP"], state="readonly",
                         width=10).grid(row=0, column=1, sticky="w", padx=6)
            for r, (label, key) in enumerate((("Frequency (Hz)", "freq"), ("Amplitude (Vpp)", "amp"),
                                              ("Offset (V)", "off")), start=1):
                ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=4)
                ttk.Entry(f, textvariable=g[key], width=14).grid(row=r, column=1, sticky="w", padx=6)
            ttk.Label(f, text="Load").grid(row=4, column=0, sticky="w", pady=4)
            ttk.Combobox(f, textvariable=g["load"], values=["Hi-Z", "50 Ω"], state="readonly",
                         width=8).grid(row=4, column=1, sticky="w", padx=6)
            bar = ttk.Frame(f)
            bar.grid(row=5, column=0, columnspan=2, sticky="w", pady=8)
            ttk.Button(bar, text="Apply", command=lambda c=c: self.gen_apply(c)).pack(side="left", padx=2)
            ttk.Button(bar, text="Output ON", command=lambda c=c: self.gen_out(c, True)).pack(side="left", padx=2)
            ttk.Button(bar, text="Output OFF", command=lambda c=c: self.gen_out(c, False)).pack(side="left", padx=2)
        ttk.Label(tab, text="Settings for both channels are saved automatically and restored at start-up; "
                            "outputs are never switched on automatically.", foreground="gray").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=8)

    def gen_values(self, ch):
        g = self.gen_vars[ch]
        return dict(ch=ch, wt=g["wave"].get(),
                    f=num(g["freq"], f"C{ch} frequency", 1e-6, 30e6),
                    a=num(g["amp"], f"C{ch} amplitude", 0.002, 20),
                    o=num(g["off"], f"C{ch} offset", -10, 10),
                    hiz=g["load"].get() == "Hi-Z")

    @staticmethod
    def gen_send(g, p):
        g.write(f"C{p['ch']}:BSWV WVTP,{p['wt']},FRQ,{p['f']},AMP,{p['a']},OFST,{p['o']}")
        g.write(f"C{p['ch']}:OUTP LOAD,{'HZ' if p['hiz'] else '50'}")

    @ui_guard
    def gen_apply(self, ch):
        self.need("gen")
        p = self.gen_values(ch)
        self.save_config()

        def work():
            with self.locks["gen"]:
                self.gen_send(self.dev["gen"], p)

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
            else:
                self.note_applied(("gen", ch), **p)
                self.set_status(f"Generator C{ch}: {p['wt']} {eng(p['f'], 'Hz')}, {p['a']:g} Vpp")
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
                    self.gen_send(g, p)
                g.output(ch, on, hiz=p["hiz"])

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
            else:
                self.note_applied(("gen", ch), out=on, **(p if on else {}))
                self.set_status(f"Generator C{ch} output {'ON' if on else 'OFF'}")
        self.run_bg(work, done)

    # ---------------- scope tab ----------------
    def build_scope(self, tab):
        pv = self.pvar
        self.sc_ch = {1: pv("sc_cap1", True), 2: pv("sc_cap2", True), "MATH": pv("sc_capmath", False)}
        self.sc_math_op = pv("sc_math_op", "Off")
        self.sc_math_src = pv("sc_math_src", "CH1")
        self.sc_math_win = pv("sc_math_win", "Hanning")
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
        self.cur_mode = pv("cur_mode", "Off")
        self.cur_src = pv("cur_src", "CH1")
        self.cur_vars = {k: tk.StringVar(value="") for k in ("x1", "x2", "y1", "y2")}
        self.cur_text = tk.StringVar(value="")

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
        for c, h in enumerate(("Slot", "Channel", "Measurement", "Value")):
            ttk.Label(tbl, text=h, font=("TkDefaultFont", 10, "bold")).grid(row=0, column=c, sticky="w", padx=4)
        for i in range(len(SCOPE_DEFAULT_SLOTS)):
            ttk.Label(tbl, text=str(i + 1)).grid(row=i + 1, column=0, sticky="w", padx=4)
            ttk.Combobox(tbl, textvariable=self.sc_slot_ch[i], values=["CH1", "CH2", "MATH"], state="readonly",
                         width=6).grid(row=i + 1, column=1, padx=4, pady=1)
            ttk.Combobox(tbl, textvariable=self.sc_slot_type[i], values=[l for _, l, _ in SCOPE_MEAS],
                         state="readonly", width=10).grid(row=i + 1, column=2, padx=4, pady=1)
            ttk.Label(tbl, textvariable=self.sc_slot_val[i], width=14, font=("TkDefaultFont", 11)).grid(
                row=i + 1, column=3, sticky="w", padx=4)

        # ---- Setup page (volts/div, coupling, time/div)
        ps = ttk.Frame(nb, padding=8)
        nb.add(ps, text="Setup")
        for c, h in enumerate(("", "Volts/div", "Coupling")):
            ttk.Label(ps, text=h, font=("TkDefaultFont", 10, "bold")).grid(row=0, column=c, sticky="w", padx=6)
        for r, ch in enumerate((1, 2), start=1):
            ttk.Label(ps, text=f"CH{ch}").grid(row=r, column=0, sticky="w", padx=6, pady=3)
            ttk.Combobox(ps, textvariable=self.sc_vdiv[ch], values=VDIV_LABELS, state="readonly",
                         width=9).grid(row=r, column=1, padx=6)
            ttk.Combobox(ps, textvariable=self.sc_coup[ch], values=["DC", "AC", "GND"], state="readonly",
                         width=6).grid(row=r, column=2, padx=6)
        ttk.Label(ps, text="Time/div").grid(row=3, column=0, sticky="w", padx=6, pady=(10, 3))
        self.sc_tdiv_cb = ttk.Combobox(ps, textvariable=self.sc_tdiv, values=TDIV_LABELS, state="readonly",
                                       width=9)
        self.sc_tdiv_cb.grid(row=3, column=1, padx=6, pady=(10, 3))
        bb = ttk.Frame(ps)
        bb.grid(row=4, column=0, columnspan=3, sticky="w", pady=10)
        ttk.Button(bb, text="Apply to scope", command=self.scope_setup_apply).pack(side="left", padx=3)
        ttk.Button(bb, text="Read from scope", command=self.scope_setup_read).pack(side="left", padx=3)
        ttk.Label(ps, text="Tip: press 'Read from scope' first so these boxes match the scope. The V/div the "
                           "scope accepts depends on its probe setting (TDS with x10 probe: 20 mV to 50 V; SDS: 2 mV to "
                           "10 V times the probe factor). The scope's "
                           "actual V/div, coupling, probe, time/div and trigger are read at every capture and "
                           "written into saved pictures.", foreground="gray", wraplength=330,
                  justify="left").grid(row=5, column=0, columnspan=3, sticky="w")

        # ---- Math / FFT page
        pmath = ttk.Frame(nb, padding=8)
        nb.add(pmath, text="Math / FFT")
        ttk.Label(pmath, text="Operation").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Combobox(pmath, textvariable=self.sc_math_op, values=["Off", "CH1+CH2", "CH1-CH2", "CH2-CH1", "FFT"],
                     state="readonly", width=10).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(pmath, text="FFT source").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Combobox(pmath, textvariable=self.sc_math_src, values=["CH1", "CH2"], state="readonly",
                     width=10).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(pmath, text="Window").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Combobox(pmath, textvariable=self.sc_math_win, values=["Hanning", "Flattop", "Rectangular"],
                     state="readonly", width=12).grid(row=2, column=1, sticky="w", padx=6)
        ttk.Button(pmath, text="Apply to scope", command=self.scope_math_apply).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=8)
        zf = ttk.LabelFrame(pmath, text="FFT zoom", padding=6)
        zf.grid(row=4, column=0, columnspan=2, sticky="ew", pady=4)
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
        ttk.Label(pmath, text="Tektronix: sent with 'Apply to scope' and before each math capture.\n"
                              "Siglent SDS: math and FFT are computed on the PC from the captured\n"
                              "waveforms (the FFT zoom boxes are not used).",
                  foreground="gray", justify="left").grid(row=5, column=0, columnspan=2, sticky="w", pady=4)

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
            e = ttk.Entry(pc, textvariable=self.cur_vars[k], width=16)
            e.grid(row=r, column=1, sticky="w", padx=6)
            e.bind("<Return>", lambda ev, k=k: self.cursor_entry(k))
            e.bind("<FocusOut>", lambda ev, k=k: self.cursor_entry(k))
        ttk.Button(pc, text="Reset cursors", command=self.cursor_reset).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Label(pc, text="Capture a waveform, set the mode, then drag the dashed lines on the plot with the "
                           "mouse, or type exact positions (e.g. 1.5 ms, 2k, 300 mV). With MATH + FFT the "
                           "cursors move to the FFT plot and read frequency and dB. Cursor values are also "
                           "written into saved pictures.", foreground="gray", wraplength=330,
                  justify="left").grid(row=7, column=0, columnspan=2, sticky="w")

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
    def read_waveform_siglent(scope, chs, math_expr=None, want_info=True):
        """Siglent SDS: read CH1/CH2 from one frozen acquisition; math/FFT are computed here."""
        real = [c for c in chs if c != "MATH"]
        need = set(real)
        if "MATH" in chs and math_expr:
            need |= {int(c) for c in re.findall(r"CH([12])", math_expr.upper())}
        raw, all_err, info = scope.read_waveforms(sorted(need), want_info=want_info) if need else ({}, {}, {})
        data = {c: raw[c] for c in real if c in raw}
        errors = {c: e for c, e in all_err.items() if c in real}
        if "MATH" in chs:
            if not math_expr:
                errors["MATH"] = "no math operation chosen"
            else:
                try:
                    data["MATH"] = soft_math(math_expr, raw)
                except Exception as e:
                    miss = [c for c in sorted(need) if c not in raw]
                    errors["MATH"] = (all_err.get(miss[0]) if miss else None) or str(e)
        return data, errors, info

    @staticmethod
    def read_waveform(scope, chs, math_expr=None, fft_cmds=(), want_info=True):
        """Returns (data, errors). chs may contain 1, 2 and "MATH"; working channels are returned
        even if another one fails."""
        if getattr(scope, "kind", "tek") == "siglent":
            return App.read_waveform_siglent(scope, chs, math_expr, want_info)
        s = scope.inst
        old_timeout = s.timeout
        out, errors, info = {}, {}, {}
        stopped = False

        # scope setup, for the saved pictures (short timeout, gives up after two failures)
        s.timeout = 1500
        bad = 0 if want_info else 2   # want_info=False skips the (slow) settings queries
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
            if stopped:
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

    @ui_guard
    def scope_math_apply(self):
        self.need("scope")
        expr = self.math_expr()
        cmds = self.fft_cmds(expr)
        soft = getattr(self.dev["scope"], "kind", "tek") == "siglent"

        def work():
            with self.locks["scope"]:
                sc = self.dev["scope"]
                if soft:
                    return   # nothing to send: math/FFT are computed here from the captured waveforms
                if expr:
                    sc.write(f'MATH:DEFINE "{expr}"')
                    time.sleep(0.3)
                    for c in cmds:
                        sc.write(c)
                        time.sleep(0.1)
                    sc.write("SELect:MATH ON")
                else:
                    sc.write("SELect:MATH OFF")
        self.run_bg(work, self.report(f"Scope math: {expr or 'off'}" +
                                      (" (computed on the PC when you capture)" if soft else "")))

    @ui_guard
    def scope_capture(self):
        self.need("scope")
        chs = [c for c in (1, 2) if self.sc_ch[c].get()]
        expr = self.math_expr()
        fft_cmds = []
        if self.sc_ch["MATH"].get():
            if not expr:
                raise ValueError("Choose a math operation (not 'Off') to capture the math waveform.")
            fft_cmds = self.fft_cmds(expr)
            chs.append("MATH")
        if not chs:
            raise ValueError("Tick CH1, CH2 and/or Math next to 'Waveform capture'.")
        kind = "FFT" if expr and expr.startswith("FFT") else "time"
        cap_gui = {"math": expr, "idn": self.idns.get("scope", ""),
                   "fft_zoom": (self.sc_fft_hz.get(), self.sc_fft_hpos.get(), self.sc_fft_vz.get(),
                                self.sc_fft_vpos.get()) if kind == "FFT" and "MATH" in chs else None}

        def work():
            with self.locks["scope"]:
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

    # ---------------- software cursors ----------------
    def cursor_panel(self, ctx=None):
        ctx = ctx or self.plot_ctx
        if not ctx or not ctx["panels"]:
            return None
        return pick_panel(ctx, self.cur_src.get())

    def cursor_refresh(self, *_):
        """Re-create the cursor lines on the current plot and update the readout."""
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
            v.set(fmt(self.cur[k], pn["xunit"] if k[0] == "x" else pn["yunit"]))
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
        self.cursor_refresh()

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
        self.cursor_move(k, pn)
        self.cursor_sync()
        self.canvas_scope.draw_idle()

    def cursor_release(self, ev):
        self._drag = None

    # ---------------- scope setup: volts/div, coupling, time/div ----------------
    @ui_guard
    def scope_setup_apply(self):
        self.need("scope")
        vals = {c: (lookup(VDIV_BY_LABEL, self.sc_vdiv[c], f"CH{c} volts/div"), self.sc_coup[c].get())
                for c in (1, 2)}
        tdiv = lookup(TDIV_BY_LABEL, self.sc_tdiv, "Time/div")
        self.save_config()

        def work():
            with self.locks["scope"]:
                self.dev["scope"].apply_setup(vals, tdiv)
        self.run_bg(work, self.report("Scope setup applied (use 'Read from scope' to see what it accepted)"))

    @ui_guard
    def scope_setup_read(self):
        self.need("scope")

        def work():
            with self.locks["scope"]:
                return self.dev["scope"].read_setup()

        def done(res, err):
            if err:
                self.set_status(f"Error: {err}")
                return
            if not res:
                self.set_status("The scope did not answer. Try again.")
                return
            for c in (1, 2):
                if f"v{c}" in res:
                    self.sc_vdiv[c].set(nearest_label(VDIV_STEPS, VDIV_LABELS, res[f"v{c}"]))
                if res.get(f"c{c}") in ("AC", "DC", "GND"):
                    self.sc_coup[c].set(res[f"c{c}"])
            if "t" in res:
                self.sc_tdiv.set(nearest_label(TDIV_STEPS, TDIV_LABELS, res["t"]))
            self.save_config()
            self.set_status("Scope setup read from the scope.")
        self.run_bg(work, done)

    # ---------------- saved pictures with all the info ----------------
    def bench_lines(self):
        def val(var):
            try:
                return f"{float(str(var.get()).replace(',', '.')):g}"
            except ValueError:
                return str(var.get())
        L, star = [], False
        for c in (1, 2):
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
        for c in (1, 2):
            a = self.applied.get(("gen", c), {})
            g = self.gen_vars[c]
            if "wt" in a:
                wt, fr, am, of, hiz, tag = a["wt"], f"{a['f']:g}", f"{a['a']:g}", f"{a['o']:g}", a["hiz"], ""
            else:
                wt, fr, am, of = g["wave"].get(), val(g["freq"]), val(g["amp"]), val(g["off"])
                hiz, tag, star = g["load"].get() == "Hi-Z", " *", True
            out = ""
            if a.get("out") is not None:
                out = "  output " + ("ON" if a["out"] else "OFF")
            L.append(f"GEN C{c}: {wt} {fr} Hz, {am} Vpp")
            L.append(f"   offset {of} V, {'Hi-Z' if hiz else '50 ohm'}{out}{tag}")
        if self.dmm_val.get() != "—":
            L.append(f"DMM {self.dmm_fn.get()}: {self.dmm_val.get()} (last read)")
        if star:
            L.append("* as entered in the GUI, not applied this session")
        return L

    def scope_info_lines(self):
        i = self.last_info or {}
        L = []
        if i.get("idn"):
            L.append(i["idn"][:58])
        if "time" in i:
            L.append(f"Captured {i['time']:%Y-%m-%d %H:%M:%S}")
        if "tdiv" in i:
            s = f"Time/div: {eng(i['tdiv'], 's')}"
            if "hpos" in i:
                s += f"   H pos: {eng(i['hpos'], 's')}"
            L.append(s)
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
        trig = [str(i[k]) for k in ("trig_src", "trig_slope") if k in i]
        if "trig_level" in i:
            trig.append(f"level {eng(i['trig_level'], 'V')}")
        if trig:
            L.append("Trigger: " + " ".join(trig))
        if "acq" in i:
            L.append(f"Acquire: {i['acq']}")
        if i.get("math"):
            L.append(f"Math: {i['math']}")
        if i.get("fft_zoom"):
            hz, hp, vz, vp = i["fft_zoom"]
            L.append(f"FFT zoom: H {hz} @{hp}%   V {vz} @{vp} div")
        if self.last_wave:
            L.append(f"Points: {len(next(iter(self.last_wave.values()))[0])}")
        return L or ["(no setup info was read from the scope)"]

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
    def scope_save_picture(self):
        if not self.last_wave:
            raise RuntimeError("Capture a waveform first.")
        fn = filedialog.asksaveasfilename(
            defaultextension=".png", filetypes=[("PNG image", "*.png"), ("PDF", "*.pdf"), ("SVG", "*.svg")],
            initialfile=f"scope_{datetime.now():%Y%m%d_%H%M%S}.png")
        if not fn:
            return
        fig = Figure(figsize=(12, 8.6), dpi=150)
        ctx = render_wave(fig, self.last_wave, self.last_math_kind, rect=(0, 0.30, 1, 0.95))
        mode = self.cur_mode.get()
        if mode != "Off" and self.cur:
            pn, name = pick_panel(ctx, self.cur_src.get())
            if self.cur_panel_name == name:
                draw_cursors(pn, self.cur, mode)
        meas = self.scope_measure_info()
        col2 = self.scope_cursor_info(ctx) + ([""] + ["Measurements (last read)"] + meas if meas else [])
        when = self.last_info.get("time", datetime.now())
        draw_info(fig, f"Oscilloscope capture - {when:%Y-%m-%d %H:%M:%S}",
                  [("Scope setup", self.scope_info_lines()), ("Cursors and measurements", col2),
                   ("Bench settings", self.bench_lines())])
        fig.savefig(fn, dpi=150)
        self.set_status(f"Saved picture {fn}")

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
        self.fs_method = pv("fs_method", FS_METHODS[0])
        self.fs_autosettle = pv("fs_autosettle", True)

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
                                          ("Amplitude (Vpp)", self.fs_amp), ("Settle (s, min if auto)", self.fs_settle)]):
            ttk.Label(b, text=label).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(b, textvariable=var, width=10).grid(row=r, column=1, padx=6)
        ttk.Label(b, text="Method").grid(row=6, column=0, sticky="w", pady=2)
        ttk.Combobox(b, textvariable=self.fs_method, values=FS_METHODS, state="readonly", width=38).grid(
            row=6, column=1, columnspan=2, padx=6, sticky="w")
        ttk.Checkbutton(b, text="Autorange scope each point (slow)", variable=self.fs_auto).grid(
            row=7, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(b, text="Auto settle time from frequency (settle = min + averaging time)",
                        variable=self.fs_autosettle).grid(row=8, column=0, columnspan=3, sticky="w")
        ttk.Button(b, text="Start frequency sweep", command=self.start_freq_sweep).grid(
            row=9, column=0, columnspan=3, pady=6)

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
                  f"{p['start']:g} Hz to {p['stop']:g} Hz, {p['pts']} log points",
                  "Settle: " + (f"auto, {p['settle']:g} s + averaging time" if p.get("autosettle")
                                else f"fixed {p['settle']:g} s"),
                  "Scope autorange: " + ("on" if p.get("auto") else "off"),
                  "Method: " + ("waveform capture + sine fit" if p.get("fit") else "scope measurements"),
                  "Gain = CH2/CH1 Vpp; phase " + ("CH2-CH1 from sine fit" if p.get("fit")
                                                  else "from the scope")]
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
                 fit=self.fs_method.get() == FS_METHODS[1], autosettle=self.fs_autosettle.get(),
                 hiz=self.gen_vars[gch]["load"].get() == "Hi-Z")
        if p["stop"] <= p["start"]:
            raise ValueError("Stop must be greater than Start.")
        self.begin_sweep(lambda: self.freq_sweep_work(p), "Frequency", {"kind": "freq", "params": p})

    def fit_point(self, sc, fr):
        """Capture CH1+CH2 from one frozen acquisition and sine-fit both. -> (v1_pp, v2_pp, phase_deg)."""
        err = None
        for _ in range(2):
            data, errors, _info = self.read_waveform(sc, [1, 2], want_info=False)
            if 1 in data and 2 in data:
                a1, p1, _, _ = sine_fit(*data[1], fr)
                a2, p2, _, _ = sine_fit(*data[2], fr)
                ph = (math.degrees(p2 - p1) + 180.0) % 360.0 - 180.0   # CH2 relative to CH1
                return 2 * a1, 2 * a2, ph
            err = errors
        self.q.put(lambda: self.set_status(f"Capture failed at {fr:g} Hz: {err}"))
        nan = float("nan")
        return nan, nan, nan

    def freq_sweep_work(self, p):
        gen, sc = self.dev["gen"], self.dev["scope"]
        ratio = (p["stop"] / p["start"]) ** (1.0 / (p["pts"] - 1))
        freqs = [p["start"] * ratio ** i for i in range(p["pts"])]
        fn, f, w = ma.csv_writer("freq_sweep", ["freq_Hz", "ch1_Vpp", "ch2_Vpp", "gain_dB", "phase_deg"])
        rows = []
        n_avg = 16

        def settle_for(fr):
            return ma.settle_time(fr, base=p["settle"], n_avg=n_avg, scope=sc) if p["autosettle"] else p["settle"]

        try:
            with self.locks["gen"]:
                gen.sine(p["ch"], freqs[0], p["amp"])
                gen.output(p["ch"], True, hiz=p["hiz"])
            with self.locks["scope"]:
                if p["fit"]:
                    sc.show_channels(1, 2)
                sc.setup_channel(1, p["amp"] / 4)
                sc.setup_channel(2, p["amp"] / 4)
                sc.set_averaging(n_avg)
                sc.setup_trigger(1)
            for i, fr in enumerate(freqs):
                if self.stop_evt.is_set():
                    break
                st = settle_for(fr)
                with self.locks["gen"]:
                    gen.sine(p["ch"], fr, p["amp"])
                with self.locks["scope"]:
                    sc.set_timebase(sc.timebase_for(fr))
                    time.sleep(st)
                    if p["auto"]:
                        ar = dict(settle=st) if p["autosettle"] else {}
                        sc.autorange(1, **ar)
                        sc.autorange(2, **ar)
                    sc.trigger_50()
                    time.sleep(st)
                    if p["fit"]:
                        v1, v2, ph = self.fit_point(sc, fr)
                    else:
                        v1, v2 = sc.measure(1, "PK2pk"), sc.measure(2, "PK2pk")
                        ph = sc.measure(2, "PHAse")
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