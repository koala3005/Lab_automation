#!/usr/bin/env python3
"""
Instrument model detection and capability lists for the bench GUI.

Pure Python (no GUI, no VISA import), so it can be tested without hardware.

* parse_idn()        splits the *IDN? reply into make / model / serial / firmware
* identify()         picks the profile (function list) that fits a model
* default_profile()  the profile used before an instrument is connected
* dmm_commands()     builds the SCPI commands that configure the DMM for one function
* run_caps()         checks on the real instrument which functions it accepts (via *ESR?)

The command syntax in the DMM, scope and generator profiles comes from the manufacturers'
programming manuals (SDM3045X programming guide, TDS200/1000/2000/TPS2000 programmer manual,
SDG programming guide). Anything marked soft=True is from memory and is only reported as
"unverified" when it does not answer, never as "not supported".
"""
import re
import time

ERR_BITS = ((0x20, "command error"), (0x10, "execution error"),
            (0x08, "device-dependent error"), (0x04, "query error"))


def parse_idn(idn):
    parts = [p.strip() for p in str(idn).split(",")]
    return {"idn": str(idn).strip(), "make": parts[0] if parts else "",
            "model": parts[1] if len(parts) > 1 else "", "serial": parts[2] if len(parts) > 2 else "",
            "firmware": ",".join(parts[3:]) if len(parts) > 3 else ""}


def guess_kind(idn):
    """'dmm' / 'psu' / 'gen' / 'scope' from the model name, or None."""
    m = parse_idn(idn)["model"].upper().replace(" ", "")
    if re.match(r"^(SDM|DMM|34\d\d\d|DM\d)", m):
        return "dmm"
    if re.match(r"^(SPD|SPS)", m):
        return "psu"
    if re.match(r"^SDG", m):
        return "gen"
    if re.match(r"^(TDS|TBS|DPO|MSO|SDS|MDO)", m):
        return "scope"
    return None


def _t(kind, cmd, restore_q=None, restore_fmt=None, pause=0.15):
    return {"kind": kind, "cmd": cmd, "restore_q": restore_q, "restore_fmt": restore_fmt, "pause": pause}


def _cap(cid, group, label, gui, tests=(), soft=False, note=""):
    return {"id": cid, "group": group, "label": label, "gui": gui, "tests": list(tests),
            "soft": soft, "note": note}


# ============================================================================== DMM (Siglent SDM)
V_RANGES = [("600 mV", 0.6), ("6 V", 6.0), ("60 V", 60.0), ("600 V", 600.0)]
R_RANGES = [("600 Ω", 600.0), ("6 kΩ", 6e3), ("60 kΩ", 60e3), ("600 kΩ", 600e3), ("6 MΩ", 6e6),
            ("60 MΩ", 60e6), ("100 MΩ", 100e6)]

DMM_FUNCS_SDM3045X = [
    dict(key="VDC", label="DC voltage", path="VOLTage:DC", unit="V", nplc=True, imp=True, null=True,
         ranges=V_RANGES + [("1000 V", 1000.0)]),
    dict(key="VAC", label="AC voltage", path="VOLTage:AC", unit="V", null=True,
         ranges=V_RANGES + [("750 V", 750.0)]),
    dict(key="IDC", label="DC current", path="CURRent:DC", unit="A", nplc=True, null=True,
         ranges=[("600 µA", 600e-6), ("6 mA", 6e-3), ("60 mA", 60e-3), ("600 mA", 0.6), ("6 A", 6.0), ("10 A", 10.0)]),
    dict(key="IAC", label="AC current", path="CURRent:AC", unit="A", null=True,
         ranges=[("60 mA", 60e-3), ("600 mA", 0.6), ("6 A", 6.0), ("10 A", 10.0)]),
    dict(key="R2W", label="Resistance 2-wire", path="RESistance", unit="Ω", nplc=True, null=True, ranges=R_RANGES),
    dict(key="R4W", label="Resistance 4-wire", path="FRESistance", unit="Ω", nplc=True, null=True, ranges=R_RANGES),
    dict(key="CAP", label="Capacitance", path="CAPacitance", unit="F",
         ranges=[("2 nF", 2e-9), ("20 nF", 20e-9), ("200 nF", 200e-9), ("2 µF", 2e-6), ("20 µF", 20e-6),
                 ("200 µF", 200e-6), ("10000 µF", 10e-3)]),
    dict(key="FREQ", label="Frequency", path="FREQuency", unit="Hz", null=True, inrange=True,
         ranges=V_RANGES + [("750 V", 750.0)]),
    dict(key="PER", label="Period", path="PERiod", unit="s", null=True, inrange=True,
         ranges=V_RANGES + [("750 V", 750.0)]),
    dict(key="CONT", label="Continuity", path="CONTinuity", unit="Ω"),
    dict(key="DIODE", label="Diode", path="DIODe", unit="V"),
    dict(key="TEMP_RTD", label="Temperature (RTD PT100)", path="TEMPerature", unit="°C", null=True,
         temp="RTD", sensors=[("PT100", "PT100")]),
    dict(key="TEMP_TC", label="Temperature (thermocouple)", path="TEMPerature", unit="°C", null=True,
         temp="THER", sensors=[(f"Type {c}", f"{c}ITS90") for c in "BEJKNRST"]),
]

# generic fallback for other DMMs: the common SCPI functions, auto-range only
DMM_FUNCS_GENERIC = [
    dict(key=f["key"], label=f["label"], path=f["path"], unit=f["unit"], null=False)
    for f in DMM_FUNCS_SDM3045X if f["key"] in ("VDC", "VAC", "IDC", "IAC", "R2W", "R4W", "CAP", "FREQ", "PER",
                                                "CONT", "DIODE")]

NPLC_CHOICES = [("Fast (0.3 PLC)", 0.3), ("Medium (1 PLC)", 1.0), ("Slow (10 PLC)", 10.0)]
IMP_CHOICES = [("10 MΩ", "10M"), (">10 GΩ", "10G")]
TEMP_UNITS = [("°C", "C"), ("°F", "F"), ("K", "K")]


def dmm_commands(func, rng_label="Auto", nplc=None, imp=None, null=False, sensor=None, tunit=None):
    """SCPI commands that configure the DMM for `func` (an entry of the profile's function list)."""
    path = func["path"]
    ranges = dict(func.get("ranges", []))
    cmds = []
    if func.get("temp"):
        typ = dict(func["sensors"]).get(sensor) or func["sensors"][0][1]
        cmds.append(f"CONFigure:TEMPerature {func['temp']},{typ}")
        if tunit:
            cmds.append(f"UNIT:TEMPerature {dict(TEMP_UNITS).get(tunit, 'C')}")
    elif func.get("ranges") and not func.get("inrange"):
        r = ranges.get(rng_label)
        cmds.append(f"CONFigure:{path} {'AUTO' if r is None else format(r, 'g')}")
    else:
        cmds.append(f"CONFigure:{path}")
    if func.get("inrange"):
        r = ranges.get(rng_label)
        if r is None:
            cmds.append(f"SENSe:{path}:VOLTage:RANGe:AUTO ON")
        else:
            cmds.append(f"SENSe:{path}:VOLTage:RANGe {format(r, 'g')}")
    if func.get("nplc") and nplc is not None:
        cmds.append(f"SENSe:{path}:NPLC {nplc:g}")
    if func.get("imp") and imp and rng_label in ("600 mV", "6 V"):
        cmds.append(f"SENSe:{path}:IMPedance {imp}")
    if func.get("null"):
        cmds.append(f"SENSe:{path}:NULL:STATe {'ON' if null else 'OFF'}")
    return cmds


def _dmm_profile(info, matched, title, funcs):
    caps = [_cap(f"fn:{f['key']}", "Measurement functions", f["label"], "Multimeter tab",
                 [_t("w", dmm_commands(f, sensor=(f.get("sensors") or [(None, None)])[0][0])[0])])
            for f in funcs]
    q = lambda c: [_t("q", c)]   # noqa: E731
    caps += [
        _cap("speed", "Settings", "Speed / NPLC (0.3, 1, 10)", "Multimeter tab", q("SENSe:VOLTage:DC:NPLC?")),
        _cap("imp", "Settings", "DC voltage input impedance (10 MΩ / >10 GΩ)", "Multimeter tab",
             q("SENSe:VOLTage:DC:IMPedance?")),
        _cap("null", "Settings", "Relative (null) measurement", "Multimeter tab", q("SENSe:VOLTage:DC:NULL:STATe?")),
        _cap("tunit", "Settings", "Temperature unit (°C / °F / K)", "Multimeter tab", q("UNIT:TEMPerature?")),
        _cap("stats", "Math", "Statistics min / max / average", "Multimeter tab (software); instrument's own "
             "statistics via Console", q("CALCulate:AVERage:STATe?")),
        _cap("db", "Math", "dB / dBm scaling", "Console only", q("CALCulate:SCALe:STATe?")),
        _cap("limit", "Math", "Limits (pass / fail)", "Console only", q("CALCulate:LIMit:STATe?")),
        _cap("hist", "Math", "Histogram", "Console only", q("CALCulate:TRANsform:HISTogram:STATe?")),
        _cap("trig", "Trigger", "Trigger source / delay / count", "Console only", q("TRIGger:SOURce?")),
        _cap("samples", "Trigger", "Samples per trigger (1 to 10000)", "Console only", q("SAMPle:COUNt?")),
        _cap("contthr", "Settings", "Continuity threshold", "Console only",
             q("SENSe:CONTinuity:THReshold:VALue?")),
        _cap("beep", "Settings", "Beeper on / off", "Console only", q("SYSTem:BEEPer:STATe?")),
    ]
    return {"id": "dmm", "kind": "dmm", "matched": matched, "title": title, "funcs": funcs, "caps": caps,
            "notes": ["Verification switches the DMM through its functions; the last one stays selected."],
            **info}


# ============================================================================== scope (Tektronix TDS)
SCOPE_MEAS_ALL = [
    ("PK2pk", "Vpp", "V"), ("CRMs", "RMS", "V"), ("MEAN", "Mean", "V"), ("FREQuency", "Frequency", "Hz"),
    ("PERIod", "Period", "s"), ("MAXImum", "Max", "V"), ("MINImum", "Min", "V"), ("RISe", "Rise time", "s"),
    ("FALL", "Fall time", "s"), ("PWIdth", "+Width", "s"), ("NWIdth", "−Width", "s"), ("PHAse", "Phase", "°"),
]
SCOPE_TRIGGER_TYPES = [("EDGE", "Edge"), ("PULse", "Pulse width"), ("VIDeo", "Video")]
SCOPE_ACQ_MODES = [("SAMple", "Sample"), ("PEAKdetect", "Peak detect"), ("AVErage", "Average")]
SCOPE_MATH_OPS_2CH = ["CH1+CH2", "CH1-CH2", "CH2-CH1"]
SCOPE_MATH_OPS_4CH = SCOPE_MATH_OPS_2CH + ["CH3+CH4", "CH3-CH4", "CH4-CH3"]


def _scope_profile(info, matched, title, channels, bandwidth=None):
    ops = SCOPE_MATH_OPS_4CH if channels == 4 else SCOPE_MATH_OPS_2CH
    q = lambda c: [_t("q", c)]   # noqa: E731
    caps = []
    for scpi, label, unit in SCOPE_MEAS_ALL:
        caps.append(_cap(f"meas:{scpi}", "Measurements", label, "Scope ▸ Measure",
                         [_t("w", f"MEASUrement:IMMed:TYPe {scpi}", "MEASUrement:IMMed:TYPe?",
                             "MEASUrement:IMMed:TYPe {}")]))
    caps.append(_cap("slots", "Measurements", "5 simultaneous measurement slots", "Scope ▸ Measure",
                     q("MEASUrement:MEAS1:TYPe?")))
    for scpi, label in SCOPE_TRIGGER_TYPES:
        caps.append(_cap(f"trigtype:{scpi}", "Trigger", f"{label} trigger",
                         "Scope ▸ Trigger" if scpi != "VIDeo" else "Console only",
                         [_t("w", f"TRIGger:MAIn:TYPe {scpi}", "TRIGger:MAIn:TYPe?", "TRIGger:MAIn:TYPe {}")]))
    caps += [
        _cap("trig:edge", "Trigger", "Source / slope / coupling / level / mode / holdoff", "Scope ▸ Trigger",
             q("TRIGger:MAIn:EDGE:SOUrce?")),
        _cap("trig:force", "Trigger", "Force trigger, set level to 50 %", "Scope ▸ Trigger"),
    ]
    for scpi, label in SCOPE_ACQ_MODES:
        caps.append(_cap(f"acq:{scpi}", "Acquire", f"{label} acquisition", "Scope ▸ Acquire",
                         [_t("w", f"ACQuire:MODe {scpi}", "ACQuire:MODe?", "ACQuire:MODe {}")]))
    caps += [
        _cap("acq:avg", "Acquire", "Average count (4, 16, 64, 128)", "Scope ▸ Acquire", q("ACQuire:NUMAVg?")),
        _cap("acq:run", "Acquire", "Run / Stop / Single", "Scope ▸ Acquire", q("ACQuire:STOPAfter?")),
        _cap("autoset", "Acquire", "Autoset", "Scope ▸ Acquire"),
        _cap("probe", "Vertical", "Probe attenuation", "Scope ▸ Setup", q("CH1:PROBe?")),
        _cap("invert", "Vertical", "Invert", "Scope ▸ Setup", q("CH1:INVert?")),
        _cap("bwl", "Vertical", "Bandwidth limit", "Scope ▸ Setup", q("CH1:BANdwidth?")),
        _cap("vpos", "Vertical", "Vertical position", "Scope ▸ Setup", q("CH1:POSition?")),
        _cap("hpos", "Horizontal", "Horizontal position", "Scope ▸ Setup", q("HORizontal:MAIn:POSition?")),
        _cap("hview", "Horizontal", "Window / zone zoom", "Console only", q("HORizontal:VIEW?")),
        _cap("persist", "Display", "Persistence", "Scope ▸ Acquire", q("DISplay:PERSistence?")),
        _cap("style", "Display", "Dots / vectors", "Scope ▸ Acquire", q("DISplay:STYle?")),
        _cap("xy", "Display", "XY / YT format", "Scope ▸ Acquire", q("DISplay:FORMat?")),
    ]
    for op in ops:
        caps.append(_cap(f"math:{op}", "Math", op, "Scope ▸ Math / FFT",
                         [_t("w", f'MATH:DEFINE "{op}"', "MATH:DEFINE?", "MATH:DEFINE {}")]))
    caps += [
        _cap("math:FFT", "Math", "FFT (Hanning / Flattop / Rectangular) with zoom", "Scope ▸ Math / FFT",
             [_t("w", 'MATH:DEFINE "FFT (CH1, HANNING)"', "MATH:DEFINE?", "MATH:DEFINE {}")]),
        _cap("curs", "Cursors", "Scope's own cursors (the GUI uses software cursors)", "Cursors tab (software); "
             "hardware cursors via Console", q("CURSor:FUNCtion?")),
        _cap("wave", "Data", "Waveform transfer (2500 points)", "Scope ▸ Capture", q("DATa:ENCdg?")),
        _cap("hardcopy", "Data", "Hardcopy / screenshot output", "Console only", q("HARDCopy:FORMat?")),
    ]
    trig_src = [f"CH{i}" for i in range(1, channels + 1)] + (["EXT", "EXT5"] if channels == 2 else []) + ["LINE"]
    return {"id": "scope", "kind": "scope", "flavor": "tds", "matched": matched, "title": title,
            "channels": channels, "bandwidth": bandwidth, "meas": [m[0] for m in SCOPE_MEAS_ALL], "math_ops": ops,
            "trig_sources": trig_src, "caps": caps,
            "notes": ["The GUI controls CH1 and CH2" + (" (CH3 / CH4: use the Console)." if channels == 4 else "."),
                      "Verification briefly changes measurement / trigger type, acquire mode and math, then "
                      "restores them."],
            **info}



SDS_MEAS_SUPPORTED = ["PK2pk", "CRMs", "MEAN", "FREQuency", "PERIod", "MAXImum", "MINImum", "RISe", "FALL",
                      "PWIdth", "NWIdth"]
SDS_MEAS_NAME = {"PK2pk": "PKPK", "CRMs": "CRMS", "MEAN": "MEAN", "FREQuency": "FREQ", "PERIod": "PER",
                 "MAXImum": "MAX", "MINImum": "MIN", "RISe": "RISE", "FALL": "FALL", "PWIdth": "PWID",
                 "NWIdth": "NWID"}
SDS_ACQ_MODES = [("SAMple", "Sample", "SAMPLING"), ("PEAKdetect", "Peak detect", "PEAK_DETECT"),
                 ("AVErage", "Average", "AVERAGE")]
SDS_WINDOWS = ["Hanning", "Hamming", "Blackman", "Flattop", "Rectangular"]


def _sds_profile(info, matched, title, channels):
    q = lambda c: [_t("q", c)]   # noqa: E731
    caps = []
    for scpi in SDS_MEAS_SUPPORTED:
        label = next(l for sc, l, _ in SCOPE_MEAS_ALL if sc == scpi)
        caps.append(_cap(f"meas:{scpi}", "Measurements", label, "Scope ▸ Measure",
                         q(f"C1:PAVA? {SDS_MEAS_NAME[scpi]}")))
    caps.append(_cap("meas:PHAse", "Measurements", "Phase between two channels (not on this series)",
                     "Not available"))
    caps += [
        _cap("trigtype:EDGE", "Trigger", "Edge trigger", "Scope ▸ Trigger", q("TRSE?")),
        _cap("trig:edge", "Trigger", "Source / slope / coupling / level / mode / holdoff", "Scope ▸ Trigger",
             q("TRMD?")),
        _cap("trig:force", "Trigger", "Force trigger, set level to 50 %", "Scope ▸ Trigger"),
        _cap("trig:other", "Trigger", "Pulse width, slew, interval, runt, video… triggers", "Console only"),
    ]
    for scpi, label, _ in SDS_ACQ_MODES:
        caps.append(_cap(f"acq:{scpi}", "Acquire", f"{label} acquisition", "Scope ▸ Acquire", q("ACQW?")))
    caps += [
        _cap("acq:avg", "Acquire", "Average count", "Scope ▸ Acquire", q("AVGA?")),
        _cap("acq:run", "Acquire", "Run / Stop / Single", "Scope ▸ Acquire", q("SAST?")),
        _cap("autoset", "Acquire", "Autoset", "Scope ▸ Acquire"),
        _cap("probe", "Vertical", "Probe attenuation", "Scope ▸ Setup", q("C1:ATTN?")),
        _cap("invert", "Vertical", "Invert", "Scope ▸ Setup", q("C1:INVS?")),
        _cap("bwl", "Vertical", "Bandwidth limit (20 MHz)", "Scope ▸ Setup", q("BWL?")),
        _cap("vpos", "Vertical", "Vertical position (offset)", "Scope ▸ Setup", q("C1:OFST?")),
        _cap("hpos", "Horizontal", "Horizontal position (trigger delay)", "Scope ▸ Setup", q("TRDL?")),
        _cap("persist", "Display", "Persistence, dots / vectors, XY", "Console only"),
        _cap("memsize", "Acquire", "Memory depth", "Console only", q("MSIZ?"), soft=True),
    ]
    for op in ("CH1+CH2", "CH1-CH2", "CH2-CH1"):
        caps.append(_cap(f"math:{op}", "Math", f"{op} (computed in the PC)", "Scope ▸ Math / FFT"))
    caps += [
        _cap("math:FFT", "Math", "FFT, 5 windows (computed in the PC from the captured data)",
             "Scope ▸ Math / FFT"),
        _cap("curs", "Cursors", "Scope's own cursors (the GUI uses software cursors)", "Cursors tab (software); "
             "hardware cursors via Console", q("CRMS?")),
        _cap("wave", "Data", "Waveform transfer (up to ~70 000 points, thinned if the memory is deeper)",
             "Scope ▸ Capture", q("SARA?")),
        _cap("hardcopy", "Data", "Screen dump", "Console only"),
    ]
    return {"id": "scope", "kind": "scope", "flavor": "sds", "matched": matched, "title": title,
            "channels": channels, "bandwidth": None, "meas": list(SDS_MEAS_SUPPORTED),
            "math_ops": SCOPE_MATH_OPS_2CH, "trig_sources": [f"CH{i}" for i in range(1, min(channels, 2) + 1)] +
            ["EXT", "EXT5", "LINE"], "windows": SDS_WINDOWS, "caps": caps,
            "notes": ["Siglent scope: uses Siglent's classic command set. Math and FFT are computed in the PC.",
                      "The GUI controls CH1 and CH2" + (" (CH3 / CH4: use the Console)." if channels == 4 else "."),
                      "Verification only asks questions (it never changes a setting).",
                      "Only edge triggers are in the GUI; other trigger types and persistence: use the Console."],
            **info}

# ============================================================================== power supply (Siglent SPD)
def _psu_profile(info, matched, title):
    q = lambda c: [_t("q", c)]   # noqa: E731
    caps = [
        _cap("set", "Outputs", "CH1 / CH2 voltage and current limit", "Power supply tab", q("CH1:VOLTage?"), soft=True),
        _cap("meas", "Outputs", "Measured voltage / current / power", "Power supply tab", q("MEASure:VOLTage? CH1"),
             soft=True),
        _cap("onoff", "Outputs", "Output on / off per channel", "Power supply tab"),
        _cap("ch3", "Outputs", "CH3 output on / off (2.5 / 3.3 / 5 V switch on the front panel)",
             "Power supply tab"),
        _cap("track", "Modes", "Independent / series / parallel tracking", "Power supply tab"),
        _cap("status", "Status", "System status (CC / CV, mode)", "Console only", q("SYSTem:STATus?"), soft=True),
        _cap("version", "Status", "System version", "Console only", q("SYSTem:VERSion?"), soft=True),
        _cap("timer", "Modes", "Timer sequences", "Console only"),
    ]
    return {"id": "psu", "kind": "psu", "matched": matched, "title": title, "caps": caps,
            "notes": ["Verification only asks questions (it never changes an output)."], **info}


# ============================================================================== generator (Siglent SDG)
GEN_WAVES = ["SINE", "SQUARE", "RAMP", "PULSE", "NOISE", "DC"]


def _gen_profile(info, matched, title):
    q = lambda c: [_t("q", c)]   # noqa: E731
    caps = []
    for w in GEN_WAVES:
        caps.append(_cap(f"wave:{w}", "Waveforms", w.title(), "Generator tab"))
    caps += [
        _cap("params", "Waveforms", "Phase, duty, symmetry, pulse width / rise / fall, noise level",
             "Generator tab"),
        _cap("load", "Output", "Load (50 Ω / Hi-Z) and polarity", "Generator tab", q("C1:OUTP?")),
        _cap("arb", "Waveforms", "Arbitrary waveforms", "Console only", q("C1:ARWV?")),
        _cap("mod", "Modulation", "AM, DSB-AM, FM, PM, PWM, ASK, FSK, PSK", "Console only", q("C1:MDWV?")),
        _cap("sweep", "Sweep / burst", "Frequency sweep", "Console only", q("C1:SWWV?")),
        _cap("burst", "Sweep / burst", "Burst", "Console only", q("C1:BTWV?")),
        _cap("sync", "Output", "Sync output", "Console only", q("C1:SYNC?")),
        _cap("fcnt", "Counter", "Frequency counter", "Console only", q("FCNT?")),
    ]
    return {"id": "gen", "kind": "gen", "matched": matched, "title": title, "waves": GEN_WAVES,
            "caps": caps, "notes": ["Verification only asks questions (it never changes an output)."], **info}


def gen_bswv(p):
    """Parameter string for the SDG 'BSWV' command from a dict with keys wt, f, a, o, ph, duty, sym,
    width, rise, fall, std. Only the parameters that exist for the chosen waveform are sent."""
    wt = p["wt"]
    parts = [f"WVTP,{wt}"]
    if wt in ("SINE", "SQUARE", "RAMP", "PULSE"):
        parts += [f"FRQ,{p['f']:g}", f"AMP,{p['a']:g}", f"OFST,{p['o']:g}"]
    if wt in ("SINE", "SQUARE", "RAMP"):
        parts.append(f"PHSE,{p['ph']:g}")
    if wt == "SQUARE":
        parts.append(f"DUTY,{p['duty']:g}")
    if wt == "RAMP":
        parts.append(f"SYM,{p['sym']:g}")
    if wt == "PULSE":
        parts += [f"WIDTH,{p['width']:g}", f"RISE,{p['rise']:g}", f"FALL,{p['fall']:g}"]
    if wt == "NOISE":
        parts += [f"STDEV,{p['std']:g}", f"MEAN,{p['o']:g}"]
    if wt == "DC":
        parts.append(f"OFST,{p['o']:g}")
    return ",".join(parts)


# ============================================================================== identification
def default_profile(kind):
    info = {"idn": "", "make": "", "model": "", "serial": "", "firmware": ""}
    if kind == "dmm":
        return _dmm_profile(dict(info, model="SDM3045X"), True, "Siglent SDM3045X (4½-digit bench DMM)",
                            DMM_FUNCS_SDM3045X)
    if kind == "scope":
        return _scope_profile(dict(info, model="TDS 2002B"), True, "Tektronix TDS1000/2000 B and C series", 2, 60)
    if kind == "psu":
        return _psu_profile(dict(info, model="SPD3303X-E"), True, "Siglent SPD3303 series (2 × 32 V / 3.2 A + CH3)")
    return _gen_profile(dict(info, model="SDG1032X"), True, "Siglent SDG1000X series (2 channels, 30 MHz)")


def identify(idn, kind):
    """Profile for an instrument that answered `idn` in the slot `kind`."""
    info = parse_idn(idn)
    model = info["model"].upper().replace(" ", "")
    other = guess_kind(idn)
    if kind == "dmm":
        if model == "SDM3045X":
            p = _dmm_profile(info, True, "Siglent SDM3045X (4½-digit bench DMM)", DMM_FUNCS_SDM3045X)
        else:
            p = _dmm_profile(info, False, f"{info['make']} {info['model']}: unknown DMM, generic function list",
                             DMM_FUNCS_GENERIC)
            p["notes"].append("Model not in the database: only auto-range is offered. Use Verify to find what it "
                              "accepts, and the Console for everything else.")
    elif kind == "scope":
        m = re.match(r"^TDS([12])0(\d)(\d)([BC])(-EDU)?$", model)
        if m:
            gen, bwd, nch, rev = m.group(1), m.group(2), m.group(3), m.group(4)
            ch = 4 if nch == "4" else 2
            bw = ({"0": 70, "1": 100, "2": 200} if rev == "C" else {"0": 60, "1": 100, "2": 200}).get(bwd) \
                if gen == "2" else None
            fam = f"TDS{gen}000{rev}" + ("-EDU" if m.group(5) else "")
            p = _scope_profile(info, True, f"Tektronix {info['model']} ({fam} series, {ch} channels"
                                           + (f", {bw} MHz)" if bw else ")"), ch, bw)
        elif re.match(r"^SDS[12]\d{3}", model):
            ch = 4 if re.match(r"^SDS[12]\d{2}4", model) else 2
            p = _sds_profile(info, True, f"Siglent {info['model']} ({'SDS1000X-E' if model[3] == '1' else 'SDS2000X'}"
                                         f" series, {ch} channels)", ch)
        elif model.startswith("SDS"):
            p = _sds_profile(info, False, f"{info['make']} {info['model']}: unknown Siglent scope, "
                                          f"SDS1000X-E commands assumed", 2)
            p["notes"].append("Model not in the database: Siglent's classic command set is assumed.")
        else:
            p = _scope_profile(info, False, f"{info['make']} {info['model']}: unknown scope, TDS command set assumed",
                               2)
            p["notes"].append("Model not in the database: the Tektronix TDS command set is assumed. Use Verify to "
                              "find what it accepts.")
    elif kind == "psu":
        if re.match(r"^SPD3303", model):
            p = _psu_profile(info, True, f"Siglent {info['model']} (2 × 32 V / 3.2 A + CH3)")
        else:
            p = _psu_profile(info, False, f"{info['make']} {info['model']}: unknown supply, SPD3303 commands assumed")
    else:
        if re.match(r"^SDG1\d{3}X", model):
            p = _gen_profile(info, True, f"Siglent {info['model']} (SDG1000X series, 2 channels)")
        else:
            p = _gen_profile(info, False, f"{info['make']} {info['model']}: unknown generator, SDG commands assumed")
    if other and other != kind:
        p["warning"] = f"This looks like a {dict(dmm='multimeter', psu='power supply', gen='generator', scope='scope')[other]}, " \
                       f"not what this slot expects."
    return p


# ============================================================================== verification
def esr_errors(inst):
    """Error messages from the Standard Event Status Register; [] if clean, None if it did not answer."""
    try:
        v = int(float(re.findall(r"-?\d+\.?\d*", inst.query("*ESR?"))[-1]))
    except Exception:
        return None
    return [name for bit, name in ERR_BITS if v & bit]


def _clear(inst):
    try:
        inst.write("*CLS")
    except Exception:
        pass
    esr_errors(inst)


def run_test(inst, t):
    """Run one test dict; returns (True/False/None, detail)."""
    orig = None
    if t.get("restore_q"):
        try:
            orig = inst.query(t["restore_q"])
        except Exception:
            orig = None
    _clear(inst)
    try:
        if t["kind"] == "q":
            inst.query(t["cmd"])
        else:
            inst.write(t["cmd"])
            time.sleep(t.get("pause", 0.15))
    except Exception as e:
        time.sleep(0.3)
        return False, f"no answer to '{t['cmd']}' ({e})"
    errs = esr_errors(inst)
    if orig is not None and t.get("restore_fmt"):
        try:
            inst.write(t["restore_fmt"].format(orig))
            time.sleep(0.1)
        except Exception:
            pass
    if errs is None:
        return None, "the instrument did not answer *ESR?, so errors cannot be detected"
    if errs:
        return False, f"'{t['cmd']}': " + ", ".join(errs)
    return True, "ok"


def run_caps(inst, prof, progress=None, should_stop=None):
    """Test every capability that has tests. Returns {cap_id: (True/False/None, detail)}."""
    todo = [c for c in prof["caps"] if c["tests"]]
    out = {}
    for i, cap in enumerate(todo):
        if should_stop and should_stop():
            break
        results = [run_test(inst, t) for t in cap["tests"]]
        if any(r[0] is False for r in results):
            bad = next(r for r in results if r[0] is False)
            out[cap["id"]] = (None, "unverified: " + bad[1]) if cap["soft"] else (False, bad[1])
        elif any(r[0] is None for r in results):
            out[cap["id"]] = (None, next(r for r in results if r[0] is None)[1])
        else:
            out[cap["id"]] = (True, "ok")
        if progress:
            progress(i + 1, len(todo), cap["label"])
    return out


def cap_status(prof, verified, cap):
    """'ok' (verified), 'failed', 'unverified' (no test or inconclusive) for a capability."""
    r = (verified or {}).get(cap["id"])
    if r is None:
        return "unverified"
    return "ok" if r[0] is True else "failed" if r[0] is False else "unverified"
