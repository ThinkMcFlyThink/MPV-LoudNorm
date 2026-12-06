# MPV-LoudNorm
Automatic and non-destructive 2-pass loudness normalisation for the MPV player (https://mpv.io/).

Rather than simply using the typical `[loudnorm=I=-16.0:TP=-1.5:LRA=11.0]` filter found online, this script measures the whole of the file's audio first (pass 1) and then applies a correction based on that measurement (pass 2) - making it more accurate than the single pass approach. The measurements are saved as a json file in the same directory as the file being played, therefore analysis does not need be re-run in the future.

## How it works
1. **Mix** the audio track onto the speakers you actually have, with ffmpeg's `pan` filter. You pick your speakers in the settings window; the mix is built from the track's own layout (mono, stereo, 5.1, 7.1, ...).
2. **Measure** the mixed audio with ffmpeg's `loudnorm` and/or `ebur128` filter (your choice). All results are kept side by side in the json file, per audio track and per speaker mix, so changing settings later only measures what is missing.
3. **Apply** a constant gain that brings quiet audio up to the target (-23 LUFS by default), without pushing true peaks above the limit (-1.5 dBTP). Audio that is already louder than the target is left as it is. Typical filter:
   `[pan=3.0|FL=FL|FR=FR|FC<0.5*FL+0.5*FR,volume=6.20dB]`

The gain is applied with a plain `volume` filter. That is exactly what `loudnorm` does in linear mode, but without `loudnorm`'s 192 kHz upsampling and without its silent fallback to dynamic compression on loud, peaky material.

## Installation
In your MPV scripts directory, create a new folder (e.g. `loud_norm`) and copy in `main.lua`, `loud_norm.py` and `loudnorm_gui.py`.
Make sure Python 3 is installed (run as `python3`), with tkinter for the settings window (Debian/Ubuntu: `sudo apt install python3-tk`).
Make sure FFMPEG (`ffmpeg` and `ffprobe`) is on the system path.

## Usage
Press `n` to turn normalisation on. The current audio track is analysed (a status with a running timer shows while it works) and the gain is applied. It stays on for the following files and audio tracks, each measured in turn, until `n` is pressed again. Pressing `n` while an analysis is running cancels it.

Press `N` (Shift+n) to open the settings window:
 - **Audio track**: which track of the current file to process, and what has already been measured for it.
 - **Scanner**: measure with `loudnorm`, `ebur128` or both (both run in a single pass), and which one sets the gain.
 - **Loudness**: target loudness, true-peak limit, and whether loud audio may be turned down.
 - **Mix to my speakers**: how centre, surround and LFE channels are folded into the speakers you have, with a live preview of the `pan` filter for the chosen track.
 - **My speakers**: a room showing the speaker positions your system outputs (read from PulseAudio/PipeWire on Linux; a 7.1 room otherwise). Click the speakers you actually have, or use a preset.

Apply saves the settings and turns normalisation on with them. Settings are stored in `script-opts/<folder name>.json` in your MPV config directory.

Only local files can be analysed (not streams/URLs).

## Options
Create `script-opts/<folder name>.conf` in your MPV config directory, e.g. `~/.config/mpv/script-opts/loud_norm.conf`:

```
# Hotkeys
key_toggle=n
key_settings=N

# Position of the "Running LoudNorm analysis..." status:
# top-left, top-center, top-right, center, bottom-left, bottom-center, bottom-right
status_position=top-left
```

The scanner can also be run on its own: `python3 loud_norm.py --scanner both "Some Movie.mkv"` (add `--settings FILE` to use saved settings).

## Upcoming Features
 - Adding ETA so user has some idea how long analysis will take.
 - Use MPV's FFMPEG rather than the system.

## Notes
 - How long the analysis takes depends on a few factors; duration, audio channel count, and the scanner (`ebur128` is much faster than `loudnorm`; `both` runs them in a single pass).
 - Currently only tested on Linux (though should work on all OS).
