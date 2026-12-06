#!/usr/bin/env python

import json
import re
import subprocess
import sys
from pathlib import Path

# handle UTF-8 filenames (for Windows terminals etc.)
sys.stdout.reconfigure(encoding="utf-8")


def detect_channels(file: Path):
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=channels", "-of", "json", str(file)
    ]
    probe = json.loads(subprocess.check_output(cmd))
    channels = probe['streams'][0]['channels']

    if channels == 1:
        downmix_str = "pan=3.0|FC=FC|FL=FC|FR=FC"
    elif channels == 2:
        downmix_str = "pan=3.0|FC<0.5*FL+0.5*FR|FL=FL|FR=FR"
    else:
        downmix_str = "pan=3.0|FL<FL+0.707*SL+0.5*BL+0.5*LFE|FR<FR+0.707*SR+0.5*BR+0.5*LFE|FC=FC"

    return downmix_str


def analyze_audio(file: Path, use_loudnorm: bool, downmix_str: str) -> str:
    """
    Run ffmpeg with either loudnorm or ebur128 and return stderr text output.
    """
    if use_loudnorm:
        af_filter = f"{downmix_str},loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json"
    else:
        af_filter = f"{downmix_str},ebur128=peak=true"
    
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats",
        "-loglevel", "info",
        "-threads", "0",
        "-i", str(file),
        "-vn", "-sn", "-dn",
        "-map", "0:a:0",
        "-af", af_filter,
        "-f", "null", "NULL"
    ]

    result = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
    return result.stderr


def parse_output(output: str, use_loudnorm: bool) -> dict:
    """
    Parse either the loudnorm JSON block or the ebur128 text summary.
    Returns only the measurement dictionary.
    """
    if use_loudnorm:
        m = re.search(r"(\{.*\})", output, re.S)
        if not m:
            raise ValueError("No loudnorm JSON found in ffmpeg output")
        
        j = json.loads(m.group(1))
        return {
            "input_i": float(j.get("input_i", 0)),
            "input_thresh": float(j.get("input_thresh", 0)),
            "input_lra": float(j.get("input_lra", 0)),
            "input_tp": float(j.get("input_tp", 0)),
            "target_offset": float(j.get("target_offset", 0))
        }
    else:
        msum = re.search(r"Summary:\s*(.*)\Z", output, re.S)
        if not msum:
            raise ValueError("No ebur128 summary found in ffmpeg output")
        section = msum.group(1)

        def find_float(pattern: str):
            m = re.search(pattern, section)
            return float(m.group(1)) if m else None

        num = r"\s*([+-]?\d+(?:\.\d+)?)"
        return {
            "input_i": find_float(rf"(?:Integrated loudness:\s*I|I):{num}"),
            "input_thresh": find_float(rf"Threshold:{num}"),
            "input_lra": find_float(rf"(?:Loudness range:\s*LRA|LRA):{num}"),
            "input_tp": find_float(rf"(?:True peak:\s*Peak|Peak):{num}"),
            "input_lra_low": find_float(rf"LRA low:{num}"),
            "input_lra_high": find_float(rf"LRA high:{num}"),
        }


def save_json(data: dict, folder: Path, file: Path):
    with open(folder / f"{file.stem}.json", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def load_json(data_file: Path) -> dict:
    with open(data_file, "r", encoding="utf-8") as f:
        return json.load(f)


if __name__ == "__main__":
    # --- TOGGLE SCANNER MODE HERE ---
    USE_LOUDNORM = True 
    # --------------------------------

    file = Path(sys.argv[1])
    folder = file.parent
    json_path = file.with_suffix(".json")
    
    # Global metadata
    downmix_str = detect_channels(file)
    scanner_name = "loudnorm" if USE_LOUDNORM else "ebur128"

    # 1. Load existing JSON to preserve historical scans, or create a new dict
    if json_path.exists():
        data = load_json(json_path)
    else:
        data = {}

    # Ensure the root metadata is always up to date
    data["pan"] = downmix_str

    # 2. Check if the CURRENT toggle method is missing from the JSON
    if scanner_name not in data:
        print(f"Analyzing loudness ({scanner_name}) for: {file.name}", file=sys.stderr)
        
        output = analyze_audio(file, USE_LOUDNORM, downmix_str)
        measurements = parse_output(output, USE_LOUDNORM)
        
        # Nest the measurements under the scanner name
        data[scanner_name] = measurements
        save_json(data, folder, file)

    # 3. Target Calculations (Using the currently selected scanner's data)
    scan_data = data[scanner_name]

    I_target = -23.0
    TP_limit = -1.5
    LRA_tgt = 14.0

    I_meas = float(scan_data.get("input_i", -23.0))
    LRA_meas = float(scan_data.get("input_lra", 7.0))
    TP_meas = float(scan_data.get("input_tp", -3.0))
    thr_meas = float(scan_data.get("input_thresh", -30.0))
    
    loud_target = (
        f"I={max(I_target, I_meas)}:"
        f"TP={TP_limit}:"
        f"LRA={LRA_tgt}:"
    )

    gain_lu = I_target - I_meas
    gain_tp = TP_limit - TP_meas
    manual_offset = min(gain_lu, gain_tp)
    
    offset_db = float(scan_data.get("target_offset", manual_offset))

    loud_measured = (
        f"measured_I={I_meas}:"
        f"measured_LRA={LRA_meas}:"
        f"measured_TP={TP_meas}:"
        f"measured_thresh={thr_meas}:"
        f"offset={offset_db:.2f}"
    )

    final_af = f"[{data['pan']},loudnorm={loud_target + loud_measured}]"

    print(final_af)