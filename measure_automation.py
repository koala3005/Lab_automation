#!/usr/bin/env python3
"""
Measurement automation for:
  - Siglent SPD3303X-E  (power supply)
  - Siglent SDM3045X    (6.5 digit DMM)
  - Siglent SDG1032X    (function / arbitrary waveform generator)
  - Tektronix TDS202B   (2-channel scope)  or  Siglent SDS1202X-E (2-channel scope)
    (open_scope() picks the right driver from *IDN?)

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

TIMEOUT_MS = 10000


def _steps(mults, lo, hi):
    """Timebase steps m * 10^e between lo and hi (inclusive)."""
    vals = (float(f"{m * 10.0 ** e:.3g}") for e in range(-9, 2) for m in mults)
    return sorted(v for v in vals if lo <= v <= hi)


def _src(ch):
    """Channel number -> CH1/CH2, or pass through "MATH"."""
    return ch if isinstance(ch, str) else f"CH{ch}"


class InstrumentError(RuntimeError):
    pass


class Instrument:
    def __init__(self, rm, addr, name, inst=None):
        self.name = name
        self.inst = inst if inst is not None else rm.open_resource(addr)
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
    kind = "tek"
    hdivs = 10
    VDIV_STEPS = [0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50]
    TDIV_STEPS = _steps((1, 2.5, 5), 5e-9, 50)

    def __init__(self, rm, addr, name, inst=None):
        super().__init__(rm, addr, name, inst)
        self._slot_cfg = {}     # slot number -> (channel, type) currently programmed
        self._slots_ok = True   # falls back to slow immediate measurements if slots fail

    def setup_slot(self, n, ch, mtype):
        """Program measurement slot n (1-5) once; reading it later is a single query."""
        self.write(f"MEASUrement:MEAS{n}:SOUrce {_src(ch)}")
        self.write(f"MEASUrement:MEAS{n}:TYPe {mtype}")
        self._slot_cfg[n] = (ch, mtype)

    def slot_value(self, n, ch, mtype, settle=0.3):
        """Fast measurement: one query per value (slot is re-programmed only when it changes)."""
        if not self._slots_ok:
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

    def timebase_for(self, freq, cycles=4):
        """Timebase (s/div) that shows about `cycles` periods of `freq` on the screen."""
        return _nice_timebase(freq, cycles, self.TDIV_STEPS, self.hdivs)

    def show_channels(self, *chs):
        for c in chs:
            self.write(f"SELect:CH{c} ON")

    def apply_setup(self, chvals, tdiv):
        """chvals = {ch: (volts_per_div, 'DC'|'AC'|'GND')}, tdiv in s/div."""
        for c, (v, coup) in chvals.items():
            self.write(f"CH{c}:COUPling {coup}")
            time.sleep(0.1)
            self.write(f"CH{c}:SCAle {v:g}")
            time.sleep(0.1)
        self.set_timebase(tdiv)
        time.sleep(0.2)

    def read_setup(self):
        """-> {'v1','c1','v2','c2','t'} for whatever the scope answers."""
        res = {}
        old = self.inst.timeout
        self.inst.timeout = 1500
        try:
            for c in (1, 2):
                for key, cmd, conv in ((f"v{c}", f"CH{c}:SCAle?", float), (f"c{c}", f"CH{c}:COUPling?", str)):
                    try:
                        res[key] = conv(self.query(cmd))
                    except Exception:
                        pass
                    time.sleep(0.05)
            try:
                res["t"] = float(self.query("HORizontal:MAIn:SCAle?"))
            except Exception:
                pass
        finally:
            self.inst.timeout = old
        return res

    def set_averaging(self, n=16):
        self.write("ACQuire:MODe AVErage")
        self.write(f"ACQuire:NUMAVg {n}")

    def setup_trigger(self, ch=1):
        """Edge trigger, rising, auto mode, on one channel (errors ignored: older firmware)."""
        for cmd in (f"TRIGger:MAIn:EDGE:SOUrce {_src(ch)}", "TRIGger:MAIn:EDGE:SLOpe RISe",
                    "TRIGger:MAIn:MODe AUTO"):
            try:
                self.write(cmd)
            except pyvisa.errors.VisaIOError:
                pass

    def trigger_50(self):
        """Put the trigger level at 50 % of the signal (call after the V/div has changed)."""
        try:
            self.write("TRIGger:MAIn SETLevel")
        except pyvisa.errors.VisaIOError:
            pass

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
# Siglent SDS1202X-E (SDS1000X-E family; classic "C1:VDIV" style SCPI)
# ----------------------------------------------------------------------------
_SI_PREFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "\u00b5": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3,
              "M": 1e6, "G": 1e9}
_NUM_RE = re.compile(r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([A-Za-z\u00b5/%]*)")


def parse_value(text):
    """Number out of a Siglent reply: 'C1:VDIV 5.00E-01V', 'SARA 1.00GSa/s', 'SANU 14kpts',
    'C1:PAVA PKPK,1.02E+00V'. NaN if there is no number (the scope answers '****' when invalid)."""
    body = text.strip()
    if " " in body:
        body = body.split(None, 1)[1]          # drop the header word
    if "," in body:
        body = body.split(",")[-1]             # 'PKPK,1.02E+00V' -> '1.02E+00V'
    m = _NUM_RE.match(body.strip())
    if not m:
        return float("nan")
    val, unit = float(m.group(1)), m.group(2)
    if len(unit) > 1 and unit[0] in _SI_PREFIX and not unit.lower().startswith("pts"):
        val *= _SI_PREFIX[unit[0]]
    return val


class SDS1202XE(Instrument):
    kind = "siglent"
    hdivs = 14
    VDIV_STEPS = [0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10]   # x probe attenuation
    TDIV_STEPS = _steps((1, 2, 5), 1e-9, 50)
    # Tektronix-style names used by the GUI -> Siglent PAVA? parameter names
    _MEAS = {"PK2pk": "PKPK", "CRMs": "CRMS", "MEAN": "MEAN", "FREQuency": "FREQ", "PERIod": "PER",
             "MAXImum": "MAX", "MINImum": "MIN", "RMS": "RMS", "AMPlitude": "AMPL"}
    _CPL = {"AC": "A1M", "DC": "D1M", "GND": "GND"}
    _CPL_BACK = {"A1M": "AC", "A50": "AC", "D1M": "DC", "D50": "DC", "GND": "GND"}

    # ---- small helpers
    def num(self, cmd):
        return parse_value(self.query(cmd))

    def text(self, cmd):
        """Reply without its header word: 'C1:CPL D1M' -> 'D1M'."""
        resp = self.query(cmd)
        parts = resp.split(None, 1)
        return parts[1].strip() if len(parts) > 1 else resp.strip()

    # ---- measurement "slots" (no slots on this scope: every value is one PAVA? query)
    def setup_slot(self, n, ch, mtype):
        pass

    def slot_value(self, n, ch, mtype, settle=0.3):
        return self.measure(ch, mtype)

    def measure(self, ch, mtype):
        """mtype: the Tektronix names (PK2pk, CRMs, MEAN, FREQuency, PERIod, MAXImum, MINImum, PHAse)."""
        if mtype.upper().startswith("PHA"):
            # phase of CH2 relative to CH1 (sign convention follows the scope's own PHA measurement)
            src = "C1-C2" if ch == 2 else "C2-C1"
            return parse_value(self.query(f"{src}:MEAD? PHA"))
        if not isinstance(ch, int):
            return float("nan")                 # no PAVA? on the math trace
        item = self._MEAS.get(mtype, mtype.upper())
        return parse_value(self.query(f"C{ch}:PAVA? {item}"))

    # ---- setup
    def setup_channel(self, ch, vdiv, coupling="AC"):
        self.write(f"C{ch}:TRA ON")
        self.write(f"C{ch}:CPL {self._CPL.get(coupling.upper(), coupling)}")
        self.write(f"C{ch}:VDIV {vdiv:.3E}V")
        self.write(f"C{ch}:OFST 0V")

    def show_channels(self, *chs):
        for c in chs:
            self.write(f"C{c}:TRA ON")

    def set_timebase(self, sec_per_div):
        self.write(f"TDIV {sec_per_div:.3E}S")

    def timebase_for(self, freq, cycles=4):
        return _nice_timebase(freq, cycles, self.TDIV_STEPS, self.hdivs)

    def set_averaging(self, n=16):
        self.write(f"ACQW AVERAGE,{n}")

    def setup_trigger(self, ch=1):
        self.write(f"TRSE EDGE,SR,C{ch},HT,OFF")
        self.write(f"C{ch}:TRSL POS")
        self.write("TRMD AUTO")

    def trigger_50(self):
        self.write("SET50")

    def apply_setup(self, chvals, tdiv):
        for c, (v, coup) in chvals.items():
            self.write(f"C{c}:CPL {self._CPL.get(coup.upper(), coup)}")
            time.sleep(0.1)
            self.write(f"C{c}:VDIV {v:.3E}V")
            time.sleep(0.1)
        self.set_timebase(tdiv)
        time.sleep(0.2)

    def read_setup(self):
        res = {}
        old = self.inst.timeout
        self.inst.timeout = 1500
        try:
            for c in (1, 2):
                try:
                    res[f"v{c}"] = self.num(f"C{c}:VDIV?")
                except Exception:
                    pass
                try:
                    cp = self._CPL_BACK.get(self.text(f"C{c}:CPL?").upper())
                    if cp:
                        res[f"c{c}"] = cp
                except Exception:
                    pass
            try:
                res["t"] = self.num("TDIV?")
            except Exception:
                pass
        finally:
            self.inst.timeout = old
        return res

    def attenuation(self, ch):
        try:
            a = self.num(f"C{ch}:ATTN?")
            return a if a == a and a > 0 else 1.0
        except InstrumentError:
            return 1.0

    def autorange(self, ch, steps=None, settle=0.4, slot=None):
        """Step V/div until the signal fills 2-6.5 divisions (same logic as the Tektronix driver)."""
        att = self.attenuation(ch)
        steps = steps or [v * att for v in self.VDIV_STEPS]
        cur = self.num(f"C{ch}:VDIV?")
        idx = min(range(len(steps)), key=lambda i: abs(steps[i] - cur))
        for _ in range(8):
            self.write(f"C{ch}:VDIV {steps[idx]:.3E}V")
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

    # ---- waveform transfer
    def _wf(self, ch):
        """Raw signed bytes of C<ch>:WF? DAT2 (binary block; no terminator character is assumed)."""
        import numpy as np
        s = self.inst
        old_term = s.read_termination
        s.read_termination = None
        try:
            s.write(f"C{ch}:WF? DAT2")
            try:
                buf = s.read_raw()
                i = buf.index(b"#")
                nd = int(buf[i + 1:i + 2])
                n = int(buf[i + 2:i + 2 + nd])
                start = i + 2 + nd
                while len(buf) < start + n:
                    buf += s.read_raw()
            except pyvisa.errors.VisaIOError as e:
                raise RuntimeError(f"no binary data after 'C{ch}:WF? DAT2' ({e.abbreviation})")
            except ValueError:
                raise RuntimeError(f"unexpected reply to 'C{ch}:WF? DAT2' (not a binary block)")
            return np.frombuffer(buf[start:start + n], dtype=np.int8)
        finally:
            s.read_termination = old_term

    def _info(self):
        info = {}

        def q(key, fn):
            try:
                info[key] = fn()
            except Exception:
                pass

        for c in (1, 2):
            q(f"vdiv{c}", lambda c=c: self.num(f"C{c}:VDIV?"))
            q(f"coup{c}", lambda c=c: self._CPL_BACK.get(self.text(f"C{c}:CPL?").upper(), "?"))
            q(f"probe{c}", lambda c=c: self.num(f"C{c}:ATTN?"))
            q(f"on{c}", lambda c=c: self.text(f"C{c}:TRA?").upper())
        q("tdiv", lambda: self.num("TDIV?"))
        q("hpos", lambda: self.num("TRDL?"))
        q("acq", lambda: self.text("ACQW?"))
        try:
            parts = self.text("TRSE?").split(",")
            src = parts[parts.index("SR") + 1]
            info["trig_src"] = "CH" + src[1:] if re.fullmatch(r"C\d", src) else src
            if re.fullmatch(r"C\d", src):
                q("trig_slope", lambda: self.text(f"{src}:TRSL?"))
                q("trig_level", lambda: self.num(f"{src}:TRLV?"))
        except Exception:
            pass
        return info

    def read_waveforms(self, chs, want_info=True, max_points=70000):
        """Freeze the acquisition, read the channels in `chs` (1, 2) and let it run again.

        Returns (data, errors, info): data[ch] = (t_seconds_from_first_point, volts).
        All channels come from the same frozen acquisition, so phase between them is valid."""
        import numpy as np
        s = self.inst
        out, errors, info = {}, {}, {}
        old_timeout = s.timeout
        prior = None
        try:
            s.timeout = 3000
            if want_info:
                info = self._info()
            s.timeout = 10000
            try:
                prior = self.text("TRMD?").upper()
            except InstrumentError:
                prior = None
            self.write("TRMD STOP")
            time.sleep(0.1)
            tdiv = self.num("TDIV?")
            sara = self.num("SARA?")
            if not (sara > 0):
                raise RuntimeError("could not read the sample rate (SARA?)")
            try:
                npts = self.num(f"SANU? C{chs[0]}")
            except InstrumentError:
                npts = float("nan")
            sp = max(1, int(math.ceil(npts / max_points))) if npts == npts else 1
            self.write(f"WFSU SP,{sp},NP,0,FP,0")
            dt = sp / sara
            for ch in chs:
                try:
                    if self.text(f"C{ch}:TRA?").upper() == "OFF":
                        raise RuntimeError(f"CH{ch} is switched off on the scope")
                    vdiv = self.num(f"C{ch}:VDIV?")
                    ofst = self.num(f"C{ch}:OFST?")
                    raw = self._wf(ch)
                    v = raw.astype(float) * (vdiv / 25.0) - ofst
                    out[ch] = (np.arange(len(v)) * dt, v)
                except Exception as e:
                    errors[ch] = str(e)
        except Exception as e:
            for ch in chs:
                errors.setdefault(ch, str(e))
        finally:
            s.timeout = old_timeout
            restore = prior if prior in ("AUTO", "NORM", "SINGLE") else ("AUTO" if prior is None else None)
            if restore:
                try:
                    self.write(f"TRMD {restore}")
                except Exception:
                    pass
        return out, errors, info


def open_scope(rm, addr, name="scope"):
    """Open the scope at `addr` and return the matching driver (Siglent SDS... or Tektronix TDS...)."""
    inst = rm.open_resource(addr)
    inst.timeout = TIMEOUT_MS
    inst.write_termination = "\n"
    inst.read_termination = "\n"
    try:
        idn = inst.query("*IDN?").strip().upper()
    except pyvisa.errors.VisaIOError as e:
        inst.close()
        raise InstrumentError(f"{name}: no answer to '*IDN?' ({e.abbreviation})") from e
    cls = SDS1202XE if ("SDS" in idn or "SIGLENT" in idn) else TDS202B
    return cls(rm, addr, name, inst=inst)


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
def open_all(rm, which):
    classes = {"psu": SPD3303X, "dmm": SDM3045X, "gen": SDG1032X, "scope": open_scope}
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
    scope = open_scope(rm, RESOURCES["scope"], "scope")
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
            scope.set_timebase(scope.timebase_for(fr))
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


def _nice_timebase(freq, cycles=4, steps=None, hdivs=10):
    """Pick the first timebase step that shows at least `cycles` cycles over `hdivs` divisions."""
    target = cycles / freq / hdivs
    if steps is None:
        steps = [m * 10 ** exp for exp in range(-9, 2) for m in (1, 2.5, 5)]
    for st in steps:
        if st >= target:
            return st
    return steps[-1]


def settle_time(freq, base=0.3, n_avg=16, margin=1.5, scope=None):
    """Seconds to wait after changing frequency / V/div / timebase before reading.

    With averaging on, the scope needs n_avg complete traces; one trace takes hdivs divisions of
    the timebase the scope would use for `freq` (10 div on the TDS, 14 div on the SDS).
    `base` covers generator + DUT + comms."""
    if scope is not None:
        screen = scope.hdivs * scope.timebase_for(freq)
    else:
        screen = 10 * _nice_timebase(freq)
    return base + margin * (n_avg + 2) * screen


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