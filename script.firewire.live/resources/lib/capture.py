"""Receive from the camera, feed Kodi over loopback UDP, and record.

Two receivers, same interface (see Capture):
- DvgrabCapture (0.4, preferred): dvgrab -noavc writes the camera's raw stream
  to stdout: the MPEG-2 TS for HDV, DIF frames for DV. Raw means the tape's
  metadata (timecode, recording date, scene starts) is there for clip
  splitting, and dvgrab keeps running through pauses and bus resets.
- FfmpegCapture (0.1-0.3): ffmpeg's iec61883 input. HDV comes out re-muxed
  without Sony's metadata stream, so HDV clips aren't split; DV is the same raw
  frames as dvgrab gives.

HDV: the TS goes to Kodi as is (minus Sony's private streams) and, while
     recording, to a stream-copy ffmpeg that writes .mkv. MKV rather than .m2t
     because Kodi trusts its frame rate and switches the display refresh rate
     before playback starts; with .m2t it switches ~4 s in, blanking the screen.
DV:  raw frames are recorded to .dv (lossless) and transcoded to MPEG-2 in TS
     for Kodi.

No Kodi imports, so this can be tested from a shell (see __main__).
"""
import collections
import os
import queue
import shutil
import signal
import sys
import socket
import subprocess
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import clips  # noqa: E402
import tapemeta  # noqa: E402

TS_PACKET = 188
UDP_PAYLOAD = TS_PACKET * 7
DV_HEADER = b"\x1f\x07\x00"    # DIF header block of sequence 0: a frame starts here
# Transcoder warnings that are just tape dropouts: counted, not logged.
NOISE = ("Concealing bitstream errors", "Last message repeated")
DV_TRANSCODE = ["-c:v", "mpeg2video", "-q:v", "2", "-flags", "+ildct+ilme",
                "-c:a", "mp2", "-b:a", "256k", "-f", "mpegts"]


PTS_WRAP = 1 << 33          # MPEG timestamps are 33-bit, 90 kHz
TS_GAP = 27000              # 0.3 s: longer than any frame interval, so a jump
REJOIN = 10800              # 0.12 s left where a jump is closed


def _read_ts(b):
    return (((b[0] >> 1) & 0x07) << 30) | (b[1] << 22) | ((b[2] >> 1) << 15) | (b[3] << 7) | (b[4] >> 1)


def _write_ts(buf, at, value):
    value %= PTS_WRAP
    buf[at] = (buf[at] & 0xF0) | ((value >> 29) & 0x0E) | 1
    buf[at + 1] = (value >> 22) & 0xFF
    buf[at + 2] = ((value >> 14) & 0xFE) | 1
    buf[at + 3] = (value >> 7) & 0xFF
    buf[at + 4] = ((value << 1) & 0xFE) | 1


def _shift_pcr(buf, at, ticks):
    """PCR base is 33 bits at 90 kHz in the first 33 bits of 6 bytes."""
    b = buf[at:at + 6]
    base = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
    base = (base + ticks) % PTS_WRAP
    buf[at] = (base >> 25) & 0xFF
    buf[at + 1] = (base >> 17) & 0xFF
    buf[at + 2] = (base >> 9) & 0xFF
    buf[at + 3] = (base >> 1) & 0xFF
    buf[at + 4] = ((base & 1) << 7) | (b[4] & 0x7F)


class TimestampFixer:
    """Removes jumps in PES timestamps so a recording plays without freezes.

    Tape playback can jump the camera's PTS forward (JVC HDV 720p: 6-8 s at a
    time) or backward (tape rewound, dropouts). Kept as-is, a player freezes on
    the last frame for the length of the gap. Every stream sees the same jump,
    a few packets apart; the first stream to see it sets the correction and
    the others reuse it, so audio/video sync stays as the camera sent it."""

    def __init__(self):
        self.last = {}        # pid (or ("pcr", pid)) -> last raw timestamp
        self.offset = {}      # pid -> correction applied to its timestamps
        self.delay = {}       # pid -> last normal PTS - DTS (B-frame reorder)
        self.pending = None   # (correction, pids that have taken it)
        self.jumps = 0

    def _correct(self, pid, raw):
        last = self.last.get(pid)
        self.last[pid] = raw
        if last is None:
            if self.pending and pid not in self.pending[1]:
                self.offset[pid] = self.offset.get(pid, 0) + self.pending[0]
                self.pending[1].add(pid)
            return
        d = (raw - last + PTS_WRAP // 2) % PTS_WRAP - PTS_WRAP // 2
        if 0 < d <= TS_GAP:
            return
        # Close the gap but leave REJOIN: the frame before the jump may be
        # displayed after its decode time (B-frame reordering), so landing one
        # frame later could give two frames the same display time.
        change = REJOIN - d
        p = self.pending
        if p and pid not in p[1] and abs(change - p[0]) <= 90000:
            change = p[0]
            p[1].add(pid)
        else:
            self.pending = (change, {pid})
            self.jumps += 1
        self.offset[pid] = self.offset.get(pid, 0) + change

    def process(self, data):
        """data: whole TS packets. Returns them with PTS/DTS rewritten."""
        buf = None
        for off in range(0, len(data) - TS_PACKET + 1, TS_PACKET):
            if data[off] != 0x47:
                continue
            afc = (data[off + 3] >> 4) & 0x3
            pid = ((data[off + 1] & 0x1F) << 8) | data[off + 2]
            if afc & 0x2 and data[off + 4] >= 7 and data[off + 5] & 0x10:   # PCR present
                key = ("pcr", pid)
                b = data[off + 6:off + 11]
                self._correct(key, (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7))
                o = self.offset.get(key, 0)
                if o:
                    if buf is None:
                        buf = bytearray(data)
                    _shift_pcr(buf, off + 6, o)
            if not afc & 0x1 or not data[off + 1] & 0x40:
                continue
            p = off + 4 + (1 + data[off + 4] if afc & 0x2 else 0)
            if p + 14 > off + TS_PACKET or data[p:p + 3] != b"\x00\x00\x01":
                continue
            sid = data[p + 3]
            if not (0xC0 <= sid <= 0xEF):          # audio/video PES only
                continue
            flags = data[p + 7] >> 6
            if not flags & 0x2:
                continue
            has_dts = flags == 0x3 and p + 19 <= off + TS_PACKET
            pts = _read_ts(data[p + 9:p + 14])
            dts = _read_ts(data[p + 14:p + 19]) if has_dts else pts
            if has_dts:
                # The frame just before a jump can carry a display time already on
                # the new timeline; display can't be more than a few frames after
                # decode, so reuse this stream's usual reorder delay.
                delay = (pts - dts) % PTS_WRAP
                if delay > TS_GAP:
                    pts = dts + self.delay.get(pid, 0)
                    fixed_pts = True
                else:
                    self.delay[pid] = delay
                    fixed_pts = False
            self._correct(pid, dts)
            o = self.offset.get(pid, 0)
            if o or (has_dts and fixed_pts):
                if buf is None:
                    buf = bytearray(data)
                _write_ts(buf, p + 9, pts + o)
                if has_dts:
                    _write_ts(buf, p + 14, dts + o)
        return bytes(buf) if buf is not None else data


def mkv_tags(meta):
    """ffmpeg -metadata options: when the clip was recorded and where it starts
    on the tape, so they aren't only in the file name."""
    out = []
    if meta and meta.recorded:
        out += ["-metadata", "DATE_RECORDED=" + meta.recorded.strftime("%Y-%m-%d %H:%M:%S")]
    if meta and meta.timecode:
        out += ["-metadata", "TIMECODE=" + clips.tc_text(meta.timecode)]
    return out


class MkvRecorder:
    """File-like sink: MPEG-TS in, .mkv out via a stream-copy ffmpeg. Writes go
    through a queue so a slow disk or ffmpeg can never stall the live feed."""

    def __init__(self, ffmpeg, path, log, meta=None):
        self.path, self.log, self.failed = path, log, None
        # Video and audio only: the PMT still lists Sony's private streams.
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
               "-f", "mpegts", "-i", "pipe:0", "-map", "0:v", "-map", "0:a?", "-c", "copy"]
        cmd += mkv_tags(meta) + ["-f", "matroska", path]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)
        self.fixer = TimestampFixer()
        self._q = queue.Queue()
        self._writer = threading.Thread(target=self._run, daemon=True)
        self._writer.start()

    def _run(self):
        while True:
            data = self._q.get()
            if data is None:
                break
            if self.failed:
                continue
            try:
                self.proc.stdin.write(self.fixer.process(data))
            except OSError as e:
                self.failed = f"mkv writer: {e}"
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def write(self, data):
        if self.failed:
            raise OSError(self.failed)
        self._q.put(data)

    def close(self):
        """Flush and let ffmpeg finalise the file (index, duration)."""
        self._q.put(None)
        self._writer.join()          # also closes ffmpeg's stdin -> EOF -> it finalises
        err = self.proc.stderr.read()  # returns once ffmpeg exits (loglevel error: tiny)
        self.proc.stderr.close()
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.log("mkv writer did not finish; killed")
            return
        if self.fixer.jumps:
            self.log(f"recording: closed {self.fixer.jumps} timestamp jump(s)")
        if self.proc.returncode:
            self.log(f"mkv writer exited {self.proc.returncode}: {err.decode(errors='replace').strip()}")
        try:
            if os.path.getsize(self.path) == 0:
                os.remove(self.path)
                self.log(f"removed empty recording {self.path}")
        except OSError:
            pass


class Capture:
    """Common part of the receivers.

    Interface used by the supervisor: last_data, alive(), stalled(s),
    stop() -> clean, stderr_tail(), recording, start_recording(folder),
    stop_recording(), error, clips (count of files started)."""

    name = "capture"
    dv_meta_trusted = True        # DV frames carry the tape's own packs

    def __init__(self, ffmpeg, mode, port, log=print, split=True, date_gap_s=None,
                 on_closed=None, preroll_s=0, srt=False):
        self.ffmpeg = ffmpeg
        self.mode = mode
        self.log = log
        self.split = split
        self.date_gap_s = date_gap_s
        self.preroll_s = preroll_s        # footage kept from before Record is pressed
        self.srt = srt                    # .srt with the recording date next to each file
        self._ring = collections.deque()  # (time, chunk or frame) while not recording
        self._dv_format = None
        self.on_closed = on_closed        # on_closed(path): a recording is finished
        self.last_data = None
        self.error = None
        self.clips = 0
        self._rec = None              # clips.HdvClipRecorder / DvClipRecorder
        self._closing = []            # threads finalising .mkv files
        self._lock = threading.Lock()
        self._demux = clips.HdvDemux()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
        # Connected, so a send fails while nothing listens: that tells when Kodi
        # started receiving (for the preview latency).
        self._sock.connect(("127.0.0.1", port))
        self.listening_since = None
        self.noise = 0
        self._stderr = []
        self._clip_base = 0
        self._threads = []
        self._procs = []              # (name, Popen), receiver first

    # --- plumbing --------------------------------------------------------

    def _spawn(self, name, cmd, **kw):
        self.log(f"{name}: " + " ".join(cmd))
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        self._procs.append((name, p))
        self._thread(self._drain_stderr, name, p)
        return p

    def _thread(self, fn, *args):
        t = threading.Thread(target=fn, args=args, daemon=True)
        self._threads.append(t)
        t.start()

    def _drain_stderr(self, name, proc):
        for raw in proc.stderr:
            for line in raw.decode(errors="replace").replace("\r", "\n").splitlines():
                line = line.strip()
                if any(n in line for n in NOISE):
                    self.noise += 1
                    continue
                if line:
                    self._stderr = (self._stderr + [f"{name}: {line}"])[-20:]
                    self.log(f"{name}: {line}")

    def _send(self, data):
        for i in range(0, len(data), UDP_PAYLOAD):
            try:
                self._sock.send(data[i:i + UDP_PAYLOAD])
                if self.listening_since is None:
                    self.listening_since = time.monotonic()
            except ConnectionRefusedError:
                self.listening_since = None    # nobody listening (Kodi not playing)
            except OSError:
                pass  # Kodi catches up from the next PAT

    def _pump_ts(self, stream, record):
        """MPEG-TS from stream -> Kodi, and to the recorder if record (HDV)."""
        while True:
            chunk = stream.read1(65536)
            if not chunk:
                break
            self.last_data = time.monotonic()
            kept, gops, metas = self._demux.feed(chunk)
            if not kept:
                continue
            self._send(kept)
            if record:
                with self._lock:
                    if self._rec is not None:
                        self._rec.feed(kept, gops, metas)
                        self._check_rec()
                    else:
                        self._remember((kept, gops, metas))

    def _frames(self, stream):
        """Whole raw DV frames from stream, resyncing on a frame header."""
        buf = bytearray()
        size = None
        while True:
            chunk = stream.read(65536) if not hasattr(stream, "read1") else stream.read1(65536)
            if not chunk:
                return
            buf += chunk
            while True:
                if size is None:
                    at = buf.find(DV_HEADER)
                    if at < 0 or len(buf) < at + 4:
                        del buf[:max(0, len(buf) - 3)]
                        break
                    del buf[:at]
                    size = tapemeta.dv_frame_size(buf)
                if len(buf) < size:
                    break
                frame = bytes(buf[:size])
                del buf[:size]
                if not frame.startswith(DV_HEADER):
                    size = None                  # lost sync: find the next header
                    continue
                yield frame

    def _record_frame(self, frame):
        if self._dv_format is None and self.dv_meta_trusted:
            self._dv_format = tapemeta.dv_format(frame)
            self.log(f"tape format: {self._dv_format}")
        with self._lock:
            if self._rec is not None:
                self._rec.feed_frame(frame)
                self._check_rec()
            else:
                self._remember(frame)

    def _remember(self, item):
        """Pre-roll, with the lock held: the last preroll_s seconds."""
        if not self.preroll_s:
            return
        now = time.monotonic()
        self._ring.append((now, item))
        while now - self._ring[0][0] > self.preroll_s:
            self._ring.popleft()

    def _check_rec(self):
        """With the lock held, after feeding the recorder."""
        self.clips = self._clip_base + self._rec.clips
        if self._rec.error:
            self.error = self._rec.error
            self._finish(self._rec)
            self._rec = None

    # --- recording -------------------------------------------------------

    def _close_file(self, f, path):
        try:
            f.close()
        except OSError:
            pass
        self.log(f"recording closed: {path}")
        try:
            finished = os.path.getsize(path) > 0       # empty .mkv files are removed
        except OSError:
            finished = False
        if finished and self.on_closed:
            try:
                self.on_closed(path)
            except Exception as e:    # never let a hook break recording
                self.log(f"after-recording hook failed: {e}")

    def _close_async(self, f, path):
        """Finalising an .mkv takes a moment; never hold up the live feed."""
        t = threading.Thread(target=self._close_file, args=(f, path), daemon=True)
        t.start()
        self._closing.append(t)

    def _finish(self, rec):
        rec.close()

    def start_recording(self, folder):
        """Arm recording into folder: the file opens with the next clean start
        (HDV: GOP start, DV: frame at normal speed). Raises OSError if the
        folder can't be made."""
        splitter = clips.ClipSplitter(self.date_gap_s) if self.split else None
        if self.mode == "hdv":
            def sink(path, meta):
                return MkvRecorder(self.ffmpeg, path, self.log, meta)
            rec = clips.HdvClipRecorder(folder, self.log, splitter, sink, self._demux,
                                        srt=self.srt)
            rec.close_file = self._close_async
        else:
            rec = clips.DvClipRecorder(folder, self.log, splitter, use_meta=self.dv_meta_trusted,
                                       srt=self.srt)
            rec.close_file = self._close_file
        with self._lock:
            if self._rec is not None:
                self._finish(self._rec)
            self._clip_base = self.clips
            # Pre-roll: only footage from the last preroll_s seconds, so nothing
            # from before a pause the tape is still in.
            now = time.monotonic()
            held = [item for t, item in self._ring if now - t <= self.preroll_s]
            self._ring.clear()
            rec.begin_preroll()
            for item in held:
                if self.mode == "hdv":
                    rec.feed(*item)
                else:
                    rec.feed_frame(item)
            rec.end_preroll()
            self._rec = rec
            if held:
                self.log(f"pre-roll: {len(held)} {'chunks' if self.mode == 'hdv' else 'frames'}")
            self._check_rec()

    def forget_preroll(self):
        """Not footage now (tape paused or winding): drop the pre-roll."""
        with self._lock:
            self._ring.clear()

    def stop_recording(self):
        with self._lock:
            rec, self._rec = self._rec, None
            if rec is not None:
                self._finish(rec)

    @property
    def recording(self):
        return self._rec is not None

    @property
    def clip_since(self):
        """When the current file's first data arrived (time.monotonic)."""
        rec = self._rec
        return rec.clip_since if rec is not None else None

    # --- lifecycle -------------------------------------------------------

    def alive(self):
        return all(p.poll() is None for _, p in self._procs)

    def stalled(self, seconds):
        ref = self.last_data
        return ref is not None and time.monotonic() - ref > seconds

    def stderr_tail(self):
        return list(self._stderr)

    def _stop_procs(self, timeout):
        """SIGINT the receiver, then end the rest. False if anything was killed."""
        clean = True
        for i, (name, p) in enumerate(self._procs):
            if p.poll() is not None:
                continue
            if i == 0:
                p.send_signal(signal.SIGINT)
            elif p.stdin:
                try:
                    p.stdin.close()
                except OSError:
                    pass
            try:
                p.wait(timeout)
            except subprocess.TimeoutExpired:
                self.log(f"{name} did not exit; killing")
                p.kill()
                p.wait()
                if i == 0:
                    clean = False
        return clean

    def stop(self, timeout=3):
        """Stop the receiver. Returns False if it had to be killed: the camera's
        isochronous connection may then be left open, so the caller should
        reset the bus before reconnecting."""
        clean = self._stop_procs(timeout)
        for t in self._threads:
            t.join(2)
        if self.noise:
            self.log(f"{self.noise} tape dropout warnings from the decoder (not logged)")
        for _, p in self._procs:
            for pipe in (p.stdout, p.stderr, p.stdin):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
        self.stop_recording()
        for t in self._closing:
            t.join(35)
        self._sock.close()
        return clean


class FfmpegCapture(Capture):
    name = "ffmpeg"
    dv_meta_trusted = False       # its dv muxer rewrites the packs (dates of 2070)

    def __init__(self, ffmpeg, mode, port, guid="", log=print, input_args=None, **kw):
        super().__init__(ffmpeg, mode, port, log, **kw)
        if input_args is None:
            input_args = ["-f", "iec61883", "-dvtype", mode]
            if guid:
                input_args += ["-dvguid", guid]
            input_args += ["-i", "auto"]
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning"] + input_args
        if mode == "hdv":
            cmd += ["-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "mpegts", "pipe:1"]
            p = self._spawn("ffmpeg", cmd, stdin=subprocess.DEVNULL)
            self._thread(self._pump_ts, p.stdout, True)
        else:
            dv_read, dv_write = os.pipe()
            cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "dv", f"pipe:{dv_write}",
                    "-map", "0:v:0", "-map", "0:a:0?"] + DV_TRANSCODE + ["pipe:1"]
            p = self._spawn("ffmpeg", cmd, stdin=subprocess.DEVNULL, pass_fds=(dv_write,))
            os.close(dv_write)
            self._thread(self._pump_ts, p.stdout, False)
            self._thread(self._pump_dv, os.fdopen(dv_read, "rb", buffering=0))

    def _pump_dv(self, stream):
        with stream:
            for frame in self._frames(stream):
                self._record_frame(frame)


class DvgrabCapture(Capture):
    """dvgrab -noavc: never touches the tape transport; keeps the FireWire
    connection through pauses (it just waits) and re-makes it after a bus
    reset. Caveat: stopped before any data arrives, it resets the bus itself
    (HDV), which is harmless."""

    name = "dvgrab"
    QUEUE_FRAMES = 25                 # DV frames buffered for the transcoder

    def __init__(self, ffmpeg, mode, port, guid="", log=print, dvgrab="dvgrab",
                 receiver_cmd=None, **kw):
        super().__init__(ffmpeg, mode, port, log, **kw)
        if receiver_cmd is None:
            receiver_cmd = [dvgrab, "-noavc", "-format", "hdv" if mode == "hdv" else "raw"]
            if guid:
                receiver_cmd += ["-guid", guid]
            receiver_cmd += ["-"]
        p = self._spawn("dvgrab", receiver_cmd, stdin=subprocess.DEVNULL)
        if mode == "hdv":
            self._thread(self._pump_ts, p.stdout, True)
        else:
            cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning",
                   "-f", "dv", "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0?"] \
                + DV_TRANSCODE + ["pipe:1"]
            t = self._spawn("transcode", cmd, stdin=subprocess.PIPE)
            self._q = queue.Queue(self.QUEUE_FRAMES)
            self._thread(self._pump_ts, t.stdout, False)
            self._thread(self._feed_transcoder, t.stdin)
            self._thread(self._pump_dv, p.stdout)

    def _pump_dv(self, stream):
        """dvgrab must be read promptly: it drops frames it can't write within
        20 ms. So frames go to the transcoder through a queue, dropped if full."""
        for frame in self._frames(stream):
            self.last_data = time.monotonic()
            self._record_frame(frame)
            try:
                self._q.put_nowait(frame)
            except queue.Full:
                pass
        self._q.put(None)

    def _feed_transcoder(self, stdin):
        while True:
            frame = self._q.get()
            if frame is None:
                break
            try:
                stdin.write(frame)
            except OSError:
                break
        try:
            stdin.close()
        except OSError:
            pass


class Receivers:
    """Makes the capture for a mode. setting: "auto" (dvgrab if installed),
    "dvgrab" or "ffmpeg". In auto, if two dvgrab captures running ended without
    receiving anything (exited with an error, or were given up on by the
    supervisor), ffmpeg is used for the rest of the session. A dvgrab that waits
    through a stopped tape isn't ended, so it doesn't count."""

    MAX_DVGRAB_FAILURES = 2

    def __init__(self, ffmpeg, port, guid="", log=print, setting="auto", dvgrab=None,
                 split=True, date_gap_s=None, on_closed=None, preroll_s=0, srt=False,
                 make_dvgrab=None, make_ffmpeg=None):
        self.log = log
        self.setting = setting
        self.dvgrab = dvgrab or shutil.which("dvgrab")
        kw = dict(split=split, date_gap_s=date_gap_s, on_closed=on_closed,
                  preroll_s=preroll_s, srt=srt)
        self.make_dvgrab = make_dvgrab or (lambda mode: DvgrabCapture(
            ffmpeg, mode, port, guid, log, dvgrab=self.dvgrab, **kw))
        self.make_ffmpeg = make_ffmpeg or (lambda mode: FfmpegCapture(
            ffmpeg, mode, port, guid, log, **kw))
        self.failures = 0
        self.last = None
        self.last_was_dvgrab = False

    def use_dvgrab(self):
        if self.setting == "ffmpeg" or not self.dvgrab:
            return False
        return self.setting == "dvgrab" or self.failures < self.MAX_DVGRAB_FAILURES

    def __call__(self, mode):
        last = self.last
        if last is not None and self.last_was_dvgrab:
            if last.last_data is None:
                self.failures += 1
                if self.setting == "auto" and self.failures == self.MAX_DVGRAB_FAILURES:
                    self.log("dvgrab received nothing twice; using ffmpeg (no clip splitting)")
            else:
                self.failures = 0
        self.last_was_dvgrab = self.use_dvgrab()
        self.last = (self.make_dvgrab if self.last_was_dvgrab else self.make_ffmpeg)(mode)
        return self.last


if __name__ == "__main__":
    # Offline: python3 capture.py ffmpeg|cat hdv|dv INPUT_FILE PORT REC_FOLDER SECONDS
    #   ffmpeg: replays the file through ffmpeg (-re), like the 0.3 receiver
    #   cat:    pipes the raw file in as dvgrab would (no pacing)
    kind, mode, src, port, folder, secs = sys.argv[1:7]
    if kind == "ffmpeg":
        cap = FfmpegCapture("ffmpeg", mode, int(port), input_args=["-re", "-i", src])
    else:
        cap = DvgrabCapture("ffmpeg", mode, int(port), receiver_cmd=["cat", src])
    cap.start_recording(folder)
    time.sleep(float(secs))
    cap.stop_recording()
    print("alive:", cap.alive(), "clean stop:", cap.stop(), "clips:", cap.clips)
