"""Stands in for ffmpeg in capture tests: copies stdin to the output (its last
argument: a file path, or pipe:1 for stdout) and records its arguments."""
import shutil
import sys

out = sys.argv[-1]
with open(out + ".args", "w") if out != "pipe:1" else open("/dev/null", "w") as f:
    f.write("\n".join(sys.argv[1:]))
dst = sys.stdout.buffer if out == "pipe:1" else open(out, "wb")
shutil.copyfileobj(sys.stdin.buffer, dst)
dst.close()
