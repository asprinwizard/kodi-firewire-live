"""Recording with clip splitting (SPEC-0.3 F3).

A new file starts where the tape shows a new recording (scene):
1. the camera's start-of-recording flag (DV REC ST, HDV scene_start), or
2. a timecode jump (more than 1 s, or backwards), as dvgrab -autosplit does, or
3. optionally, a recording date/time gap of more than N seconds.
Never while the tape isn't at normal play speed.

HDV files are cut at GOP starts so each one begins with a clean picture: the
stream is held one GOP (about 0.5 s) before it's written, so a flag seen
anywhere in a GOP can still start the new file at that GOP's beginning.

Files are named from the clip's recording date/time when the tape has one,
else the system time. Optionally an .srt next to each file shows that date and
time while it plays (like dvgrab -srt).

Pre-roll: begin_preroll() ... end_preroll() feeds footage from before Record
was pressed. Nothing is written until end_preroll(), and a clip start inside
the pre-roll drops what came before it, so no stub file of the previous scene.

No Kodi imports. Offline: python3 clips.py FILE.dv|FILE.m2t  (lists the clips)
"""
import os
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tapemeta  # noqa: E402
from tapemeta import TS_PACKET  # noqa: E402

SEQUENCE_HEADER = b"\x00\x00\x01\xb3"   # MPEG-2: starts every GOP in HDV
NAME_FORMAT = "%Y-%m-%d_%H%M%S"


def tc_seconds(tc):
    return tc[0] * 3600 + tc[1] * 60 + tc[2]


def tc_text(tc):
    return "%02d:%02d:%02d:%02d" % tc if tc else "--:--:--:--"


class ClipSplitter:
    """Decides, frame by frame, where a new clip starts. check() returns the
    reason for a split, or None."""

    def __init__(self, date_gap_s=None, tc_jump_s=1):
        self.date_gap_s = date_gap_s
        self.tc_jump_s = tc_jump_s
        self.last_tc = None
        self.last_date = None
        self.last_flag = False

    def check(self, meta):
        if not meta.normal_speed:            # FF/REW/pause frames: never a cut
            return None
        reason = None
        if meta.new_recording and not self.last_flag:
            reason = "scene start"
        self.last_flag = meta.new_recording
        if meta.timecode:
            if self.last_tc:
                d = tc_seconds(meta.timecode) - tc_seconds(self.last_tc)
                if d < 0 or d > self.tc_jump_s:
                    reason = reason or f"timecode {tc_text(self.last_tc)} -> {tc_text(meta.timecode)}"
            self.last_tc = meta.timecode
        if meta.recorded:
            if self.date_gap_s is not None and self.last_date:
                d = (meta.recorded - self.last_date).total_seconds()
                if d < 0 or d > self.date_gap_s:
                    reason = reason or f"recorded {self.last_date} -> {meta.recorded}"
            self.last_date = meta.recorded
        return reason


class HdvDemux:
    """One pass over an HDV transport stream:
    - drops Sony's private streams (Kodi and ffmpeg can't use them),
    - finds GOP starts (video packets with a sequence header),
    - pulls per-frame metadata out of the A1 stream.
    feed(data) -> (kept, gops, metas): kept is the stream without the private
    packets; gops are offsets in kept where a GOP starts; metas are
    (offset in kept, Meta), the offset being where the A1 packet was."""

    def __init__(self):
        self.streams = tapemeta.HdvStreams()
        self.pat = self.pmt = None      # latest, to start each file with
        self._partial = b""

    def feed(self, data):
        if self._partial:
            data = self._partial + data
            self._partial = b""
        usable = len(data) - len(data) % TS_PACKET
        if usable < len(data):
            self._partial = bytes(data[usable:])
        s = self.streams
        out, gops, metas = [], [], []
        size = 0
        drop_from = None                 # copy runs of kept packets, not each one
        run_start = 0
        for off in range(0, usable, TS_PACKET):
            pkt = data[off:off + TS_PACKET]
            if pkt[0] != 0x47:
                continue
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            if pid == 0 or pid == s.pmt_pid or pid == s.a1_pid:
                meta = s.feed(pkt)
                if meta:
                    metas.append((size + (off - run_start if drop_from is None else 0), meta))
                if pid == 0 and pkt[1] & 0x40:
                    self.pat = bytes(pkt)
                elif pid == s.pmt_pid and pkt[1] & 0x40:
                    self.pmt = bytes(pkt)
            if pid in s.private:
                if drop_from is None:
                    out.append(data[run_start:off])
                    size += off - run_start
                    drop_from = off
                continue
            if drop_from is not None:
                run_start, drop_from = off, None
            if pid == s.video_pid and pkt[1] & 0x40 and SEQUENCE_HEADER in pkt:
                gops.append(size + off - run_start)
        if drop_from is None:
            out.append(data[run_start:usable])
        return b"".join(out), gops, metas


PTS_WRAP = 1 << 33


def pes_pts(pkt):
    """PTS (90 kHz) of the PES that starts in this TS packet, or None."""
    if len(pkt) < TS_PACKET or not pkt[1] & 0x40:
        return None
    afc = (pkt[3] >> 4) & 0x3
    p = 4 + (1 + pkt[4] if afc & 0x2 else 0)
    if p + 14 > TS_PACKET or pkt[p:p + 3] != b"\x00\x00\x01" or not pkt[p + 7] & 0x80:
        return None
    b = pkt[p + 9:p + 14]
    return (((b[0] >> 1) & 0x07) << 30) | (b[1] << 22) | ((b[2] >> 1) << 15) | (b[3] << 7) | (b[4] >> 1)


def unique_path(folder, base, ext):
    path, n = os.path.join(folder, base + ext), 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(folder, f"{base}_{n}{ext}")
    return path


def clip_name(meta):
    if meta and meta.recorded:
        return meta.recorded.strftime(NAME_FORMAT)
    return time.strftime(NAME_FORMAT)


def srt_time(seconds):
    ms = int(round(seconds * 1000))
    return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


SRT_FORMAT = "%d %b %Y  %H:%M:%S"


class SrtWriter:
    """Subtitles showing the recording date/time: a cue each time it changes.
    at(seconds, recorded) for each frame or GOP, close(end). Cues are kept in
    memory until open(path) (pre-roll), then written as they finish. No file
    if the clip has no dates."""

    def __init__(self, log=print):
        self.log = log
        self.path = None
        self.cues = []            # finished cues, not yet written
        self.count = 0
        self.current = None       # (start seconds, text)
        self._file = None

    def open(self, path):
        self.path = path
        self._flush()

    def at(self, seconds, recorded):
        text = recorded.strftime(SRT_FORMAT) if recorded else None
        if self.current and self.current[1] == text:
            return
        self._end_cue(seconds)
        if text:
            self.current = (seconds, text)

    def _end_cue(self, seconds):
        if self.current:
            start, text = self.current
            self.current = None
            if seconds > start:
                self.count += 1
                self.cues.append(f"{self.count}\n{srt_time(start)} --> {srt_time(seconds)}\n{text}\n\n")
                self._flush()

    def _flush(self):
        if self.path is None or not self.cues:
            return
        try:
            if self._file is None:
                self._file = open(self.path, "w", encoding="utf-8")
            self._file.write("".join(self.cues))
            self._file.flush()
        except OSError as e:
            self.log(f"subtitles not written: {e}")
            self.path = None
        self.cues = []

    def close(self, seconds):
        self._end_cue(seconds)
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None


class _Held:
    """Stands in for the file during pre-roll."""

    def __init__(self, meta):
        self.meta = meta
        self.chunks = []

    def write(self, data):
        self.chunks.append(data)


class _ClipRecorder:
    """Common file handling. open_file(path, meta) -> file-like with write/close.
    Subclasses track the play position in the file (position()) for the .srt."""

    ext = ""

    def __init__(self, folder, log, splitter, on_new_clip=None, srt=False):
        self.folder, self.log, self.splitter = folder, log, splitter
        self.on_new_clip = on_new_clip or (lambda path, meta, reason: None)
        self.write_srt = srt
        self.srt = None
        self.file = None
        self.path = None
        self.clips = 0
        self.error = None
        self.holding = False
        # When the data starting the current file arrived (clock()): the
        # on-screen clip counter counts from there, not from when the split was
        # decided (HDV: one GOP later).
        self.clock = time.monotonic
        self.clip_since = None
        self._data_since = None
        os.makedirs(folder, exist_ok=True)

    def begin_preroll(self):
        self.holding = True

    def end_preroll(self):
        """Open the file for what was held (if anything) and write it."""
        self.holding = False
        held = self.file
        if isinstance(held, _Held):
            self.file = None
            self._open(held.meta, None, self.srt)
            self._write(b"".join(held.chunks))

    def _new_file(self, meta, reason):
        srt = SrtWriter(self.log) if self.write_srt else None
        if self.holding:
            self.file, self.srt = _Held(meta), srt     # an earlier held clip is dropped
        else:
            self._close_file()
        self._reset_position()
        if not self.holding:
            self._open(meta, reason, srt)

    def _open(self, meta, reason, srt):
        self.path = unique_path(self.folder, clip_name(meta), self.ext)
        self.file = self.open_file(self.path, meta)
        self.srt = srt
        if srt:
            srt.open(os.path.splitext(self.path)[0] + ".srt")
        self.clips += 1
        self.clip_since = self._data_since if self._data_since is not None else self.clock()
        why = f" ({reason})" if reason else ""
        self.log(f"recording to {self.path}{why}"
                 + (f", tape {tc_text(meta.timecode)}" if meta and meta.timecode else ""))
        self.on_new_clip(self.path, meta, reason)

    def _reset_position(self):
        pass

    def position(self):
        return 0.0

    def end_position(self):
        return self.position()

    def _subtitle(self, metas):
        """Before writing footage at the current position."""
        if self.srt:
            for m in metas:
                if m.recorded:
                    self.srt.at(self.position(), m.recorded)
                    return

    def _write(self, data):
        if self.file is None or not data:
            return
        try:
            self.file.write(data)
        except OSError as e:
            self.error = f"recording write failed: {e}"
            self.log(self.error)
            self._close_file()

    def _close_file(self):
        f, path = self.file, self.path
        self.file = None
        if self.srt:
            self.srt.close(self.end_position())
            self.srt = None
        if f is not None and not isinstance(f, _Held):
            self.close_file(f, path)

    def close_file(self, f, path):
        try:
            f.close()
        except OSError:
            pass
        self.log(f"recording closed: {path}")


class DvClipRecorder(_ClipRecorder):
    """Raw .dv files, split per frame. Frames not at normal speed (pause, FF,
    REW) aren't written. use_meta=False: the frames' packs aren't the tape's
    (ffmpeg's dv muxer writes its own), so no splitting and system-time names."""

    ext = ".dv"

    def __init__(self, folder, log, splitter, on_new_clip=None, use_meta=True, srt=False):
        # Without trusted packs there are no dates, so never an .srt.
        super().__init__(folder, log, splitter if use_meta else None, on_new_clip, srt)
        self.use_meta = use_meta
        self.frames = 0
        self.frame_s = 0.04

    def open_file(self, path, meta):
        return open(path, "wb", buffering=1024 * 1024)

    def _reset_position(self):
        self.frames = 0

    def position(self):
        return self.frames * self.frame_s

    def feed_frame(self, frame):
        if self.error:
            return
        if not self.use_meta:
            if self.file is None:
                self._new_file(None, None)
            self._write(frame)
            return
        meta = tapemeta.dv_meta(frame)
        if not meta.normal_speed:
            return
        self._data_since = self.clock()
        reason = self.splitter.check(meta) if self.splitter else None
        if self.file is None or reason:
            self._new_file(meta, reason if self.file is not None else None)
        self.frame_s = 0.04 if len(frame) >= 144000 else 1001 / 30000
        self._subtitle((meta,))
        self.frames += 1
        self._write(frame)

    def close(self):
        self._close_file()


class HdvClipRecorder(_ClipRecorder):
    """HDV: GOP-aligned files. make_sink(path, meta) -> file-like (MkvRecorder)."""

    ext = ".mkv"

    def __init__(self, folder, log, splitter, make_sink, demux, on_new_clip=None, srt=False):
        super().__init__(folder, log, splitter, on_new_clip, srt)
        self.make_sink = make_sink
        self.demux = demux
        self.gop = []             # the GOP being collected: data chunks
        self.gop_metas = []
        self.started = False      # seen a GOP start yet
        self.gop_since = None     # when the GOP being collected started arriving
        self._reset_position()

    def open_file(self, path, meta):
        return self.make_sink(path, meta)

    # Position in the file, from the PTS of each GOP's first picture. A jump
    # (tape dropout, JVC) counts as one usual GOP, as TimestampFixer closes it.
    def _reset_position(self):
        self.pos = 0.0
        self.last_pts = None
        self.gop_s = 0.48

    def position(self):
        return self.pos

    def end_position(self):
        return self.pos + (self.gop_s if self.last_pts is not None else 0)

    def _advance(self, gop_start):
        pts = pes_pts(gop_start)
        if pts is None:
            return
        if self.last_pts is not None:
            d = ((pts - self.last_pts) % PTS_WRAP) / 90000
            if 0 < d <= 2:
                self.gop_s = d
            self.pos += self.gop_s
        self.last_pts = pts

    def feed(self, kept, gops, metas):
        """The output of HdvDemux.feed()."""
        if self.error:
            return
        # Metadata belongs to the GOP it arrives in. (Whether a camera sends a
        # scene's first A1 packet before or after its first sequence header is
        # checked at T2.)
        prev, mi = 0, 0
        for g in gops:
            # <=: an A1 packet just before a GOP start arrived in the GOP before.
            while mi < len(metas) and metas[mi][0] <= g:
                self.gop_metas.append(metas[mi][1])
                mi += 1
            if self.started:
                self.gop.append(kept[prev:g])
                self._flush_gop()
            else:
                self.gop_metas = []       # before the first GOP: not recorded
            self.started = True
            self.gop_since = self.clock()
            prev = g
        self.gop_metas.extend(m for _, m in metas[mi:])
        if self.started:
            self.gop.append(kept[prev:])
        else:
            self.gop_metas = []

    def _flush_gop(self):
        self._data_since = self.gop_since
        data = b"".join(self.gop)
        metas, self.gop, self.gop_metas = self.gop_metas, [], []
        if not data:
            return
        reason = None
        for m in metas:
            r = self.splitter.check(m) if self.splitter else None
            reason = reason or r
        first = metas[0] if metas else None
        if self.file is None or reason:
            self._new_file(first, reason if self.file is not None else None)
            self._advance(data[:TS_PACKET])
            prefix = (self.demux.pat or b"") + (self.demux.pmt or b"")
            self._subtitle(metas)
            self._write(prefix + data)
            return
        self._advance(data[:TS_PACKET])
        self._subtitle(metas)
        self._write(data)

    def close(self):
        """Write the GOP in hand, then close the file."""
        if self.started and self.gop:
            self._flush_gop()
        self._close_file()


def list_clips(path, date_gap_s=None):
    """Offline: [(byte offset, reason, Meta)] for each clip start in a raw
    .dv or HDV .m2t file."""
    out = []
    splitter = ClipSplitter(date_gap_s)
    with open(path, "rb") as f:
        head = f.read(4)
        f.seek(0)
        if head[:1] == b"\x47":
            demux, pos, first = HdvDemux(), 0, True
            while True:
                chunk = f.read(TS_PACKET * 64)
                if not chunk:
                    break
                _, _, metas = demux.feed(chunk)
                for _, m in metas:
                    r = splitter.check(m)
                    if first or r:
                        out.append((pos, "start" if first else r, m))
                        first = False
                pos += len(chunk)
        else:
            size = tapemeta.dv_frame_size(head)
            pos = 0
            while True:
                frame = f.read(size)
                if len(frame) < size:
                    break
                m = tapemeta.dv_meta(frame)
                r = splitter.check(m)
                if pos == 0 or r:
                    out.append((pos, "start" if pos == 0 else r, m))
                pos += size
    return out


if __name__ == "__main__":
    for off, reason, m in list_clips(sys.argv[1]):
        print(f"{off:>12}  {tc_text(m.timecode)}  {str(m.recorded or '-'):<20}  {reason}")
