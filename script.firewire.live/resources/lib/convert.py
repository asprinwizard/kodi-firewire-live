"""Background conversion of recordings to H.264/H.265 .mp4 (SPEC-0.3 F5, 0.5).

The native recording (.mkv/.dv) is always written first. When a file closes,
the live script drops a job in the queue folder; the add-on's service converts
one job at a time, at the lowest CPU priority, and pauses while Kodi plays
video (including FireWire Live).

Pipeline: deinterlace with bwdif, one frame per field (HDV top field first, DV
bottom field first: set explicitly, not trusted from the tags) -> square pixels,
scaled to 1920x1080 (4:3 pillarboxed) or kept at the source size -> x264/x265
-> .mp4 with AAC stereo. The recording date goes into creation_time.

The output is written as NAME.converting.mp4 and renamed to NAME.mp4 once
ffprobe shows it as long as the source. The source is deleted only if that
setting is on and that check passed.

No Kodi imports. Offline: python3 convert.py FILE [h264|h265]  (plans and runs one job)
"""
import json
import os
import re
import signal
import subprocess
import sys
import time

CODECS = {
    # setting -> (encoder, CRF per quality level, extra args)
    "h264": ("libx264", {"high": 18, "standard": 20, "small": 23}, ["-profile:v", "high"]),
    "h265": ("libx265", {"high": 20, "standard": 22, "small": 25}, ["-tag:v", "hvc1"]),
}
PRESETS = {"fast": "veryfast", "balanced": "medium", "small": "slow"}
DURATION_TOLERANCE_S = 0.25         # AAC priming etc.; a truncated output is off by far more
PART = ".converting.mp4"
NAME_DATE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)(\d\d)")


class Settings:
    def __init__(self, codec="h264", resolution="1080", quality="standard", speed="balanced",
                 delete_source=False):
        self.codec = codec              # "h264" | "h265"
        self.resolution = resolution    # "1080" | "source"
        self.quality = quality          # "high" | "standard" | "small"
        self.speed = speed              # "fast" | "balanced" | "small"
        self.delete_source = delete_source

    def to_dict(self):
        return dict(self.__dict__)


def probe(ffprobe, path):
    out = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "stream=index,codec_type,codec_name,width,height,field_order,sample_aspect_ratio,"
         "display_aspect_ratio,r_frame_rate,channels,duration:format=duration:format_tags",
         "-of", "json", path],
        capture_output=True, check=True).stdout
    return json.loads(out)


def _ratio(text, default=None):
    try:
        a, b = (int(x) for x in text.split(":" if ":" in text else "/"))
        return a / b if b else default
    except (AttributeError, ValueError):
        return default


def video_stream(info):
    return next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)


def recorded_date(path, info):
    """ISO date the clip was recorded: the MKV tag, else the file name."""
    tags = {k.upper(): v for k, v in info.get("format", {}).get("tags", {}).items()}
    if tags.get("DATE_RECORDED"):
        return tags["DATE_RECORDED"].replace(" ", "T")
    m = NAME_DATE.match(os.path.basename(path))
    if m:
        y, mo, d, h, mi, s = m.groups()
        return f"{y}-{mo}-{d}T{h}:{mi}:{s}"
    return None


def video_filter(v, resolution):
    """bwdif with explicit parity, square pixels, scale/pillarbox."""
    w, h = int(v["width"]), int(v["height"])
    codec = v.get("codec_name")
    order = v.get("field_order", "")
    interlaced = order not in ("progressive",) and (h in (480, 576, 1080) or order in ("tt", "bb", "tb", "bt"))
    if codec == "dvvideo":
        parity = "bff" if h in (480, 576) else "tff"
    else:
        parity = "bff" if order in ("bb", "bt") else "tff"
    f = []
    if interlaced:
        f.append(f"bwdif=mode=send_field:parity={parity}:deint=all")
    dar = _ratio(v.get("display_aspect_ratio"))
    if not dar:
        dar = w / h * (_ratio(v.get("sample_aspect_ratio"), 1.0) or 1.0)
    if resolution == "1080":
        out_w = min(1920, int(round(1080 * dar / 2)) * 2)
        f.append(f"scale={out_w}:1080:flags=lanczos")
        f.append("setsar=1")
        if out_w < 1920:
            f.append("pad=1920:1080:(ow-iw)/2:0")
    else:
        out_w = int(round(h * dar / 2)) * 2
        if out_w != w:
            f.append(f"scale={out_w}:{h}:flags=lanczos")
        f.append("setsar=1")
    return ",".join(f)


def output_path(src):
    return os.path.splitext(src)[0] + ".mp4"


def plan(src, info, settings, ffmpeg="ffmpeg"):
    """The ffmpeg command converting src (probed as info) to its .mp4."""
    v = video_stream(info)
    if v is None:
        raise ValueError("no video stream")
    encoder, crfs, extra = CODECS[settings.codec]
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", src,
           "-map", "0:v:0", "-vf", video_filter(v, settings.resolution),
           "-c:v", encoder, "-preset", PRESETS[settings.speed], "-crf", str(crfs[settings.quality]),
           "-pix_fmt", "yuv420p"] + extra
    if has_audio:
        # DV with 4 channels shows as two stereo streams: keep the first (ch 1-2).
        cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "192k", "-ac", "2"]
    cmd += ["-map_metadata", "0"]
    when = recorded_date(src, info)
    if when:
        cmd += ["-metadata", f"creation_time={when}"]
    # No timecode track: DV's comes from ffmpeg's dv muxer, not the tape (0.4 finding).
    cmd += ["-write_tmcd", "0"]
    cmd += ["-movflags", "+faststart+use_metadata_tags", "-progress", "pipe:1", "-nostats",
            "-f", "mp4", os.path.splitext(src)[0] + PART]
    return cmd


def duration(info):
    try:
        return float(info["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        return None


# --- the queue: one JSON file per job, so writes are atomic ----------------

def enqueue(queue_dir, path, settings):
    os.makedirs(queue_dir, exist_ok=True)
    name = f"{time.time():.6f}-{os.getpid()}.json"
    tmp = os.path.join(queue_dir, "." + name)
    with open(tmp, "w") as f:
        json.dump({"path": path, "settings": settings.to_dict()}, f)
    os.replace(tmp, os.path.join(queue_dir, name))
    return name


def jobs(queue_dir):
    """Queued job files, oldest first."""
    try:
        names = sorted(n for n in os.listdir(queue_dir) if n.endswith(".json") and not n.startswith("."))
    except FileNotFoundError:
        return []
    return [os.path.join(queue_dir, n) for n in names]


def load_job(job_file):
    with open(job_file) as f:
        d = json.load(f)
    return d["path"], Settings(**d.get("settings", {}))


# --- running one job ----------------------------------------------------------

class Conversion:
    """One conversion. Call step() regularly; it returns None while running,
    then "done" | "failed" | "skipped". pause()/resume() stop and continue the
    encoder (SIGSTOP/SIGCONT); cancel() stops it and removes the partial file."""

    def __init__(self, src, settings, ffmpeg="ffmpeg", ffprobe="ffprobe", log=print):
        self.src, self.settings, self.log = src, settings, log
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self.part = os.path.splitext(src)[0] + PART
        self.dest = output_path(src)
        self.proc = None
        self.paused = False
        self.progress = 0.0           # 0..1
        self.result = None
        self.error = None
        self._src_info = None
        self._start()

    def _start(self):
        if not os.path.exists(self.src):
            self.result, self.error = "skipped", "source is gone"
            return
        if os.path.exists(self.dest):
            self.result, self.error = "skipped", "already converted"
            return
        try:
            self._src_info = probe(self.ffprobe, self.src)
            cmd = plan(self.src, self._src_info, self.settings, self.ffmpeg)
        except (OSError, subprocess.CalledProcessError, ValueError) as e:
            self.result, self.error = "failed", f"probe: {e}"
            return
        self.log("convert: " + " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     stdin=subprocess.DEVNULL, preexec_fn=lambda: os.nice(19))
        os.set_blocking(self.proc.stdout.fileno(), False)
        self._total = duration(self._src_info)
        self._buf = b""

    def _read_progress(self):
        try:
            data = self.proc.stdout.read()
        except (OSError, ValueError):
            return
        if not data:
            return
        self._buf += data
        *lines, self._buf = self._buf.split(b"\n")
        for line in lines:
            if line.startswith(b"out_time_us=") and self._total:
                try:
                    self.progress = min(1.0, int(line[12:]) / 1e6 / self._total)
                except ValueError:
                    pass

    def pause(self):
        if self.proc and not self.paused and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGSTOP)
            self.paused = True

    def resume(self):
        if self.proc and self.paused:
            self.proc.send_signal(signal.SIGCONT)
            self.paused = False

    def cancel(self):
        if self.proc and self.proc.poll() is None:
            self.resume()
            self.proc.kill()
            self.proc.wait()
        self._close_pipes()
        self._remove_part()

    def _close_pipes(self):
        if self.proc:
            for pipe in (self.proc.stdout, self.proc.stderr):
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass

    def _remove_part(self):
        try:
            os.remove(self.part)
        except OSError:
            pass

    def step(self):
        if self.result:
            return self.result
        self._read_progress()
        if self.proc.poll() is None:
            return None
        self._read_progress()
        err = self.proc.stderr.read().decode(errors="replace").strip()
        self._close_pipes()
        if self.proc.returncode != 0:
            self._remove_part()
            self.result, self.error = "failed", f"ffmpeg exited {self.proc.returncode}: {err[-300:]}"
            return self.result
        self.result = self._verify_and_finish()
        return self.result

    def _verify_and_finish(self):
        try:
            out = duration(probe(self.ffprobe, self.part))
        except (OSError, subprocess.CalledProcessError, ValueError) as e:
            self._remove_part()
            self.error = f"output unreadable: {e}"
            return "failed"
        src = duration(self._src_info)
        if out is None or src is None or abs(out - src) > DURATION_TOLERANCE_S:
            self._remove_part()
            self.error = f"output is {out} s, source {src} s"
            return "failed"
        os.replace(self.part, self.dest)
        self.log(f"converted {self.src} -> {self.dest} ({out:.1f} s)")
        if self.settings.delete_source:
            try:
                os.remove(self.src)
                self.log(f"deleted {self.src} (conversion verified)")
            except OSError as e:
                self.log(f"could not delete {self.src}: {e}")
        return "done"


class Worker:
    """The service's loop body: call tick() every couple of seconds.

    is_busy() -> True while Kodi plays video or a FireWire Live session runs:
    the running conversion is paused (SIGSTOP) and no new one starts. Jobs
    that fail are moved to queue_dir/failed so they don't block the queue."""

    def __init__(self, queue_dir, is_busy, log=print, notify=lambda msg: None,
                 make_conversion=None):
        self.queue_dir, self.is_busy, self.log, self.notify = queue_dir, is_busy, log, notify
        self.make_conversion = make_conversion or (
            lambda src, settings: Conversion(src, settings, log=log))
        self.current = None            # (job_file, Conversion)

    def tick(self):
        busy = self.is_busy()
        if self.current:
            job, conv = self.current
            if busy:
                if not conv.paused:
                    self.log(f"pausing conversion of {conv.src} ({conv.progress * 100:.0f}%)")
                conv.pause()
                return
            if conv.paused:
                self.log(f"resuming conversion of {conv.src}")
            conv.resume()
            result = conv.step()
            if result is None:
                return
            self._finish(job, conv, result)
            self.current = None
        if busy:
            return
        for job in jobs(self.queue_dir):
            try:
                src, settings = load_job(job)
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.log(f"bad job {job}: {e}")
                self._shelve(job)
                continue
            self.log(f"converting {src} to {settings.codec}")
            conv = self.make_conversion(src, settings)
            self.current = (job, conv)
            if conv.result:                # skipped or failed straight away
                self._finish(job, conv, conv.result)
                self.current = None
                continue
            return

    def _finish(self, job, conv, result):
        name = os.path.basename(conv.src)
        if result == "done":
            self._remove(job)
            if not self.is_busy():
                self.notify(f"Converted {name}")
        elif result == "skipped":
            self.log(f"skipped {conv.src}: {conv.error}")
            self._remove(job)
        else:
            self.log(f"conversion failed for {conv.src}: {conv.error}")
            self._shelve(job)
            if not self.is_busy():
                self.notify(f"Conversion failed: {name}")

    def _remove(self, job):
        try:
            os.remove(job)
        except OSError:
            pass

    def _shelve(self, job):
        failed = os.path.join(self.queue_dir, "failed")
        os.makedirs(failed, exist_ok=True)
        try:
            os.replace(job, os.path.join(failed, os.path.basename(job)))
        except OSError:
            pass

    def stop(self):
        """Kodi is exiting: stop the encoder; the job stays queued."""
        if self.current:
            self.current[1].cancel()
            self.current = None


if __name__ == "__main__":
    src = sys.argv[1]
    s = Settings(codec=sys.argv[2] if len(sys.argv) > 2 else "h264", speed="fast")
    c = Conversion(src, s)
    while c.step() is None:
        print(f"\r{c.progress * 100:5.1f}%", end="", flush=True)
        time.sleep(1)
    print("\n", c.result, c.error or "")
