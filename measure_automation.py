#!/usr/bin/env python3
"""
Measurement automation for:
  - Siglent SPD3303X-E  (power supply)
  - Siglent SDM3045X    (4½-digit DMM)
  - Siglent SDG1032X    (function / arbitrary waveform generator)
  - Tektronix TDS202B   (2-channel scope)

Install:  pip install pyvisa pyvisa-py pyusb
          (or use NI-VISA / Keysight VISA instead of pyvisa-py)

Usage:
  python measure_automation.py idn
  python measure_automation.py psu-sweep  --ch 1 --start 0 --stop 5 --step 0.5 --ilimit 0.1
  python measure_automation.py freq-sweep --start 100 --stop 100000 --points 20 --amp 1.0

Wiring for freq-sweep (frequency response / Bode magnitude of a DUT):
  SDG1032X CH1 --> DUT input  AND  scope CH1 (reference)
  DUT output   --> scope CH2
  (scope inputs: set probes to the same attenuation, e.g. 1x)

Edit the RESOURCES dict below with your VISA addresses. Run `idn` mode to
list what VISA can see.
"""
import argparse
import csv
import math
import re
import sys
import time
from datetime import datetime

import numpy as np
import pyvisa

# ----------------------------------------------------------------------------
# VISA addresses. Use `python -c "import pyvisa; print(pyvisa.ResourceManager().list_resources())"`
# to find them. LAN example: "TCPIP0::192.168.1.50::inst0::INSTR"
# ----------------------------------------------------------------------------
RESOURCES = {
    "psu":   "USB0::0xF4EC::0x1430::SPD3XIDQ000000::INSTR",
    "dmm":   "USB0::0xF4EC::0x1208::SDM34000000000::INSTR",
    "gen":   "USB0::0xF4EC::0x1103::SDG1XCAQ000000::INSTR",
    "scope": "USB0::0x0699::0x0368::C000000::INSTR",
}

#eigen adressen (LAN, serienummers) staan in resources_local.json, komt niet in git.
import json
import os
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources_local.json")) as _f:
        RESOURCES.update({k: v for k, v in json.load(_f).items() if k in RESOURCES})
except FileNotFoundError:
    pass

TIMEOUT_MS = 10000


def _src(ch):
    """Channel number -> CH1/CH2, or pass through "MATH"."""
    return ch if isinstance(ch, str) else f"CH{ch}"


class InstrumentError(RuntimeError):
    pass


class Instrument:
    def __init__(self, rm, addr, name):
        self.name = name
        self.inst = rm.open_resource(addr)
        self.inst.timeout = TIMEOUT_MS
        self.inst.write_termination = "\n"
        self.inst.read_termination = "\n"

    def write(self, cmd):
        self.inst.write(cmd)

    def query(self, cmd):
        try:
            return self.inst.query(cmd).strip()
        except pyvisa.errors.VisaIOError as e:
            raise InstrumentError(f"{self.name}: no answer to '{cmd}' ({e.abbreviation})") from e

    def idn(self):
        return self.query("*IDN?")

    def close(self):
        self.inst.close()


# ----------------------------------------------------------------------------
# Siglent SPD3303X-E
# ----------------------------------------------------------------------------
class SPD3303X(Instrument):
    def set_output(self, ch, volts, amps):
        self.write(f"CH{ch}:VOLTage {volts:.3f}")
        self.write(f"CH{ch}:CURRent {amps:.3f}")

    def output(self, ch, on):
        self.write(f"OUTPut CH{ch},{'ON' if on else 'OFF'}")

    def meas_v(self, ch):
        return float(self.query(f"MEASure:VOLTage? CH{ch}"))

    def meas_i(self, ch):
        return float(self.query(f"MEASure:CURRent? CH{ch}"))

    def ch3(self, on):
        self.write(f"OUTPut CH3,{'ON' if on else 'OFF'}")

    def track(self, mode):
        """0 = independent, 1 = series, 2 = parallel."""
        self.write(f"OUTPut:TRACK {int(mode)}")


# ----------------------------------------------------------------------------
# Siglent SDM3045X
# ----------------------------------------------------------------------------
class SDM3045X(Instrument):
    def vdc(self, rng="AUTO"):
        return float(self.query("MEASure:VOLTage:DC? " + rng))

    def vac(self, rng="AUTO"):
        return float(self.query("MEASure:VOLTage:AC? " + rng))

    def idc(self, rng="AUTO"):
        return float(self.query("MEASure:CURRent:DC? " + rng))

    def res(self, rng="AUTO"):
        return float(self.query("MEASure:RESistance? " + rng))

    def freq(self):
        return float(self.query("MEASure:FREQuency?"))

    def send(self, cmds, pause=0.05):
        for c in cmds:
            self.write(c)
            time.sleep(pause)

    def read(self, timeout_ms=15000):
        """Trigger one reading of the configured function (READ?)."""
        old = self.inst.timeout
        self.inst.timeout = timeout_ms
        try:
            return float(self.query("READ?"))
        finally:
            self.inst.timeout = old


# ----------------------------------------------------------------------------
# Siglent SDG1032X
# ----------------------------------------------------------------------------
class SDG1032X(Instrument):
    def sine(self, ch, freq, amp_vpp, offset=0.0):
        self.write(f"C{ch}:BSWV WVTP,SINE,FRQ,{freq},AMP,{amp_vpp},OFST,{offset},PHSE,0")

    def output(self, ch, on, hiz=True):
        load = "HZ" if hiz else "50"
        self.write(f"C{ch}:OUTP {'ON' if on else 'OFF'},LOAD,{load}")


# ----------------------------------------------------------------------------
# Tektronix TDS202B
# ----------------------------------------------------------------------------
class TDS202B(Instrument):
    INVALID = 9.0e37  # scope returns 9.9E37 when a measurement is invalid

    def __init__(self, rm, addr, name):
        super().__init__(rm, addr, name)
        self._slot_cfg = {}     # slot number -> (channel, type) currently programmed
        self._slots_ok = True   # falls back to slow immediate measurements if slots fail

    def setup_slot(self, n, ch, mtype):
        """Program measurement slot n (1-5) once; reading it later is a single query."""
        self.write(f"MEASUrement:MEAS{n}:SOUrce {_src(ch)}")
        self.write(f"MEASUrement:MEAS{n}:TYPe {mtype}")
        self._slot_cfg[n] = (ch, mtype)

    def slot_value(self, n, ch, mtype, settle=0.3):
        """Fast measurement: one query per value (slot is re-programmed only when it changes)."""
        if not self._slots_ok or mtype == "PHAse":   # phase is only available as an immediate measurement
            return self.measure(ch, mtype)
        try:
            if self._slot_cfg.get(n) != (ch, mtype):
                self.setup_slot(n, ch, mtype)
                time.sleep(settle)
            val = float(self.query(f"MEASUrement:MEAS{n}:VALue?"))
        except (pyvisa.errors.VisaIOError, InstrumentError):
            self._slots_ok = False
            return self.measure(ch, mtype)
        return float("nan") if abs(val) > self.INVALID else val

    def setup_channel(self, ch, vdiv, coupling="AC"):
        self.write(f"CH{ch}:COUPling {coupling}")
        self.write(f"CH{ch}:SCAle {vdiv}")
        self.write(f"CH{ch}:POSition 0")

    def set_timebase(self, sec_per_div):
        self.write(f"HORizontal:MAIn:SCAle {sec_per_div:.3E}")

    def set_averaging(self, n=16):
        self.write("ACQuire:MODe AVErage")
        self.write(f"ACQuire:NUMAVg {n}")

    def measure(self, ch, mtype):
        """mtype: PK2pk, CRMs, MEAN, FREQuency, PERIod, PHAse, MAXImum, MINImum..."""
        self.write(f"MEASUrement:IMMed:SOUrce {_src(ch)}")
        self.write(f"MEASUrement:IMMed:TYPe {mtype}")
        time.sleep(0.15)
        val = float(self.query("MEASUrement:IMMed:VALue?"))
        return float("nan") if abs(val) > self.INVALID else val

    def autorange(self, ch, steps=(0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5),
                  settle=0.4, slot=5):
        """Start from the current V/div and step up/down until the signal fills 2-6.5 divisions."""
        self.setup_slot(slot, ch, "PK2pk")
        time.sleep(0.3)
        cur = float(self.query(f"CH{ch}:SCAle?"))
        idx = min(range(len(steps)), key=lambda i: abs(steps[i] - cur))
        for _ in range(8):
            self.write(f"CH{ch}:SCAle {steps[idx]}")
            time.sleep(settle)
            pp = self.slot_value(slot, ch, "PK2pk", settle=0)
            vdiv = steps[idx]
            if math.isnan(pp) or pp > 6.5 * vdiv:
                new = min(idx + 1, len(steps) - 1)
            elif pp < 2.0 * vdiv:
                new = max(idx - 1, 0)
            else:
                break
            if new == idx:
                break
            idx = new
        return steps[idx]


# ----------------------------------------------------------------------------
# Siglent SDS1000X-E / SDS2000X-E scopes (SDS1202X-E, SDS1104X-E, ...)
# Uses Siglent's classic command set (C1:VDIV, TDIV, TRMD, C1:PAVA?, C1:WF? DAT2 ...).
# Same methods as TDS202B where the GUI needs them (slot_value, autorange), plus capture / read_setup / read_trigger.
# ----------------------------------------------------------------------------
SDS_MEAS = {"PK2pk": "PKPK", "CRMs": "CRMS", "MEAN": "MEAN", "FREQuency": "FREQ", "PERIod": "PER",
            "MAXImum": "MAX", "MINImum": "MIN", "RISe": "RISE", "FALL": "FALL", "PWIdth": "PWID",
            "NWIdth": "NWID"}
_SDS_PRE = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}
_SDS_NUM = re.compile(r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([A-Za-zµ/%]*)")
_SDS_UNITS = ("v", "s", "hz", "sa", "pts", "a", "w", "db")


def sds_body(reply):
    """Drop a command header like 'C1:VDIV ' from a reply (headers are normally switched off with CHDR OFF)."""
    r = reply.strip()
    if " " in r:
        head, rest = r.split(" ", 1)
        if re.fullmatch(r"[\w:*']+", head) and rest.strip():
            return rest.strip()
    return r


def sds_val(reply):
    """Number from a reply such as '5.00E-01V', '500.0kSa/s', '14kpts' (NaN for '****' or nothing)."""
    r = sds_body(reply)
    if "*" in r:
        return float("nan")
    m = _SDS_NUM.search(r)
    if not m:
        return float("nan")
    x, u = float(m.group(1)), m.group(2)
    if len(u) > 1 and u[0] in _SDS_PRE and u[1:].lower().startswith(_SDS_UNITS):
        x *= _SDS_PRE[u[0]]
    return x


def sds_si(x, unit):
    """Number with an SI prefix in Siglent's spelling: 500US, 2MS (= 2 ms), 1.5V, 200MV (= 200 mV)."""
    if x == 0:
        return f"0{unit}"
    for scale, p in ((1e0, ""), (1e-3, "M"), (1e-6, "U"), (1e-9, "N"), (1e-12, "P")):
        if abs(x) >= scale * 0.9999999:
            return f"{x / scale:.6g}{p}{unit}"
    return f"{x:.6g}{unit}"


class SDS1000XE(Instrument):
    INVALID = 9.0e37

    def __init__(self, rm, addr, name):
        super().__init__(rm, addr, name)
        self.inst.timeout = 5000
        try:
            self.write("CHDR OFF")     # replies without the 'C1:VDIV ' style header
        except Exception:
            pass

    # ---- small helpers
    def qv(self, cmd):
        return sds_val(self.query(cmd))

    def qs(self, cmd):
        return sds_body(self.query(cmd))

    def read_block(self, cmd):
        """Send a '...WF? DAT2' style query and return the raw bytes of the '#9nnnnnnnnn<data>' block."""
        s = self.inst
        old = s.read_termination
        s.read_termination = None
        try:
            s.write(cmd)
            buf = s.read_raw()
            while b"#" not in buf:
                buf += s.read_raw()
            i = buf.index(b"#")
            nd = int(buf[i + 1:i + 2])
            n = int(buf[i + 2:i + 2 + nd])
            start = i + 2 + nd
            while len(buf) < start + n:
                buf += s.read_raw()
            return buf[start:start + n]
        finally:
            s.read_termination = old

    # ---- measurements
    def measure(self, ch, mtype):
        if ch == "MATH" or mtype not in SDS_MEAS:
            return float("nan")     # no hardware math channel / phase measurement on this series
        name = SDS_MEAS[mtype]
        r = sds_body(self.query(f"C{ch}:PAVA? {name}"))
        if "," in r:
            r = r.split(",", 1)[1]
        val = sds_val(r)
        return float("nan") if abs(val) > self.INVALID else val

    def slot_value(self, n, ch, mtype, settle=0.0):
        return self.measure(ch, mtype)

    def autorange(self, ch, steps=(0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10),
                  settle=0.5, slot=None):
        cur = self.qv(f"C{ch}:VDIV?")
        idx = min(range(len(steps)), key=lambda i: abs(steps[i] - cur))
        for _ in range(10):
            self.write(f"C{ch}:VDIV {sds_si(steps[idx], 'V')}")
            time.sleep(settle)
            pp = self.measure(ch, "PK2pk")
            vdiv = steps[idx]
            if math.isnan(pp) or pp > 6.5 * vdiv:
                new = min(idx + 1, len(steps) - 1)
            elif pp < 2.0 * vdiv:
                new = max(idx - 1, 0)
            else:
                break
            if new == idx:
                break
            idx = new
        return steps[idx]

    # ---- settings read-back for the GUI
    COUP_IN = {"D1M": "DC", "D50": "DC", "A1M": "AC", "A50": "AC", "GND": "GND"}

    def read_setup(self):
        res = {}
        bwl = {}
        try:
            toks = [t.strip().upper() for t in self.qs("BWL?").split(",")]
            bwl = dict(zip(toks[0::2], toks[1::2]))
        except Exception:
            pass
        for c in (1, 2):
            for key, cmd, conv in ((f"v{c}", f"C{c}:VDIV?", sds_val), (f"p{c}", f"C{c}:ATTN?", sds_val),
                                   (f"c{c}", f"C{c}:CPL?", lambda r: self.COUP_IN.get(sds_body(r).upper())),
                                   (f"i{c}", f"C{c}:INVS?", sds_body)):
                try:
                    res[key] = conv(self.query(cmd))
                except Exception:
                    pass
            if f"C{c}" in bwl:
                res[f"b{c}"] = bwl[f"C{c}"]
            try:   # position in divisions = -offset / (volts per div)
                res[f"y{c}"] = -self.qv(f"C{c}:OFST?") / res[f"v{c}"]
            except Exception:
                pass
        for key, cmd in (("t", "TDIV?"), ("h", "TRDL?")):
            try:
                res[key] = self.qv(cmd)
            except Exception:
                pass
        return res

    SLOPE_IN = {"POS": "RISE", "NEG": "FALL"}

    def read_trigger(self):
        res = {}
        src = None
        try:
            toks = [t.strip() for t in self.qs("TRSE?").split(",")]
            res["type"] = toks[0].upper()
            d = dict(zip((t.upper() for t in toks[1::2]), toks[2::2]))
            src = d.get("SR")
            if d.get("HT", "OFF").upper() == "TI" and "HV" in d:
                res["hold"] = str(sds_val(d["HV"]))
        except Exception:
            pass
        names = {"EX": "EXT", "EX5": "EXT5", "C1": "CH1", "C2": "CH2", "C3": "CH3", "C4": "CH4"}
        if src:
            res["src"] = names.get(src.upper(), src.upper())
        for key, cmd in (("mode", "TRMD?"), ("state", "SAST?")):
            try:
                res[key] = self.qs(cmd)
            except Exception:
                pass
        if src and src.upper().startswith("C"):
            for key, cmd, conv in (("slope", f"{src}:TRSL?", lambda r: self.SLOPE_IN.get(sds_body(r).upper(), "")),
                                   ("coup", f"{src}:TRCP?", sds_body), ("level", f"{src}:TRLV?", sds_val)):
                try:
                    res[key] = conv(self.query(cmd))
                except Exception:
                    pass
        return res

    # ---- waveform capture (the maths is done here in software)
    @staticmethod
    def parse_math(expr):
        """'FFT (CH1, HANNING)' -> ('FFT', 1, 'HANNING'); 'CH1-CH2' -> ('-', 1, 2)."""
        m = re.match(r"^FFT\s*\(\s*CH([12])\s*,\s*(\w+)\s*\)$", expr or "")
        if m:
            return "FFT", int(m.group(1)), m.group(2).upper()
        m = re.match(r"^CH([12])([+-])CH([12])$", expr or "")
        if m:
            return m.group(2), int(m.group(1)), int(m.group(3))
        raise ValueError(f"math '{expr}' is not supported for this scope")

    @staticmethod
    def window(name, n):
        k = np.arange(n)
        x = 2 * np.pi * k / max(n - 1, 1)
        if name.startswith("HANN"):
            return 0.5 - 0.5 * np.cos(x)
        if name.startswith("HAMM"):
            return 0.54 - 0.46 * np.cos(x)
        if name.startswith("BLACK"):
            return 0.42 - 0.5 * np.cos(x) + 0.08 * np.cos(2 * x)
        if name.startswith("FLAT"):
            return 1 - 1.93 * np.cos(x) + 1.29 * np.cos(2 * x) - 0.388 * np.cos(3 * x) + 0.0322 * np.cos(4 * x)
        return np.ones(n)

    def capture(self, chs, expr=None, max_points=70000):
        """Returns (data, errors, info) like the TDS path. chs: 1, 2 and/or "MATH"."""
        out, errors, info = {}, {}, {}
        s = self.inst
        old_timeout = s.timeout
        s.timeout = 1500
        bad = 0

        def tq(key, cmd, conv=sds_val):
            nonlocal bad
            if bad >= 2:
                return
            try:
                info[key] = conv(self.query(cmd))
            except Exception:
                bad += 1
            time.sleep(0.03)

        was_running = True
        try:
            was_running = "stop" not in self.qs("SAST?").lower()
        except Exception:
            pass
        orig_mode = "AUTO"
        try:
            orig_mode = self.qs("TRMD?").upper()
        except Exception:
            pass
        for c in (1, 2):
            tq(f"vdiv{c}", f"C{c}:VDIV?")
            tq(f"coup{c}", f"C{c}:CPL?", lambda r: self.COUP_IN.get(sds_body(r).upper(), sds_body(r)))
            tq(f"probe{c}", f"C{c}:ATTN?")
            tq(f"on{c}", f"C{c}:TRA?", lambda r: "0" if sds_body(r).upper() == "OFF" else "1")
        tq("tdiv", "TDIV?")
        tq("hpos", "TRDL?")
        tq("acq", "ACQW?", sds_body)
        try:
            trg = self.read_trigger()
            info["trig_src"] = trg.get("src")
            info["trig_slope"] = trg.get("slope")
            if isinstance(trg.get("level"), float):
                info["trig_level"] = trg["level"]
            info = {k: v for k, v in info.items() if v is not None}
        except Exception:
            pass
        s.timeout = 10000

        need = set(c for c in chs if c != "MATH")
        mathspec = None
        if "MATH" in chs:
            try:
                mathspec = self.parse_math(expr)
                need |= {mathspec[1]} | ({mathspec[2]} if mathspec[0] != "FFT" else set())
            except ValueError as e:
                errors["MATH"] = str(e)
        raw = {}
        try:
            self.write("STOP")
            time.sleep(0.3)
            try:
                sr = self.qv("SARA?")
            except Exception:
                sr = float("nan")
            for c in sorted(need):
                try:
                    if sds_body(self.query(f"C{c}:TRA?")).upper() == "OFF":
                        raise RuntimeError(f"CH{c} is switched off on the scope")
                    vdiv = self.qv(f"C{c}:VDIV?")
                    ofst = self.qv(f"C{c}:OFST?")
                    n = self.qv(f"SANU? C{c}")
                    sp = max(1, int(math.ceil(n / max_points))) if n == n else 1
                    self.write(f"WFSU SP,{sp},NP,0,FP,0")
                    time.sleep(0.1)
                    block = self.read_block(f"C{c}:WF? DAT2")
                    codes = np.frombuffer(block, dtype=np.int8).astype(float)
                    if not len(codes):
                        raise RuntimeError("the scope sent no data")
                    if not sr == sr or sr <= 0:
                        raise RuntimeError("could not read the sample rate (SARA?)")
                    raw[c] = (np.arange(len(codes)) * sp / sr, codes * (vdiv / 25.0) - ofst)
                except Exception as e:
                    errors[c] = str(e)
            for c in chs:
                if c != "MATH" and c in raw:
                    out[c] = raw[c]
            if mathspec and "MATH" not in errors:
                op, a, b = mathspec
                try:
                    if a not in raw or (op != "FFT" and b not in raw):
                        raise RuntimeError("the source channel could not be read")
                    t, va = raw[a]
                    if op == "FFT":
                        n = len(va)
                        w = self.window(b, n)
                        spec = np.abs(np.fft.rfft((va - va.mean()) * w)) * 2.0 / w.sum()
                        vrms = np.maximum(spec / math.sqrt(2), 1e-12)
                        out["MATH"] = (np.fft.rfftfreq(n, t[1] - t[0]), 20 * np.log10(vrms))
                    else:
                        vb = raw[b][1]
                        m = min(len(va), len(vb))
                        out["MATH"] = (t[:m], va[:m] + vb[:m] if op == "+" else va[:m] - vb[:m])
                except Exception as e:
                    errors["MATH"] = str(e)
        finally:
            s.timeout = old_timeout
            if was_running:
                try:
                    self.write(f"TRMD {orig_mode if orig_mode in ('AUTO', 'NORM') else 'AUTO'}")
                except Exception:
                    pass
        return out, errors, info


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def open_all(rm, which):
    classes = {"psu": SPD3303X, "dmm": SDM3045X, "gen": SDG1032X, "scope": TDS202B}
    return {k: classes[k](rm, RESOURCES[k], k) for k in which}


def csv_writer(prefix, header):
    fn = f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}.csv"
    f = open(fn, "w", newline="")
    w = csv.writer(f)
    w.writerow(header)
    return fn, f, w


# ----------------------------------------------------------------------------
# Modes
# ----------------------------------------------------------------------------
def cmd_idn(args):
    rm = pyvisa.ResourceManager()
    print("VISA resources:", rm.list_resources())
    for name, addr in RESOURCES.items():
        try:
            inst = Instrument(rm, addr, name)
            print(f"{name:6s} OK   {inst.idn()}")
            inst.close()
        except Exception as e:
            print(f"{name:6s} FAIL {addr}  ({e})")


def cmd_scope_measure(args):
    """Print scope measurements for the chosen channels (once, or repeatedly with --loop)."""
    rm = pyvisa.ResourceManager()
    scope = TDS202B(rm, RESOURCES["scope"], "scope")
    types = ["PK2pk", "CRMs", "MEAN", "FREQuency", "PERIod"]
    try:
        while True:
            for ch in args.ch:
                vals = {t: scope.measure(ch, t) for t in types}
                print("CH%d | " % ch + " | ".join("%s=%.5g" % (k, v) for k, v in vals.items()))
            if args.loop <= 0:
                break
            time.sleep(args.loop)
    except KeyboardInterrupt:
        pass
    finally:
        scope.close()


def cmd_psu_sweep(args):
    """Sweep PSU voltage and log set V, measured V (PSU), measured V (DMM), current."""
    rm = pyvisa.ResourceManager()
    dev = open_all(rm, ["psu", "dmm"])
    psu, dmm = dev["psu"], dev["dmm"]
    fn, f, w = csv_writer("psu_sweep", ["set_V", "psu_V", "dmm_V", "psu_I_A"])
    n = int(round((args.stop - args.start) / args.step)) + 1
    try:
        psu.set_output(args.ch, args.start, args.ilimit)
        psu.output(args.ch, True)
        for i in range(n):
            v = args.start + i * args.step
            psu.set_output(args.ch, v, args.ilimit)
            time.sleep(args.settle)
            row = [v, psu.meas_v(args.ch), dmm.vdc(), psu.meas_i(args.ch)]
            w.writerow(row)
            print("set %.3f V | psu %.4f V | dmm %.5f V | %.4f A" % tuple(row))
    finally:
        psu.output(args.ch, False)
        f.close()
        for d in dev.values():
            d.close()
    print("Saved", fn)


def cmd_freq_sweep(args):
    """Log-spaced frequency sweep: gen -> DUT -> scope. Logs gain in dB, phase, DMM AC."""
    rm = pyvisa.ResourceManager()
    dev = open_all(rm, ["gen", "scope", "dmm"] if args.dmm else ["gen", "scope"])
    gen, scope = dev["gen"], dev["scope"]
    dmm = dev.get("dmm")
    header = ["freq_Hz", "ch1_Vpp", "ch2_Vpp", "gain_dB", "phase_deg"]
    if dmm:
        header.append("dmm_Vac")
    fn, f, w = csv_writer("freq_sweep", header)

    ratio = (args.stop / args.start) ** (1.0 / (args.points - 1))
    freqs = [args.start * ratio ** i for i in range(args.points)]

    try:
        gen.sine(1, freqs[0], args.amp)
        gen.output(1, True, hiz=True)
        scope.setup_channel(1, args.amp / 4)   # amp is Vpp -> 4 div-ish
        scope.setup_channel(2, args.amp / 4)
        scope.set_averaging(16)
        for fr in freqs:
            gen.sine(1, fr, args.amp)
            scope.set_timebase(_nice_timebase(fr))
            time.sleep(args.settle)
            vdiv1 = scope.autorange(1)
            vdiv2 = scope.autorange(2)
            time.sleep(args.settle)
            v1 = scope.measure(1, "PK2pk")
            v2 = scope.measure(2, "PK2pk")
            # PHAse is measured of the *source* relative to CH1 on TDS2000B
            ph = scope.measure(2, "PHAse")
            gain = 20 * math.log10(v2 / v1) if v1 and v2 and v1 > 0 and v2 > 0 else float("nan")
            row = [round(fr, 3), v1, v2, gain, ph]
            if dmm:
                row.append(dmm.vac())
            w.writerow(row)
            f.flush()
            print("%10.1f Hz | CH1 %.4f Vpp | CH2 %.4f Vpp | %7.2f dB | %7.1f deg" %
                  (fr, v1, v2, gain, ph))
    finally:
        gen.output(1, False)
        f.close()
        for d in dev.values():
            d.close()
    print("Saved", fn)


def _nice_timebase(freq, cycles=4):
    """Pick a TDS2000B timebase (1-2.5-5 steps) showing ~`cycles` cycles over 10 div."""
    target = cycles / freq / 10.0
    steps = []
    for exp in range(-9, 2):
        for m in (1, 2.5, 5):
            steps.append(m * 10 ** exp)
    for s in steps:
        if s >= target:
            return s
    return steps[-1]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("idn", help="query *IDN? on all instruments").set_defaults(fn=cmd_idn)

    s = sub.add_parser("scope-measure", help="read measurements from the scope")
    s.add_argument("--ch", type=int, nargs="+", default=[1, 2], choices=[1, 2])
    s.add_argument("--loop", type=float, default=0.0, help="repeat every N seconds (Ctrl+C to stop)")
    s.set_defaults(fn=cmd_scope_measure)

    s = sub.add_parser("psu-sweep", help="sweep PSU voltage, log with DMM")
    s.add_argument("--ch", type=int, default=1, choices=[1, 2])
    s.add_argument("--start", type=float, default=0.0)
    s.add_argument("--stop", type=float, default=5.0)
    s.add_argument("--step", type=float, default=0.5)
    s.add_argument("--ilimit", type=float, default=0.1, help="current limit in A")
    s.add_argument("--settle", type=float, default=0.5)
    s.set_defaults(fn=cmd_psu_sweep)

    s = sub.add_parser("freq-sweep", help="frequency response with gen + scope")
    s.add_argument("--start", type=float, default=100.0)
    s.add_argument("--stop", type=float, default=100e3)
    s.add_argument("--points", type=int, default=20)
    s.add_argument("--amp", type=float, default=1.0, help="generator amplitude Vpp")
    s.add_argument("--settle", type=float, default=0.8)
    s.add_argument("--dmm", action="store_true", help="also log DMM AC volts")
    s.set_defaults(fn=cmd_freq_sweep)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    sys.exit(main())