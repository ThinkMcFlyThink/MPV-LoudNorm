#!/usr/bin/env python3
"""
Two-pass loudness normalisation helper for mpv (called by main.lua).

Pass 1 (slow, cached): measure one audio stream with ffmpeg's loudnorm and/or
ebur128 filter, after the same pan mix (source layout -> your speakers) that
is used for playback. Results are kept in <media stem>.json next to the media
file, per stream and per mix, so changing settings later only measures what
is missing.

Pass 2 (instant): turn the measurements into a constant gain and print one
JSON object for main.lua, e.g.

    {"filter": "[pan=3.0|...,volume=6.20dB]", "gain_db": 6.2, ...}

The gain is applied with a plain volume filter. That is exactly what loudnorm
does in linear mode, minus its 192 kHz upsampling and minus its silent
fallback to dynamic compression when linear mode's conditions are not met.

Settings (speakers, scanners, targets, mix levels) live in a JSON file that
loudnorm_gui.py edits; see DEFAULT_SETTINGS.

Usage: loud_norm.py [--settings FILE] [--scanner loudnorm|ebur128|both] [--stream N] MEDIA
"""

import argparse
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

# Filenames can contain anything; never crash while printing them.
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCANNERS = ("loudnorm", "ebur128")

DEFAULT_SETTINGS = {
    "speakers": ["FL", "FR", "FC"],  # the speakers you actually have
    "scanners": ["loudnorm"],        # measured and saved
    "gain_from": "loudnorm",         # whose measurement sets the gain
    "target_i": -23.0,               # LUFS: quieter audio is raised towards this
    "tp_limit": -1.5,                # dBTP: a boost never pushes true peaks above this
    "never_attenuate": True,         # audio louder than target_i is left as it is
    "downmix": True,                 # mix the source onto your speakers with pan
    "centre_level": 0.707,           # source centre -> L/R, when you have no centre speaker
    "centre_extract": 0.5,           # source L/R -> centre speaker, when the source has no centre
    "side_level": 0.707,             # side surrounds -> fronts, when you have no surrounds
    "back_level": 0.5,               # back surrounds -> fronts, when you have no surrounds
    "lfe_level": 0.5,                # LFE -> mains, when you have no subwoofer
    "normalize": True,               # scale mixed outputs so they can't clip ('<' in pan)
}

LEVEL_KEYS = ("centre_level", "centre_extract", "side_level", "back_level", "lfe_level")

CACHE_VERSION = 3
# Keys written by version 1 of this script (see migrate_cache)
LEGACY_KEYS = {
    "pan", "loudnorm", "ebur128",
    "input_i", "input_tp", "input_lra", "input_thresh", "output_i", "output_tp",
    "output_lra", "output_thresh", "normalization_type", "target_offset",
}


class ScanError(Exception):
    """A problem to report to the user as one line, without a traceback."""


def warn(msg: str):
    print(f"LoudNorm: {msg}", file=sys.stderr)


def last_line(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else "no output"


def die_with_parent():
    """
    Linux: have ffmpeg terminated if this script is killed. mpv kills the
    script when a scan is cancelled; without this, ffmpeg keeps running.
    """
    try:
        import ctypes
        PR_SET_PDEATHSIG = 1
        ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
    except Exception:
        pass


def write_json_atomic(path: Path, data) -> bool:
    """Write via a temp file, so an interrupted save can't leave a broken file."""
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    except OSError as e:
        warn(f"can't save {path.name} ({e.strerror})")
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
        return True
    except OSError as e:
        warn(f"can't save {path.name} ({e.strerror})")
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def load_settings(path) -> dict:
    """Saved settings merged over the defaults; bad or missing values fall back."""
    settings = json.loads(json.dumps(DEFAULT_SETTINGS))   # deep copy
    if not path:
        return settings
    path = Path(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except FileNotFoundError:
        return settings
    except (OSError, ValueError) as e:
        warn(f"can't read {path.name} ({e}); using default settings")
        return settings
    if not isinstance(saved, dict):
        return settings

    for key, default in DEFAULT_SETTINGS.items():
        value = saved.get(key)
        if isinstance(default, bool):
            if isinstance(value, bool):
                settings[key] = value
        elif isinstance(default, float):
            if isinstance(value, (int, float)) and math.isfinite(value):
                settings[key] = float(value)
        elif isinstance(default, str):
            if isinstance(value, str):
                settings[key] = value
        elif isinstance(default, list):
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                settings[key] = value

    settings["scanners"] = [s for s in settings["scanners"] if s in SCANNERS] or ["loudnorm"]
    if settings["gain_from"] not in settings["scanners"]:
        settings["gain_from"] = settings["scanners"][0]
    speakers = [c for c in order_channels(settings["speakers"]) if c in CHANNEL_ORDER]
    settings["speakers"] = speakers or list(DEFAULT_SETTINGS["speakers"])
    for key in LEVEL_KEYS:
        settings[key] = min(max(settings[key], 0.0), 1.0)
    return settings


def save_settings(path, settings: dict) -> bool:
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        warn(f"can't create {path.parent} ({e.strerror})")
        return False
    return write_json_atomic(path, {k: settings[k] for k in DEFAULT_SETTINGS})


# --------------------------------------------------------------------------
# Channel layouts
# --------------------------------------------------------------------------

# ffmpeg's native channel order (the order pan and layout names use)
CHANNEL_ORDER = [
    "FL", "FR", "FC", "LFE", "BL", "BR", "FLC", "FRC", "BC", "SL", "SR",
    "TC", "TFL", "TFC", "TFR", "TBL", "TBC", "TBR", "DL", "DR", "WL", "WR",
    "SDL", "SDR", "LFE2", "TSL", "TSR", "BFC", "BFL", "BFR",
]

# Used if `ffmpeg -layouts` can't be read
FALLBACK_LAYOUTS = {
    "mono": "FC", "stereo": "FL+FR", "2.1": "FL+FR+LFE", "3.0": "FL+FR+FC",
    "3.0(back)": "FL+FR+BC", "4.0": "FL+FR+FC+BC", "quad": "FL+FR+BL+BR",
    "quad(side)": "FL+FR+SL+SR", "3.1": "FL+FR+FC+LFE", "5.0": "FL+FR+FC+BL+BR",
    "5.0(side)": "FL+FR+FC+SL+SR", "4.1": "FL+FR+FC+LFE+BC", "5.1": "FL+FR+FC+LFE+BL+BR",
    "5.1(side)": "FL+FR+FC+LFE+SL+SR", "6.0": "FL+FR+FC+BC+SL+SR",
    "6.1": "FL+FR+FC+LFE+BC+SL+SR", "7.0": "FL+FR+FC+BL+BR+SL+SR",
    "7.1": "FL+FR+FC+LFE+BL+BR+SL+SR", "7.1(wide)": "FL+FR+FC+LFE+BL+BR+FLC+FRC",
    "octagonal": "FL+FR+FC+BL+BR+BC+SL+SR",
}

# What ffmpeg assumes when a stream doesn't state its layout
DEFAULT_LAYOUT_FOR_COUNT = {1: "mono", 2: "stereo", 3: "2.1", 4: "4.0", 5: "5.0",
                            6: "5.1", 7: "6.1", 8: "7.1"}

_layouts = None


def standard_layouts() -> dict:
    """{layout name: [channels]} in ffmpeg's table order."""
    global _layouts
    if _layouts is None:
        table = {}
        try:
            out = subprocess.run(["ffmpeg", "-hide_banner", "-layouts"], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace").stdout
            section = out.split("Standard channel layouts:", 1)[1]
            for line in section.splitlines():
                m = re.match(r"(\S+)\s+([A-Z0-9]+(?:\+[A-Z0-9]+)*)\s*$", line)
                if m and m.group(1) != "NAME":
                    table[m.group(1)] = m.group(2).split("+")
        except (OSError, IndexError):
            pass
        _layouts = table or {k: v.split("+") for k, v in FALLBACK_LAYOUTS.items()}
    return _layouts


def order_channels(channels) -> list:
    known = [c for c in CHANNEL_ORDER if c in channels]
    return known + [c for c in channels if c not in CHANNEL_ORDER and c not in known]


def layout_channels(layout, count: int) -> list:
    """Channel names for a stream, from ffprobe's channel_layout and channel count."""
    table = standard_layouts()
    if layout in table:
        return table[layout]
    if layout:
        names = re.findall(r"[A-Z][A-Z0-9]*", layout.split("(", 1)[-1])
        if len(names) == count:
            return names
    return table.get(DEFAULT_LAYOUT_FOR_COUNT.get(count, ""), [f"C{i}" for i in range(count)])


def parse_layout(name: str) -> list:
    """Channels of a layout name (\"3.0\") or explicit list (\"FL+FR+FC\")."""
    return standard_layouts().get(name) or [c for c in name.split("+") if c]


def layout_name(channels) -> str:
    """ffmpeg's name for this set of channels, or an explicit FL+FR+... list."""
    wanted = set(channels)
    for name, chans in standard_layouts().items():
        if set(chans) == wanted and len(chans) == len(wanted):
            return name
    return "+".join(order_channels(channels))


# --------------------------------------------------------------------------
# Pan mix: source layout -> your speakers
# --------------------------------------------------------------------------

# Where a source channel goes when you have no speaker for it. Alternatives
# are tried in order; the first whose speakers all exist is used. If none
# exist, the last alternative is followed further (e.g. SL -> FL -> FC).
FALLBACKS = {
    "FL": [(("FC",), 0.707)],
    "FR": [(("FC",), 0.707)],
    "FC": [(("FL", "FR"), "centre_level")],
    "LFE": [(("FL", "FR"), "lfe_level"), (("FC",), "lfe_level")],
    "SL": [(("BL",), 1.0), (("FL",), "side_level")],
    "SR": [(("BR",), 1.0), (("FR",), "side_level")],
    "BL": [(("SL",), 1.0), (("FL",), "back_level")],
    "BR": [(("SR",), 1.0), (("FR",), "back_level")],
    "BC": [(("BL", "BR"), 0.707), (("SL", "SR"), 0.707), (("FL", "FR"), "back_level")],
    "FLC": [(("FL", "FC"), 0.707)],
    "FRC": [(("FR", "FC"), 0.707)],
}


def _route(ch: str, speakers: set, s: dict, depth: int = 0) -> dict:
    if ch in speakers:
        return {ch: 1.0}
    alternatives = FALLBACKS.get(ch, [])
    for chans, level in alternatives:
        if all(c in speakers for c in chans):
            g = s[level] if isinstance(level, str) else level
            return {c: g for c in chans}
    if not alternatives or depth >= 3:
        return {}
    chans, level = alternatives[-1]
    g = s[level] if isinstance(level, str) else level
    out = {}
    for c in chans:
        for target, v in _route(c, speakers, s, depth + 1).items():
            out[target] = out.get(target, 0.0) + g * v
    return out


def pan_matrix(source: list, s: dict) -> dict:
    """{speaker: {source channel: gain}} for the settings' speakers."""
    speakers = order_channels(s["speakers"])
    spk = set(speakers)
    matrix = {o: {} for o in speakers}

    def add(o, i, g):
        if g > 0:
            matrix[o][i] = matrix[o].get(i, 0.0) + g

    for ch in source:
        for o, g in _route(ch, spk, s).items():
            add(o, ch, g)

    src = set(source)
    # Stereo-style source played on L/R + centre speakers: create a centre from L/R.
    if "FC" in spk and "FC" not in src and {"FL", "FR"} <= src and {"FL", "FR"} <= spk:
        add("FC", "FL", s["centre_extract"])
        add("FC", "FR", s["centre_extract"])
    # Mono source: play it on all front speakers.
    if "FC" in spk and "FC" in src and not ({"FL", "FR"} & src):
        for o in ("FL", "FR"):
            if o in spk:
                add(o, "FC", 1.0)
    return matrix


def _fmt_gain(g: float) -> str:
    return f"{round(g, 4):g}"


def build_pan(source: list, s: dict) -> str:
    """pan filter string, or "" when no mixing is needed (or downmix is off)."""
    if not s["downmix"]:
        return ""
    matrix = pan_matrix(source, s)
    speakers = list(matrix)
    identity = set(speakers) == set(source) and all(
        matrix[o] == {o: 1.0} for o in speakers)
    if identity:
        return ""

    specs = []
    for o in speakers:
        gains = matrix[o]
        if not gains:
            continue
        terms = [ch if abs(gains[ch] - 1.0) < 1e-9 else f"{_fmt_gain(gains[ch])}*{ch}"
                 for ch in order_channels(gains)]
        op = "<" if s["normalize"] and len(terms) > 1 else "="
        specs.append(f"{o}{op}{'+'.join(terms)}")
    return f"pan={layout_name(speakers)}|" + "|".join(specs)


def effective_matrix(pan: str, source: list):
    """
    What ffmpeg actually does with a pan string: gains for channels the source
    lacks are dropped and '<' outputs are scaled to a total of 1. Used to
    recognise equivalent pan strings written by older versions.
    """
    if not pan:
        return None
    parts = pan.split("|")
    out = {}
    for spec in parts[1:]:
        m = re.match(r"\s*(\w+)\s*([=<])\s*(.*)", spec)
        if not m:
            return None
        gains = {}
        for term in m.group(3).split("+"):
            term = term.strip()
            if "*" in term:
                g, ch = term.split("*", 1)
                g = float(g)
            else:
                g, ch = 1.0, term
            if ch in source:
                gains[ch] = gains.get(ch, 0.0) + g
        if m.group(2) == "<":
            total = sum(gains.values())
            gains = {k: v / total for k, v in gains.items()} if total > 0 else gains
        out[m.group(1)] = gains
    return parts[0].strip(), out


def same_mix(a: str, b: str, source: list) -> bool:
    if a == b:
        return True
    ma, mb = effective_matrix(a, source), effective_matrix(b, source)
    if not ma or not mb:
        return False
    (la, ga), (lb, gb) = ma, mb
    if set(parse_layout(la.split("=", 1)[-1])) != set(parse_layout(lb.split("=", 1)[-1])):
        return False
    for o in set(ga) | set(gb):
        x, y = ga.get(o, {}), gb.get(o, {})
        for ch in set(x) | set(y):
            if abs(x.get(ch, 0.0) - y.get(ch, 0.0)) > 1e-3:
                return False
    return True


# --------------------------------------------------------------------------
# System speakers
# --------------------------------------------------------------------------

PULSE_CHANNELS = {
    "mono": "FC", "front-left": "FL", "front-right": "FR", "front-center": "FC",
    "left": "FL", "right": "FR", "center": "FC", "lfe": "LFE", "subwoofer": "LFE",
    "rear-left": "BL", "rear-right": "BR", "rear-center": "BC",
    "side-left": "SL", "side-right": "SR",
    "front-left-of-center": "FLC", "front-right-of-center": "FRC",
}


def system_speakers():
    """
    (channels, description) of the system's default audio output, or
    (None, reason). Linux (PulseAudio / PipeWire) only for now.
    """
    try:
        default = subprocess.run(["pactl", "get-default-sink"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
        sinks = subprocess.run(["pactl", "list", "sinks"], capture_output=True,
                               text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None, "couldn't ask the system (pactl not available)"

    for block in sinks.split("\n\n"):
        name = re.search(r"^\s*Name:\s*(.+)$", block, re.M)
        if not name or name.group(1).strip() != default:
            continue
        desc = re.search(r"^\s*Description:\s*(.+)$", block, re.M)
        cmap = re.search(r"^\s*Channel Map:\s*(.+)$", block, re.M)
        if not cmap:
            break
        chans = [PULSE_CHANNELS.get(c.strip()) for c in cmap.group(1).split(",")]
        chans = order_channels([c for c in chans if c])
        if chans:
            return chans, (desc.group(1).strip() if desc else default)
    return None, "couldn't read the system's speaker layout"


# --------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------

def probe_streams(file: Path) -> list:
    """Audio streams: [{index, codec, channels, layout, language, title, default}]."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries",
        "stream=index,codec_type,codec_name,channels,channel_layout"
        ":stream_tags=language,title:stream_disposition=default",
        "-of", "json", str(file),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise ScanError(f"ffprobe could not read the file: {last_line(proc.stderr)}")

    streams = []
    for s in json.loads(proc.stdout or "{}").get("streams", []):
        if s.get("codec_type") != "audio" or not s.get("channels"):
            continue
        tags = s.get("tags", {})
        channels = int(s["channels"])
        streams.append({
            "index": s["index"],
            "codec": s.get("codec_name", "?"),
            "channels": channels,
            "layout": s.get("channel_layout") or DEFAULT_LAYOUT_FOR_COUNT.get(channels, f"{channels}ch"),
            "source": layout_channels(s.get("channel_layout"), channels),
            "language": tags.get("language", ""),
            "title": tags.get("title", ""),
            "default": bool(s.get("disposition", {}).get("default")),
        })
    if not streams:
        raise ScanError("no audio stream in this file")
    return streams


def pick_stream(streams: list, index):
    if index is None:
        return streams[0]
    for s in streams:
        if s["index"] == index:
            return s
    raise ScanError(f"stream {index} is not an audio stream")


# --------------------------------------------------------------------------
# Measuring
# --------------------------------------------------------------------------

def scanner_filter(name: str) -> str:
    if name == "loudnorm":
        # Measurements don't depend on loudnorm's targets, so defaults are fine.
        return "loudnorm=print_format=json"
    # framelog=verbose keeps ebur128's per-frame lines out of the info log.
    return "ebur128=peak=true:framelog=verbose"


def analyze_audio(file: Path, stream: int, pan: str, scanners: list) -> dict:
    """Measure the stream with every scanner in `scanners`, in a single decode."""
    graph = f"[0:{stream}]" + (f"{pan}," if pan else "anull,")
    if len(scanners) == 1:
        graph += f"{scanner_filter(scanners[0])}[out]"
    else:
        labels = "".join(f"[m{i}]" for i in range(len(scanners)))
        graph += f"asplit={len(scanners)}{labels}"
        for i, name in enumerate(scanners):
            tail = "[out]" if i == 0 else ",anullsink"
            graph += f";[m{i}]{scanner_filter(name)}{tail}"

    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-nostats",
        "-loglevel", "info",
        "-threads", "0",
        "-i", str(file),
        "-filter_complex", graph,
        "-map", "[out]",
        "-f", "null", "-",
    ]
    proc = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        preexec_fn=die_with_parent if sys.platform.startswith("linux") else None,
    )
    if proc.returncode != 0:
        raise ScanError(f"ffmpeg failed: {last_line(proc.stderr)}")

    parsers = {"loudnorm": parse_loudnorm, "ebur128": parse_ebur128}
    return {name: parsers[name](proc.stderr) for name in scanners}


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_loudnorm(output: str) -> dict:
    """
    Parse loudnorm's JSON block. Search from loudnorm's own log prefix:
    ffmpeg prints the input filename earlier, and names often contain braces
    (e.g. "Movie (2020) {imdb-tt0123456}.mkv").
    """
    marker = output.rfind("[Parsed_loudnorm_")
    start = output.find("{", marker) if marker >= 0 else -1
    if start < 0:
        raise ScanError("no loudnorm results in ffmpeg output")
    try:
        j, _ = json.JSONDecoder().raw_decode(output, start)
    except json.JSONDecodeError as e:
        raise ScanError(f"could not read loudnorm results: {e}") from None

    return {
        "input_i": to_float(j.get("input_i")),
        "input_thresh": to_float(j.get("input_thresh")),
        "input_lra": to_float(j.get("input_lra")),
        "input_tp": to_float(j.get("input_tp")),
        "target_offset": to_float(j.get("target_offset")),
    }


def parse_ebur128(output: str) -> dict:
    """Parse ebur128's end-of-stream 'Summary:' block."""
    blocks = re.findall(r"\[Parsed_ebur128_\d+ @ [^\]]*\] Summary:(.*?)(?=\n\[|\Z)", output, re.S)
    if not blocks:
        raise ScanError("no ebur128 summary in ffmpeg output")
    section = blocks[-1]

    num = r"\s*([+-]?(?:\d+(?:\.\d+)?|inf))"

    def find(label: str):
        m = re.search(label + num, section)
        return float(m.group(1)) if m else None

    return {
        "input_i": find(r"\bI:"),
        "input_thresh": find(r"Threshold:"),   # first one: the integrated-loudness gate
        "input_lra": find(r"\bLRA:"),
        "input_tp": find(r"\bPeak:"),
        "input_lra_low": find(r"LRA low:"),
        "input_lra_high": find(r"LRA high:"),
    }


def is_complete(m) -> bool:
    """A cached measurement is usable if loudness and true peak were read."""
    return (
        isinstance(m, dict)
        and isinstance(m.get("input_i"), (int, float))
        and isinstance(m.get("input_tp"), (int, float))
    )


# --------------------------------------------------------------------------
# Cache (<stem>.json next to the media file)
#
# {
#   "loudnorm_cache": 3,
#   "sources": {
#     "<media filename>": {
#       "size": <bytes>,                  # a replaced/re-encoded file invalidates its entry
#       "streams": {
#         "<ffmpeg stream index>": {
#           "<pan string, '' = none>": {"loudnorm": {...}, "ebur128": {...}}
#         }
#       }
#     }
#   }
# }
#
# Keyed by filename so Movie.mkv and Movie.mp4 can share Movie.json; by pan
# string because loudness is measured after the mix to your speakers. Size
# rather than mtime, so copying a library to another disk keeps the cache.
# --------------------------------------------------------------------------

def empty_cache() -> dict:
    return {"loudnorm_cache": CACHE_VERSION, "sources": {}}


def load_cache(path: Path):
    """
    Return (cache, old, writable). `old` is an older-format dict to migrate
    (or None). writable is False when the file exists but isn't ours, so it
    must never be overwritten.
    """
    if not path.exists():
        return empty_cache(), None, True
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        warn(f"can't read {path.name} ({e}); not caching results")
        return empty_cache(), None, False

    if isinstance(data, dict) and isinstance(data.get("sources"), dict):
        if data.get("loudnorm_cache") == CACHE_VERSION:
            return data, None, True
        if data.get("loudnorm_cache") == 2:
            return empty_cache(), data, True
    if isinstance(data, dict) and data and set(data) <= LEGACY_KEYS:
        return empty_cache(), data, True

    warn(f"{path.name} belongs to something else; leaving it alone and not caching results")
    return empty_cache(), None, False


def migrate_cache(old: dict, file: Path, first_stream: dict) -> dict:
    """Convert a version 1 or 2 cache into version 3 (sources only)."""
    def scans(d):
        return {n: d[n] for n in SCANNERS if is_complete(d.get(n))}

    if old.get("loudnorm_cache") == 2:
        sources = {}
        for name, src in old.get("sources", {}).items():
            if not isinstance(src, dict) or not isinstance(src.get("streams"), dict):
                continue
            streams = {idx: {e.get("pan", ""): scans(e)}
                       for idx, e in src["streams"].items() if isinstance(e, dict)}
            sources[name] = {"size": src.get("size"), "streams": streams}
        return sources

    # Version 1: {"pan": ..., "loudnorm": {...}, "ebur128": {...}} for the
    # first audio stream of whichever file had this stem.
    entry = scans(old)
    if not entry or not isinstance(old.get("pan"), str):
        return {}
    return {file.name: {"size": file.stat().st_size,
                        "streams": {str(first_stream["index"]): {old["pan"]: entry}}}}


def find_measurements(stream_cache: dict, pan: str, source: list):
    """The saved measurements for this mix (also under an equivalent old pan string)."""
    if pan in stream_cache:
        return stream_cache[pan]
    for key, value in stream_cache.items():
        if isinstance(value, dict) and same_mix(key, pan, source):
            return value
    return None


def open_cache(file: Path, streams: list):
    """(cache, cache_file, writable, source_entry) for this media file."""
    cache_file = file.with_suffix(".json")
    cache, old, writable = load_cache(cache_file)
    if old is not None:
        cache["sources"] = migrate_cache(old, file, streams[0])

    size = file.stat().st_size
    source = cache["sources"].get(file.name)
    if not isinstance(source, dict) or source.get("size") != size \
            or not isinstance(source.get("streams"), dict):
        source = {"size": size, "streams": {}}
        cache["sources"][file.name] = source
    return cache, cache_file, writable, source, old is not None


def saved_measurements(file: Path, streams: list, stream: dict, pan: str) -> dict:
    """For the GUI: {scanner: measurement} already saved for this stream and mix."""
    try:
        _, _, _, source, _ = open_cache(file, streams)
    except OSError:
        return {}
    return find_measurements(source["streams"].get(str(stream["index"]), {}), pan,
                             stream["source"]) or {}


# --------------------------------------------------------------------------
# Gain
# --------------------------------------------------------------------------

def compute_gain(m: dict, s: dict):
    """
    Return (gain_db, peak_limited). The gain moves integrated loudness
    towards the target, but a boost stops where true peaks would pass the
    true-peak limit.
    """
    i, tp = m["input_i"], m["input_tp"]
    if not math.isfinite(i) or i <= -70.0:
        raise ScanError("audio is silent or too quiet to measure")

    wanted = s["target_i"] - i
    if s["never_attenuate"]:
        wanted = max(wanted, 0.0)
    headroom = s["tp_limit"] - tp     # +inf when the peak is -inf
    gain = min(wanted, max(headroom, 0.0))
    return gain, gain < wanted


# --------------------------------------------------------------------------

def parse_scanners(text: str) -> list:
    names = []
    for part in text.lower().replace("both", ",".join(SCANNERS)).split(","):
        part = part.strip()
        if not part:
            continue
        if part not in SCANNERS:
            raise ScanError(f"unknown scanner '{part}' (use loudnorm, ebur128 or both)")
        if part not in names:
            names.append(part)
    if not names:
        raise ScanError("no scanner given")
    return names


def process(file: Path, stream_index, s: dict) -> dict:
    if not file.is_file():
        raise ScanError(f"file not found: {file}")

    streams = probe_streams(file)
    stream = pick_stream(streams, stream_index)
    pan = build_pan(stream["source"], s)

    cache, cache_file, writable, source, migrated = open_cache(file, streams)
    stream_cache = source["streams"].setdefault(str(stream["index"]), {})
    entry = find_measurements(stream_cache, pan, stream["source"])
    if entry is None:
        entry = stream_cache.setdefault(pan, {})

    missing = [name for name in s["scanners"] if not is_complete(entry.get(name))]
    if missing:
        print(f"Analysing loudness ({', '.join(missing)}) for: {file.name} "
              f"[stream {stream['index']}, {stream['layout']} -> "
              f"{layout_name(s['speakers']) if pan else 'as is'}]", file=sys.stderr)
        entry.update(analyze_audio(file, stream["index"], pan, missing))
    if (missing or migrated) and writable:
        if not write_json_atomic(cache_file, cache):
            warn("results not cached")

    used = s["gain_from"]
    m = entry[used]
    if not is_complete(m):
        raise ScanError(f"{used} did not report loudness for this stream")
    gain, peak_limited = compute_gain(m, s)

    chain = f"{pan},volume={gain:.2f}dB" if pan else f"volume={gain:.2f}dB"
    return {
        "filter": f"[{chain}]",
        "gain_db": round(gain, 2),
        "peak_limited": peak_limited,
        "scanner": used,
        "speakers": layout_name(s["speakers"]) if pan else "as is",
        "input_i": m["input_i"],
        "input_tp": m["input_tp"] if math.isfinite(m["input_tp"]) else None,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Measure loudness and print an mpv gain filter.")
    parser.add_argument("file", type=Path, help="media file")
    parser.add_argument("--settings", help="settings JSON (as saved by loudnorm_gui.py)")
    parser.add_argument("--stream", type=int, default=None,
                        help="ffmpeg stream index (mpv's ff-index); default: first audio stream")
    parser.add_argument("--scanner", default=None,
                        help="override the saved scanners: loudnorm, ebur128, both, or a "
                             "comma list; all are measured and saved, the first sets the gain")
    args = parser.parse_args(argv)

    try:
        s = load_settings(args.settings)
        if args.scanner:
            s["scanners"] = parse_scanners(args.scanner)
            s["gain_from"] = s["scanners"][0]
        result = process(args.file, args.stream, s)
    except ScanError as e:
        warn(str(e))
        return 1

    print(json.dumps(result, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
