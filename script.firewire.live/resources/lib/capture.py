"""Run ffmpeg against the camera, feed Kodi over loopback UDP, and record.

HDV: ffmpeg stream-copies the camera's MPEG-2 TS to stdout. That same TS goes
     to Kodi and, while recording, to a second ffmpeg that re-wraps it as .mkv
     (stream copy: bit-identical video/audio). MKV rather than .m2t because Kodi
     trusts its frame rate and switches the display refresh rate before playback
     starts; with .m2t it switches ~4 s in, blanking the screen.
DV:  ffmpeg writes two outputs: raw DV frames on a second pipe (recorded to a
     .dv file, lossless) and an MPEG-2 transcode in TS on stdout (for Kodi).

No Kodi imports, so this can be tested from a shell (see __main__).
"""
import os
import queue
import signal
import sys
import socket
import subprocess
import threading
import time

TS_PACKET = 188
UDP_PAYLOAD = TS_PACKET * 7
DV_FRAME_625 = 144000  # PAL / 50 Hz
DV_FRAME_525 = 120000  # NTSC / 60 Hz
SEQUENCE_HEADER = b"\x00\x00\x01\xb3"   # MPEG-2: starts every GOP in HDV


def _ts_payload(pkt):
    afc = (pkt[3] >> 4) & 0x3
    if not afc & 0x1:
        return b""
    start = 4 + (1 + pkt[4] if afc & 0x2 else 0)
    return pkt[start:]


def _psi_section(pkt):
    payload = _ts_payload(pkt)
    if not payload:
        return b""
    return payload[1 + payload[0]:]  # skip pointer_field


class TsStartGate:
    """Finds a clean place to start a .m2t recording: the first video packet that
    begins a frame with an MPEG-2 sequence header (i.e. a new GOP). The latest
    PAT and PMT are written first so the file is self-describing from byte 0."""

    def __init__(self):
        self.pat = self.pmt = None
        self.pmt_pid = self.video_pid = None

    @property
    def ready(self):
        return self.video_pid is not None

    def scan(self, data, find_start):
        """Track PAT/PMT in data (whole TS packets). If find_start, return the
        offset of a clean start point in data, or None."""
        for off in range(0, len(data), TS_PACKET):
            pkt = data[off:off + TS_PACKET]
            if pkt[0] != 0x47 or not pkt[1] & 0x40:   # sync byte, payload_unit_start
                continue
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            if pid == 0:
                sec = _psi_section(pkt)
                for i in range(8, min(len(sec), 3 + ((sec[1] & 0x0F) << 8 | sec[2])) - 4, 4):
                    if (sec[i] << 8 | sec[i + 1]) != 0:   # skip the network PID entry
                        self.pat, self.pmt_pid = pkt, (sec[i + 2] & 0x1F) << 8 | sec[i + 3]
                        break
            elif pid == self.pmt_pid:
                sec = _psi_section(pkt)
                end = min(len(sec), 3 + ((sec[1] & 0x0F) << 8 | sec[2])) - 4
                i = 12 + ((sec[10] & 0x0F) << 8 | sec[11])
                while i + 5 <= end:
                    if sec[i] in (0x01, 0x02):           # MPEG-1/2 video
                        self.pmt, self.video_pid = pkt, (sec[i + 1] & 0x1F) << 8 | sec[i + 2]
                        break
                    i += 5 + ((sec[i + 3] & 0x0F) << 8 | sec[i + 4])
            elif find_start and pid == self.video_pid and self.pat and SEQUENCE_HEADER in pkt:
                return off
        return None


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


class MkvRecorder:
    """File-like sink: MPEG-TS in, .mkv out via a stream-copy ffmpeg. Writes go
    through a queue so a slow disk or ffmpeg can never stall the live feed."""

    def __init__(self, ffmpeg, path, log):
        self.path, self.log, self.failed = path, log, None
        self.proc = subprocess.Popen(
            [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
             "-f", "mpegts", "-i", "pipe:0", "-map", "0", "-c", "copy", "-f", "matroska", path],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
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
    def __init__(self, ffmpeg, mode, port, guid="", log=print, input_args=None):
        self.ffmpeg = ffmpeg
        self.mode = mode
        self._closing = []        # threads finalising .mkv files
        self.log = log
        self.last_data = None
        self.error = None
        self._rec = None          # open file object while recording
        self._rec_path = None
        self._rec_started = False  # HDV: waiting for a GOP start before writing
        self._gate = TsStartGate()
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
        self._dest = ("127.0.0.1", port)
        self._stderr = []

        if input_args is None:
            input_args = ["-f", "iec61883", "-dvtype", mode]
            if guid:
                input_args += ["-dvguid", guid]
            input_args += ["-i", "auto"]
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning"] + input_args

        dv_read = None
        pass_fds = ()
        if mode == "hdv":
            cmd += ["-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "mpegts", "pipe:1"]
        else:
            dv_read, dv_write = os.pipe()
            pass_fds = (dv_write,)
            cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "dv", f"pipe:{dv_write}",
                    "-map", "0:v:0", "-map", "0:a:0?",
                    "-c:v", "mpeg2video", "-q:v", "2", "-flags", "+ildct+ilme",
                    "-c:a", "mp2", "-b:a", "256k", "-f", "mpegts", "pipe:1"]

        log("ffmpeg: " + " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, pass_fds=pass_fds)
        threads = [self._pump_ts, self._drain_stderr]
        if dv_read is not None:
            os.close(dv_write)
            self._dv = os.fdopen(dv_read, "rb", buffering=0)
            threads.append(self._pump_dv)
        self._threads = [threading.Thread(target=t, daemon=True) for t in threads]
        for t in self._threads:
            t.start()

    # --- pumps -----------------------------------------------------------

    def _pump_ts(self):
        """stdout (MPEG-TS) -> UDP to Kodi, and to the .m2t file in HDV mode."""
        buf = bytearray()
        out = self.proc.stdout
        while True:
            chunk = out.read1(65536)
            if not chunk:
                break
            self.last_data = time.monotonic()
            buf += chunk
            usable = len(buf) - len(buf) % TS_PACKET
            if not usable:
                continue
            data = bytes(buf[:usable])
            del buf[:usable]
            for i in range(0, usable, UDP_PAYLOAD):
                try:
                    self._sock.sendto(data[i:i + UDP_PAYLOAD], self._dest)
                except OSError:
                    pass  # nobody listening yet; Kodi catches up from the next PAT
            if self.mode == "hdv":
                self._write_ts(data)

    def _pump_dv(self):
        """Raw DV pipe -> .dv file, written in whole frames so files start cleanly."""
        buf = bytearray()
        frame = None
        while True:
            chunk = self._dv.read(65536)
            if not chunk:
                break
            buf += chunk
            if frame is None and len(buf) >= 4:
                # DIF header block byte 3, bit 7 (DSF): 1 = 625/50, 0 = 525/60
                frame = DV_FRAME_625 if buf[3] & 0x80 else DV_FRAME_525
            if frame is None or len(buf) < frame:
                continue
            usable = len(buf) - len(buf) % frame
            data = bytes(buf[:usable])
            del buf[:usable]
            self._write(data)

    def _drain_stderr(self):
        for line in self.proc.stderr:
            line = line.decode(errors="replace").rstrip()
            self._stderr = (self._stderr + [line])[-20:]
            self.log("ffmpeg: " + line)

    # --- recording -------------------------------------------------------

    def _write_ts(self, data):
        with self._lock:
            recording = self._rec is not None
            if recording and not self._rec_started:
                off = self._gate.scan(data, find_start=True)
                if off is None:
                    return
                self._rec_started = True
                self.log("recording: GOP start found, writing")
                data = self._gate.pat + self._gate.pmt + data[off:]
            elif not self._gate.ready:
                self._gate.scan(data, find_start=False)
                return
        if recording:
            self._write(data)

    def _write(self, data):
        with self._lock:
            if self._rec is None:
                return
            try:
                self._rec.write(data)
            except OSError as e:
                self.error = f"recording write failed: {e}"
                self.log(self.error)
                self._close_rec()

    def _close_rec(self):
        rec, path = self._rec, self._rec_path
        self._rec = None
        self._rec_path = None
        if rec is None:
            return

        def finish():
            try:
                rec.close()
            except OSError:
                pass
            self.log(f"recording closed: {path}")

        if isinstance(rec, MkvRecorder):
            # Finalising takes a moment; don't hold up the live feed for it.
            t = threading.Thread(target=finish, daemon=True)
            t.start()
            self._closing.append(t)
        else:
            finish()

    def start_recording(self, folder):
        """Open a new file in folder; returns its path. Raises OSError on failure."""
        ext = ".mkv" if self.mode == "hdv" else ".dv"
        os.makedirs(folder, exist_ok=True)
        base = os.path.join(folder, time.strftime("%Y-%m-%d_%H%M%S"))
        path, n = base + ext, 1
        while os.path.exists(path):
            n += 1
            path = f"{base}_{n}{ext}"
        if self.mode == "hdv":
            f = MkvRecorder(self.ffmpeg, path, self.log)
        else:
            f = open(path, "wb", buffering=1024 * 1024)
        with self._lock:
            self._close_rec()
            self._rec, self._rec_path = f, path
            self._rec_started = False
        self.log(f"recording to {path}")
        return path

    def stop_recording(self):
        with self._lock:
            self._close_rec()

    @property
    def recording(self):
        return self._rec is not None

    # --- lifecycle -------------------------------------------------------

    def alive(self):
        return self.proc.poll() is None

    def stalled(self, seconds):
        ref = self.last_data
        return ref is not None and time.monotonic() - ref > seconds

    def stderr_tail(self):
        return list(self._stderr)

    def stop(self, timeout=3):
        """Stop ffmpeg. Returns False if it had to be killed: the camera's
        isochronous connection may then be left open, so the caller should
        reset the bus before reconnecting."""
        clean = True
        if self.alive():
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.log("ffmpeg did not exit on SIGINT; killing")
                self.proc.kill()
                self.proc.wait()
                clean = False
        for t in self._threads:
            t.join(2)
        self.stop_recording()
        for t in self._closing:
            t.join(35)
        self._sock.close()
        return clean


if __name__ == "__main__":
    # Offline test: python3 capture.py hdv|dv INPUT_FILE PORT REC_FOLDER SECONDS
    mode, src, port, folder, secs = sys.argv[1:6]
    cap = Capture("ffmpeg", mode, int(port), input_args=["-re", "-i", src])
    time.sleep(1)
    print("recording:", cap.start_recording(folder))
    time.sleep(float(secs))
    cap.stop_recording()
    print("alive:", cap.alive(), "clean stop:", cap.stop())
