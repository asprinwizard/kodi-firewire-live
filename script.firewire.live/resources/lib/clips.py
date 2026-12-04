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
else the system time.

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


class _ClipRecorder:
    """Common file handling. open_file(path, meta) -> file-like with write/close."""

    ext = ""

    def __init__(self, folder, log, splitter, on_new_clip=None):
        self.folder, self.log, self.splitter = folder, log, splitter
        self.on_new_clip = on_new_clip or (lambda path, meta, reason: None)
        self.file = None
        self.path = None
        self.clips = 0
        self.error = None
        os.makedirs(folder, exist_ok=True)

    def _new_file(self, meta, reason):
        self._close_file()
        self.path = unique_path(self.folder, clip_name(meta), self.ext)
        self.file = self.open_file(self.path, meta)
        self.clips += 1
        why = f" ({reason})" if reason else ""
        self.log(f"recording to {self.path}{why}"
                 + (f", tape {tc_text(meta.timecode)}" if meta and meta.timecode else ""))
        self.on_new_clip(self.path, meta, reason)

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
        if f is not None:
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

    def __init__(self, folder, log, splitter, on_new_clip=None, use_meta=True):
        super().__init__(folder, log, splitter if use_meta else None, on_new_clip)
        self.use_meta = use_meta

    def open_file(self, path, meta):
        return open(path, "wb", buffering=1024 * 1024)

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
        reason = self.splitter.check(meta) if self.splitter else None
        if self.file is None or reason:
            self._new_file(meta, reason if self.file is not None else None)
        self._write(frame)

    def close(self):
        self._close_file()


class HdvClipRecorder(_ClipRecorder):
    """HDV: GOP-aligned files. make_sink(path, meta) -> file-like (MkvRecorder)."""

    ext = ".mkv"

    def __init__(self, folder, log, splitter, make_sink, demux, on_new_clip=None):
        super().__init__(folder, log, splitter, on_new_clip)
        self.make_sink = make_sink
        self.demux = demux
        self.gop = []             # the GOP being collected: data chunks
        self.gop_metas = []
        self.started = False      # seen a GOP start yet

    def open_file(self, path, meta):
        return self.make_sink(path, meta)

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
            prev = g
        self.gop_metas.extend(m for _, m in metas[mi:])
        if self.started:
            self.gop.append(kept[prev:])
        else:
            self.gop_metas = []

    def _flush_gop(self):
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
            prefix = (self.demux.pat or b"") + (self.demux.pmt or b"")
            data = prefix + data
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
