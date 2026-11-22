#!/bin/bash
# Run on the Pi with no stream live: per-second RMS/peak dBFS of the camera's NDI audio.
# Usage: measure-audio-level.sh CAMERA_ADDR [SECONDS]   (CAMERA_ADDR = ip:port from /api/sources)
# Mic-off warning fires below -80 dBFS (streamer.py MIC_OFF_DB); South: off -94, quiet -63, speech -20..-35.
set -euo pipefail
addr=${1:?usage: measure-audio-level.sh CAMERA_ADDR [SECONDS]}
secs=${2:-20}
out=$(mktemp -u /tmp/level-XXXX).flv
timeout -s INT "$((secs + 5))" /usr/local/bin/ndi-streamer -n "$addr" -f rtmp -v libx264 -a aac \
  --video_bitrate 3000000 --audio_bitrate 128000 --bandwidth highest \
  --target_width 1920 --target_height 1080 --start_mode live -o "$out" >/dev/null 2>&1 || true
ffmpeg -hide_banner -nostats -i "$out" -vn -af "asetnsamples=n=48000,astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level,ametadata=print:key=lavfi.astats.Overall.Peak_level" -f null - 2>&1 \
  | grep -oE "(RMS|Peak)_level=[-0-9.inf]+" | sed -E 's/_level=/ /; s/\.([0-9])[0-9]*/.\1/' | paste -d' ' - - \
  | awk '{printf "%2d s: rms %6s  peak %6s dBFS\n", NR, $2, $4}'
rm -f "$out"
