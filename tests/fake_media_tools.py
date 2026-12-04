"""Fake ffprobe/ffmpeg for conversion tests. A "media file" here is JSON:
ffprobe's own output for it. The fake ffmpeg copies the input's JSON to its
output (last argument), printing -progress lines on the way.
Environment: FAKE_EXIT (ffmpeg exit code), FAKE_DURATION (output duration),
FAKE_SLEEP (seconds per progress step, 5 steps)."""
import json
import os
import sys
import time

tool = sys.argv[1]
args = sys.argv[2:]
if tool == "ffprobe":
    sys.stdout.write(open(args[-1]).read())
    sys.exit(0)

with open(args[-1] + ".args", "w") as f:
    f.write("\n".join(args))
info = json.load(open(args[args.index("-i") + 1]))
total = float(info["format"]["duration"])
for i in range(1, 6):
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    print(f"out_time_us={int(total * i / 5 * 1e6)}", flush=True)
code = int(os.environ.get("FAKE_EXIT", "0"))
if code:
    sys.stderr.write("Error: fake failure\n")
    sys.exit(code)
if "FAKE_DURATION" in os.environ:
    info["format"]["duration"] = os.environ["FAKE_DURATION"]
with open(args[-1], "w") as f:
    json.dump(info, f)
