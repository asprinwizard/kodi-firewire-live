"""Tape metadata parsing and clip splitting, on synthetic DV frames and HDV
packets built to the layouts in IEC 61834 / dvgrab (see tapemeta.py).
Golden files from real tapes (SPEC-0.3 T2) are the real check."""
import datetime
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "script.firewire.live",
                                "resources", "lib"))
import clips  # noqa: E402
import tapemeta  # noqa: E402
from tapemeta import Meta  # noqa: E402


def bcd(n):
    return (n // 10) << 4 | n % 10


# --- DV builders ------------------------------------------------------------

def dv_frame(pal=True, tc=None, recorded=None, rec_st=False, speed=0x20, seq=0, apt=0,
             marker=0):
    size = 144000 if pal else 120000
    f = bytearray(b"\xff" * size)
    f[0:3] = b"\x1f\x07\x00"              # DIF header block, sequence 0
    f[3] = 0x80 if pal else 0x00
    f[4] = apt
    f[100] = marker                      # lets tests tell frames apart
    base = seq * 150 * 80
    if tc:
        h, m, s, fr = tc
        at = base + 1 * 80 + 3 + 2 * 8 + 3           # subcode block 1, pack 2
        f[at:at + 5] = bytes([0x13, bcd(fr), bcd(s), bcd(m), bcd(h)])
    if recorded:
        at = base + 4 * 80 + 3 + 7 * 5               # VAUX block 4, packs 7 and 8
        f[at:at + 5] = bytes([0x62, 0xFF, bcd(recorded.day), bcd(recorded.month),
                              bcd(recorded.year % 100)])
        f[at + 5:at + 10] = bytes([0x63, 0xFF, bcd(recorded.second), bcd(recorded.minute),
                                   bcd(recorded.hour)])
    at = base + (6 + 2 * 16) * 80 + 3                # audio block 38: AAUX source control
    f[at:at + 5] = bytes([0x51, 0xFF, 0x00 if rec_st else 0x80, speed, 0xFF])
    return bytes(f)


# --- HDV builders -----------------------------------------------------------

PMT_PID, VIDEO, AUDIO, A0, A1 = 0x100, 0x101, 0x102, 0x103, 0x104


def ts(pid, payload, start=False):
    hdr = bytes([0x47, (0x40 if start else 0) | pid >> 8, pid & 0xFF, 0x10])
    return (hdr + payload + b"\xff" * 184)[:188]


def pat():
    sec = bytes([0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xE0 | PMT_PID >> 8, PMT_PID & 0xFF,
                 0, 0, 0, 0])
    return ts(0, b"\x00" + sec, start=True)


def pmt():
    entries = b"".join(bytes([t, 0xE0 | p >> 8, p & 0xFF, 0xF0, 0])
                       for t, p in ((0x02, VIDEO), (0x03, AUDIO), (0xA0, A0), (0xA1, A1)))
    body = bytes([0, 1, 0xC1, 0, 0, 0xE0 | VIDEO >> 8, VIDEO & 0xFF, 0xF0, 0]) + entries
    sec = bytes([0x02, 0xB0, len(body) + 4]) + body + b"\0\0\0\0"
    return ts(PMT_PID, b"\x00" + sec, start=True)


def set_bits(buf, off, n, value):
    for i in range(n):
        bit = (value >> (n - 1 - i)) & 1
        byte, shift = (off + i) // 8, 7 - (off + i) % 8
        buf[byte] = (buf[byte] & ~(1 << shift)) | (bit << shift)


def a1(tc=(1, 2, 3, 4), recorded=datetime.datetime(2007, 6, 14, 10, 15, 3), scene=False):
    d = bytearray(60)
    h, m, s, f = tc
    for off, n, v in ((322, 6, h), (313, 7, m), (305, 7, s), (298, 6, f),
                      (352, 8, recorded.year - 2000), (347, 5, recorded.month),
                      (338, 6, recorded.day), (386, 6, recorded.hour),
                      (377, 7, recorded.minute), (369, 7, recorded.second)):
        set_bits(d, off, n, bcd(v))
    set_bits(d, 394, 1, 0 if scene else 1)
    return ts(A1, b"\x00" + bytes(d), start=True)


REAL_A1 = (
    "4748113d3e00" + "ff" * 61 +
    "000001bf00734439ccec0403010d5306107fc505004316a00538043324f400c00146046307e1d4"
    "97c0ffc3f226ff94d9d110ffffffffffffffffffffffffffffff01000000004a0f70d0411fff71"
    "ff7fffff7fffff38814b0f70d0411fff71ff7fffff7fffff3881490f70d0411fff71ff7fffff7f"
    "ffff3881")


def gop_start(marker=0):
    return ts(VIDEO, bytes([0, 0, 1, 0xE0, 0, 0, 0x80, 0, 0, marker]) + clips.SEQUENCE_HEADER,
              start=True)


def video(marker=0):
    return ts(VIDEO, bytes([marker]) * 4)


def gop(marker, frames=3):
    return gop_start(marker) + b"".join(video(marker) for _ in range(frames))


class TestDvMeta(unittest.TestCase):
    def test_reads_timecode_date_and_flags(self):
        rd = datetime.datetime(2004, 7, 1, 18, 30, 59)
        m = tapemeta.dv_meta(dv_frame(tc=(0, 12, 34, 24), recorded=rd, rec_st=True))
        self.assertEqual(m, Meta((0, 12, 34, 24), rd, True, True))

    def test_packs_found_in_any_sequence_ntsc(self):
        rd = datetime.datetime(1999, 12, 31, 23, 59, 58)
        m = tapemeta.dv_meta(dv_frame(pal=False, tc=(1, 0, 0, 29), recorded=rd, seq=9))
        self.assertEqual(m, Meta((1, 0, 0, 29), rd, False, True))

    def test_missing_or_unset_packs(self):
        m = tapemeta.dv_meta(dv_frame())
        self.assertEqual((m.timecode, m.recorded), (None, None))
        f = bytearray(b"\xff" * 144000)
        f[3] = 0x80
        self.assertEqual(tapemeta.dv_meta(bytes(f)), Meta(None, None, False, True))

    def test_speed(self):
        self.assertFalse(tapemeta.dv_meta(dv_frame(speed=0x00)).normal_speed)    # paused
        self.assertFalse(tapemeta.dv_meta(dv_frame(speed=0x5A)).normal_speed)    # FF
        self.assertTrue(tapemeta.dv_meta(dv_frame(apt=1, speed=0x64)).normal_speed)
        self.assertFalse(tapemeta.dv_meta(dv_frame(apt=1, speed=0x20)).normal_speed)
        self.assertTrue(tapemeta.dv_meta(dv_frame(pal=False, apt=1, speed=0x78)).normal_speed)


class TestHdvMeta(unittest.TestCase):
    def test_sony_a1(self):
        rd = datetime.datetime(2008, 2, 29, 23, 5, 9)
        self.assertEqual(tapemeta.sony_a1_meta(a1((12, 34, 56, 24), rd, scene=True)),
                         Meta((12, 34, 56, 24), rd, True, True))
        self.assertFalse(tapemeta.sony_a1_meta(a1()).new_recording)

    def test_real_sony_hvr_a1e_packet(self):
        # Golden: a scene-start A1 packet from a raw dvgrab capture (2026-12-06).
        # PES (00 00 01 BF) after an adaptation field, PUSI set, no pointer field.
        pkt = bytes.fromhex(REAL_A1)
        self.assertEqual(tapemeta.sony_a1_meta(pkt),
                         Meta((0, 17, 54, 21), datetime.datetime(2026, 12, 3, 11, 59, 14),
                              True, True))

    def test_a1_without_payload_unit_start(self):
        # dvgrab reads from the payload start when PUSI isn't set (no pointer field).
        rd = datetime.datetime(2008, 2, 29, 23, 5, 9)
        pkt = bytearray(a1((12, 34, 56, 24), rd, scene=True))
        pkt[1] &= ~0x40
        pkt[4:] = pkt[5:] + b"\xff"              # no pointer field
        self.assertEqual(tapemeta.sony_a1_meta(bytes(pkt)), Meta((12, 34, 56, 24), rd, True, True))

    def test_unset_fields(self):
        pkt = ts(A1, b"\x00" + b"\xff" * 60, start=True)
        m = tapemeta.sony_a1_meta(pkt)
        self.assertEqual((m.timecode, m.recorded, m.new_recording), (None, None, False))

    def test_streams_from_pat_pmt(self):
        s = tapemeta.HdvStreams()
        for p in (pat(), pmt()):
            s.feed(p)
        self.assertEqual((s.pmt_pid, s.video_pid, s.a1_pid, s.private),
                         (PMT_PID, VIDEO, A1, {A0, A1}))


def M(tc=None, rd=None, new=False, normal=True):
    return Meta(tc, rd, new, normal)


class TestSplitter(unittest.TestCase):
    def test_scene_flag_rising_edge_only(self):
        s = clips.ClipSplitter()
        self.assertIsNone(s.check(M()))
        self.assertEqual(s.check(M(new=True)), "scene start")
        self.assertIsNone(s.check(M(new=True)), "held flag: one split")
        self.assertIsNone(s.check(M()))
        self.assertEqual(s.check(M(new=True)), "scene start")

    def test_timecode_jumps(self):
        s = clips.ClipSplitter()
        for tc in ((0, 0, 1, 0), (0, 0, 1, 24), (0, 0, 2, 0), (0, 0, 3, 5)):
            self.assertIsNone(s.check(M(tc)))
        self.assertIn("timecode", s.check(M((0, 0, 5, 0))))
        self.assertIn("timecode", s.check(M((0, 0, 4, 0))), "backwards")

    def test_never_splits_off_speed(self):
        s = clips.ClipSplitter()
        s.check(M((0, 0, 1, 0)))
        self.assertIsNone(s.check(M((0, 5, 0, 0), new=True, normal=False)))
        self.assertIsNone(s.check(M((0, 0, 1, 1))), "off-speed frames don't move the reference")

    def test_date_gap_only_when_set(self):
        t0 = datetime.datetime(2007, 1, 1, 12, 0, 0)
        later = t0 + datetime.timedelta(minutes=10)
        off, on = clips.ClipSplitter(), clips.ClipSplitter(date_gap_s=60)
        for s in (off, on):
            s.check(M(rd=t0))
        self.assertIsNone(off.check(M(rd=later)))
        self.assertIn("recorded", on.check(M(rd=later)))


class TestHdvDemux(unittest.TestCase):
    def test_strips_private_streams_and_finds_gops_and_metas(self):
        stream = pat() + pmt() + video() + gop(1) + ts(A0, b"x") + a1(scene=True) + gop(2)
        d = clips.HdvDemux()
        kept, gops, metas = d.feed(stream)
        pkts = [kept[i:i + 188] for i in range(0, len(kept), 188)]
        self.assertNotIn(A0, {tapemeta.ts_pid(p) for p in pkts})
        self.assertNotIn(A1, {tapemeta.ts_pid(p) for p in pkts})
        self.assertEqual(len(kept), 188 * (3 + 4 + 4))
        self.assertEqual(gops, [188 * 3, 188 * 7])
        self.assertEqual([kept[g + 13] for g in gops], [1, 2], "offsets land on the GOP starts")
        self.assertEqual(len(metas), 1)
        self.assertEqual(metas[0][0], 188 * 7, "A1 sat just before GOP 2")
        self.assertTrue(metas[0][1].new_recording)

    def test_partial_packets_across_chunks(self):
        stream = pat() + pmt() + gop(1) + a1() + gop(2)
        d = clips.HdvDemux()
        kept, gops, metas = b"", [], []
        for i in range(0, len(stream), 100):
            k, g, m = d.feed(stream[i:i + 100])
            gops += [len(kept) + x for x in g]
            metas += m
            kept += k
        self.assertEqual(gops, [188 * 2, 188 * 6])
        self.assertEqual(len(metas), 1)
        self.assertEqual(len(kept), 188 * 10)


class Sink:
    def __init__(self, path, meta):
        self.path, self.meta, self.data, self.closed = path, meta, b"", False
        open(path, "wb").close()          # so unique_path sees it

    def write(self, data):
        self.data += data

    def close(self):
        self.closed = True


class TestHdvRecorder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sinks, self.logs = [], []

    def tearDown(self):
        self.tmp.cleanup()

    def make(self):
        def sink(path, meta):
            self.sinks.append(Sink(path, meta))
            return self.sinks[-1]
        d = clips.HdvDemux()
        r = clips.HdvClipRecorder(self.tmp.name, self.logs.append, clips.ClipSplitter(), sink, d)
        return d, r

    def test_splits_at_the_gop_with_the_scene_flag_and_names_by_date(self):
        rd1 = datetime.datetime(2007, 6, 14, 10, 15, 3)
        rd2 = datetime.datetime(2007, 6, 14, 11, 0, 0)
        stream = (pat() + pmt() + video(9)                       # mid-GOP: dropped
                  + gop(1) + a1((0, 0, 1, 0), rd1) + gop(2) + a1((0, 0, 1, 12), rd1)
                  + gop(3) + a1((0, 0, 2, 0), rd2, scene=True) + video(3)
                  + gop(4) + a1((0, 0, 2, 12), rd2))
        d, r = self.make()
        for i in range(0, len(stream), 500):
            r.feed(*d.feed(stream[i:i + 500]))
        r.close()
        self.assertEqual(len(self.sinks), 2)
        a, b = self.sinks
        self.assertEqual(os.path.basename(a.path), "2007-06-14_101503.mkv")
        self.assertEqual(os.path.basename(b.path), "2007-06-14_110000.mkv")
        self.assertTrue(a.closed and b.closed)
        for s in (a, b):
            self.assertEqual(s.data[:188 * 2], pat() + pmt(), "file starts with PAT+PMT")
            self.assertEqual(s.data[188 * 2:188 * 3][:4], gop_start()[:4], "then a GOP start")
        self.assertEqual(a.data[188 * 2 + 13], 1)
        self.assertEqual(b.data[188 * 2 + 13], 3)
        self.assertEqual(len(a.data), 188 * (2 + 4 + 4))
        self.assertEqual(len(b.data), 188 * (2 + 5 + 4), "last GOP flushed on close")
        self.assertIn("scene start", " ".join(self.logs))

    def test_no_metadata_still_records_from_a_gop_start(self):
        # ffmpeg backend: no A1 stream at all
        d, r = self.make()
        r.feed(*d.feed(pat() + pmt() + video() + gop(1) + gop(2)))
        r.close()
        self.assertEqual(len(self.sinks), 1)
        self.assertEqual(len(self.sinks[0].data), 188 * (2 + 8))


class TestDvRecorder(unittest.TestCase):
    def test_splits_names_and_skips_trick_play(self):
        rd1 = datetime.datetime(2003, 5, 1, 9, 0, 0)
        rd2 = datetime.datetime(2003, 5, 2, 14, 30, 0)
        frames = ([dv_frame(tc=(0, 0, 0, i), recorded=rd1, marker=1) for i in range(3)]
                  + [dv_frame(tc=(0, 0, 0, 3), recorded=rd1, speed=0x00, marker=9)]  # paused
                  + [dv_frame(tc=(0, 0, 1, 0), recorded=rd2, rec_st=True, marker=2)]
                  + [dv_frame(tc=(0, 0, 1, i), recorded=rd2, marker=2) for i in range(1, 3)])
        with tempfile.TemporaryDirectory() as tmp:
            logs = []
            r = clips.DvClipRecorder(tmp, logs.append, clips.ClipSplitter())
            for f in frames:
                r.feed_frame(f)
            r.close()
            files = sorted(os.listdir(tmp))
            self.assertEqual(files, ["2003-05-01_090000.dv", "2003-05-02_143000.dv"])
            sizes = [os.path.getsize(os.path.join(tmp, f)) for f in files]
            self.assertEqual(sizes, [3 * 144000, 3 * 144000], "paused frame not written")
            with open(os.path.join(tmp, files[1]), "rb") as fh:
                self.assertEqual(fh.read(101)[100], 2)
            self.assertEqual(r.clips, 2)

    def test_same_name_gets_suffix(self):
        rd = datetime.datetime(2003, 5, 1, 9, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            r = clips.DvClipRecorder(tmp, lambda m: None, clips.ClipSplitter())
            r.feed_frame(dv_frame(tc=(0, 0, 0, 0), recorded=rd))
            r.feed_frame(dv_frame(tc=(0, 0, 9, 0), recorded=rd))   # timecode jump
            r.close()
            self.assertEqual(sorted(os.listdir(tmp)),
                             ["2003-05-01_090000.dv", "2003-05-01_090000_2.dv"])


class TestDvRecorderWithoutMeta(unittest.TestCase):
    def test_ffmpeg_frames_one_file_by_system_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = clips.DvClipRecorder(tmp, lambda m: None, clips.ClipSplitter(), use_meta=False)
            r.feed_frame(dv_frame(tc=(0, 0, 0, 0), recorded=datetime.datetime(2070, 1, 1)))
            r.feed_frame(dv_frame(tc=(0, 0, 9, 0), rec_st=True))
            r.close()
            files = os.listdir(tmp)
            self.assertEqual(len(files), 1)
            self.assertFalse(files[0].startswith("2070"))
            self.assertEqual(os.path.getsize(os.path.join(tmp, files[0])), 2 * 144000)


class TestListClips(unittest.TestCase):
    def test_offline_listing(self):
        rd1 = datetime.datetime(2003, 5, 1, 9, 0, 0)
        rd2 = datetime.datetime(2003, 5, 2, 14, 30, 0)
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "t.dv")
            with open(p, "wb") as f:
                f.write(dv_frame(tc=(0, 0, 0, 0), recorded=rd1))
                f.write(dv_frame(tc=(0, 0, 0, 1), recorded=rd1))
                f.write(dv_frame(tc=(0, 0, 0, 2), recorded=rd2, rec_st=True))
            found = clips.list_clips(p)
            self.assertEqual([(o, r) for o, r, _ in found], [(0, "start"), (288000, "scene start")])
            p = os.path.join(tmp, "t.m2t")
            with open(p, "wb") as f:
                f.write(pat() + pmt() + gop(1) + a1(scene=True) + gop(2) + a1() + gop(3)
                        + a1(scene=True))
            found = clips.list_clips(p)
            self.assertEqual([r for _, r, _ in found], ["start", "scene start"])


if __name__ == "__main__":
    unittest.main()
