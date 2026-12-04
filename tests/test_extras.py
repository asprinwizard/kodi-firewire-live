"""0.6 extras: pre-roll, .srt subtitles with the recording date, DV format
label, on synthetic frames and packets (builders from test_clips)."""
import datetime
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_clips import (dv_frame, gop, pat, pmt, a1, ts, video, VIDEO,  # noqa: E402
                        clips, tapemeta, Sink)
import capture  # noqa: E402

D = datetime.datetime(2007, 6, 14, 10, 15, 3)
SEC = datetime.timedelta(seconds=1)


def gop_pts(pts, marker=0, frames=3):
    """A GOP whose first PES carries a PTS."""
    pes = bytearray([0, 0, 1, 0xE0, 0, 0, 0x80, 0x80, 5, 0, 0, 0, 0, 0])
    capture._write_ts(pes, 9, pts)
    pes[9] = (pes[9] & 0x0F) | 0x20
    first = ts(VIDEO, bytes(pes) + clips.SEQUENCE_HEADER + bytes([marker]), start=True)
    return first + b"".join(video(marker) for _ in range(frames))


def read(path):
    with open(path) as f:
        return f.read()


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def cues(path):
    """[(start, end, text)] from an .srt."""
    out = []
    for block in read(path).strip().split("\n\n"):
        lines = block.split("\n")
        start, end = lines[1].split(" --> ")
        out.append((start, end, lines[2]))
    return out


class TestPesPts(unittest.TestCase):
    def test_reads_pts(self):
        for pts in (0, 90000, (1 << 33) - 1):
            self.assertEqual(clips.pes_pts(gop_pts(pts)[:188]), pts)

    def test_no_pts(self):
        self.assertIsNone(clips.pes_pts(video()))
        self.assertIsNone(clips.pes_pts(gop(1)[:188]))      # PES without PTS flag


class TestSrtWriter(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "a.srt")

    def tearDown(self):
        self.dir.cleanup()

    def test_a_cue_per_change(self):
        w = clips.SrtWriter()
        w.open(self.path)
        w.at(0, D)
        w.at(0.5, D)
        w.at(1.0, D + SEC)
        w.at(1.5, None)                      # no date: the cue ends
        w.at(3661.25, D + 2 * SEC)
        w.close(3662)
        self.assertEqual(cues(self.path), [
            ("00:00:00,000", "00:00:01,000", "14 Jun 2007  10:15:03"),
            ("00:00:01,000", "00:00:01,500", "14 Jun 2007  10:15:04"),
            ("01:01:01,250", "01:01:02,000", "14 Jun 2007  10:15:05")])
        self.assertTrue(read(self.path).startswith("1\n"))
        self.assertIn("\n3\n", read(self.path))

    def test_held_until_opened(self):
        w = clips.SrtWriter()
        w.at(0, D)
        w.at(1, D + SEC)
        self.assertFalse(os.path.exists(self.path))
        w.open(self.path)
        self.assertEqual(len(cues(self.path)), 1)    # the finished one, written at once
        w.close(2)
        self.assertEqual(len(cues(self.path)), 2)

    def test_no_dates_no_file(self):
        w = clips.SrtWriter()
        w.open(self.path)
        w.at(0, None)
        w.close(5)
        self.assertFalse(os.path.exists(self.path))


def dv_second(start, n=25, **kw):
    return [dv_frame(tc=(0, 0, start, i), recorded=D + start * SEC, **kw) for i in range(n)]


class TestDvRecorder(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.folder = self.dir.name

    def tearDown(self):
        self.dir.cleanup()

    def files(self, ext):
        return sorted(f for f in os.listdir(self.folder) if f.endswith(ext))

    def test_srt_per_file_restarting_at_zero(self):
        rec = clips.DvClipRecorder(self.folder, lambda m: None, clips.ClipSplitter(), srt=True)
        frames = dv_second(0) + dv_second(1, n=12)
        frames += [dv_frame(tc=(0, 5, 0, i), recorded=D + 3600 * SEC, rec_st=True) for i in range(5)]
        for f in frames:
            rec.feed_frame(f)
        rec.close()
        self.assertEqual(self.files(".dv"), ["2007-06-14_101503.dv", "2007-06-14_111503.dv"])
        self.assertEqual(cues(os.path.join(self.folder, "2007-06-14_101503.srt")), [
            ("00:00:00,000", "00:00:01,000", "14 Jun 2007  10:15:03"),
            ("00:00:01,000", "00:00:01,480", "14 Jun 2007  10:15:04")])
        self.assertEqual(cues(os.path.join(self.folder, "2007-06-14_111503.srt")), [
            ("00:00:00,000", "00:00:00,200", "14 Jun 2007  11:15:03")])

    def test_ntsc_frame_time(self):
        rec = clips.DvClipRecorder(self.folder, lambda m: None, None, srt=True)
        for i in range(30):
            rec.feed_frame(dv_frame(pal=False, recorded=D))
        rec.close()
        self.assertEqual(cues(os.path.join(self.folder, self.files(".srt")[0]))[0][1],
                         "00:00:01,001")

    def test_no_srt_unless_asked_or_without_dates(self):
        rec = clips.DvClipRecorder(self.folder, lambda m: None, None)
        for f in dv_second(0):
            rec.feed_frame(f)
        rec.close()
        rec = clips.DvClipRecorder(self.folder, lambda m: None, None, srt=True)
        for _ in range(5):
            rec.feed_frame(dv_frame(tc=(0, 0, 0, 1)))
        rec.close()
        self.assertEqual(len(self.files(".dv")), 2)
        self.assertEqual(self.files(".srt"), [])

    def test_untrusted_frames_get_no_srt(self):
        rec = clips.DvClipRecorder(self.folder, lambda m: None, None, use_meta=False, srt=True)
        for f in dv_second(0):
            rec.feed_frame(f)
        rec.close()
        self.assertEqual(self.files(".srt"), [])

    def test_preroll_held_then_written_from_the_last_scene_start(self):
        rec = clips.DvClipRecorder(self.folder, lambda m: None, clips.ClipSplitter(), srt=True)
        rec.begin_preroll()
        old = [dv_frame(tc=(0, 0, 0, i), recorded=D, marker=1) for i in range(10)]
        new = [dv_frame(tc=(0, 9, 0, i), recorded=D + 60 * SEC, rec_st=(i == 0), marker=2)
               for i in range(10)]
        for f in old + new:
            rec.feed_frame(f)
        self.assertEqual(os.listdir(self.folder), [])     # nothing written while held
        self.assertEqual(rec.clips, 0)
        rec.end_preroll()
        self.assertEqual(rec.clips, 1)
        for i in range(5):
            rec.feed_frame(dv_frame(tc=(0, 9, 0, 10 + i), recorded=D + 60 * SEC))
        rec.close()
        self.assertEqual(self.files(".dv"), ["2007-06-14_101603.dv"])
        data = read_bytes(os.path.join(self.folder, "2007-06-14_101603.dv"))
        self.assertEqual(len(data), 15 * 144000)
        self.assertEqual(data[100], 2)                    # starts at the scene start
        self.assertEqual(cues(os.path.join(self.folder, "2007-06-14_101603.srt"))[0][:2],
                         ("00:00:00,000", "00:00:00,600"))

    def test_empty_preroll_opens_with_the_first_frame(self):
        rec = clips.DvClipRecorder(self.folder, lambda m: None, clips.ClipSplitter())
        rec.begin_preroll()
        rec.end_preroll()
        self.assertEqual(os.listdir(self.folder), [])
        rec.feed_frame(dv_frame(recorded=D))
        rec.close()
        self.assertEqual(self.files(".dv"), ["2007-06-14_101503.dv"])


class TestHdvRecorder(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.folder = self.dir.name
        self.sinks = []

    def tearDown(self):
        self.dir.cleanup()

    def make(self, srt=True):
        def sink(path, meta):
            s = Sink(path, meta)
            self.sinks.append(s)
            return s
        demux = clips.HdvDemux()
        rec = clips.HdvClipRecorder(self.folder, lambda m: None, clips.ClipSplitter(), sink,
                                    demux, srt=srt)
        return demux, rec

    def test_srt_from_gop_pts(self):
        demux, rec = self.make()
        gs = 43200                                    # 0.48 s
        data = pat() + pmt()
        pts = [1000 + i * gs for i in range(5)]
        pts[3] = pts[2] + 90000 * 7                   # a jump: counts as one GOP
        pts[4] = pts[3] + gs
        dates = [D, D, D + SEC, D + SEC, D + 2 * SEC]
        for i in range(5):
            data += gop_pts(pts[i], i) + a1((0, 0, i, 0), dates[i])
        rec.feed(*demux.feed(data))
        rec.close()
        self.assertEqual(cues(os.path.join(self.folder, "2007-06-14_101503.srt")), [
            ("00:00:00,000", "00:00:00,960", "14 Jun 2007  10:15:03"),
            ("00:00:00,960", "00:00:01,920", "14 Jun 2007  10:15:04"),
            ("00:00:01,920", "00:00:02,400", "14 Jun 2007  10:15:05")])

    def test_preroll_starts_at_the_scene_gop(self):
        demux, rec = self.make(srt=False)
        rec.begin_preroll()
        data = pat() + pmt()
        data += gop(1) + a1((0, 0, 1, 0), D)
        data += gop(2) + a1((0, 0, 2, 0), D + SEC)
        data += gop(3) + a1((0, 5, 0, 0), D + 600 * SEC, scene=True)
        data += gop(4) + a1((0, 5, 0, 12), D + 600 * SEC)
        rec.feed(*demux.feed(data))
        self.assertEqual(self.sinks, [])
        rec.end_preroll()
        rec.feed(*demux.feed(gop(5)))
        rec.close()
        self.assertEqual(len(self.sinks), 1)
        body = self.sinks[0].data
        self.assertTrue(body.startswith(pat() + pmt()))
        markers = [body[i + 13] for i in range(0, len(body), 188)
                   if body[i + 1] & 0x1F == VIDEO >> 8 and body[i + 2] == VIDEO & 0xFF
                   and body[i + 1] & 0x40]
        self.assertEqual(markers, [3, 4, 5])
        self.assertTrue(self.sinks[0].path.endswith("2007-06-14_102503.mkv"))


class TestDvFormat(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(tapemeta.dv_format(dv_frame()), "DV/DVCAM PAL")
        self.assertEqual(tapemeta.dv_format(dv_frame(pal=False)), "DV/DVCAM NTSC")
        self.assertEqual(tapemeta.dv_format(dv_frame(apt=1)), "DVCPRO PAL")


class TestCapturePreroll(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.logs = []

    def tearDown(self):
        self.dir.cleanup()

    def cap(self, preroll_s):
        c = capture.Capture("ffmpeg", "dv", 1, log=self.logs.append, preroll_s=preroll_s)
        self.addCleanup(c.stop)
        return c

    def test_recent_frames_go_into_the_file(self):
        c = self.cap(2)
        for f in dv_second(0, n=10, marker=1):
            c._record_frame(f)
        c._ring[0] = (time.monotonic() - 5, c._ring[0][1])   # too old: left out
        c.start_recording(self.dir.name)
        for f in dv_second(1, n=5, marker=2):
            c._record_frame(f)
        c.stop_recording()
        (name,) = os.listdir(self.dir.name)
        data = read_bytes(os.path.join(self.dir.name, name))
        self.assertEqual(len(data), 14 * 144000)
        self.assertEqual(c.clips, 1)
        self.assertIn("pre-roll: 9 frames", self.logs)
        self.assertIn("tape format: DV/DVCAM PAL", self.logs)

    def test_off_keeps_nothing(self):
        c = self.cap(0)
        for f in dv_second(0, n=10):
            c._record_frame(f)
        self.assertEqual(len(c._ring), 0)
        c.start_recording(self.dir.name)
        self.assertEqual(os.listdir(self.dir.name), [])
        c.stop_recording()

    def test_ring_trims_to_the_window_and_clears_when_recording_starts(self):
        c = self.cap(2)
        c._record_frame(dv_frame())
        c._ring[0] = (time.monotonic() - 3, c._ring[0][1])
        c._record_frame(dv_frame())
        self.assertEqual(len(c._ring), 1)
        c.start_recording(self.dir.name)
        self.assertEqual(len(c._ring), 0)
        c.stop_recording()


if __name__ == "__main__":
    unittest.main()
