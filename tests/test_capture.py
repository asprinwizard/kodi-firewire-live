"""Capture plumbing with real subprocesses: `cat FILE` stands in for dvgrab,
fake_ffmpeg.py for ffmpeg (it copies its input to the output file)."""
import datetime
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "script.firewire.live", "resources", "lib"))
sys.path.insert(0, HERE)
import capture  # noqa: E402
import tapemeta  # noqa: E402
from test_clips import A0, A1, a1, dv_frame, gop, pat, pmt, ts  # noqa: E402

FFMPEG = os.path.join(HERE, "fake_ffmpeg_cmd")


def setUpModule():
    with open(FFMPEG, "w") as f:
        f.write(f"#!/bin/sh\nexec {sys.executable} {os.path.join(HERE, 'fake_ffmpeg.py')} \"$@\"\n")
    os.chmod(FFMPEG, 0o755)


def tearDownModule():
    os.remove(FFMPEG)


def wait_for(cond, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class TestDvgrabCapture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_capture(self, mode, data):
        src = os.path.join(self.tmp.name, "src")
        with open(src, "wb") as f:
            f.write(data)
        out = os.path.join(self.tmp.name, "rec")
        # The receiver waits for the recorder to be armed before sending.
        cmd = ["sh", "-c", f"sleep 0.3; cat {src}"]
        self.closed = []
        cap = capture.DvgrabCapture(FFMPEG, mode, 12398, log=self.logs.append, receiver_cmd=cmd,
                                    on_closed=self.closed.append)
        cap.start_recording(out)
        self.assertTrue(wait_for(lambda: not cap.alive()), "receiver finished")
        clean = cap.stop()
        files = sorted(os.listdir(out))
        return cap, clean, out, files

    def test_hdv_split_stripped_and_tagged(self):
        rd1 = datetime.datetime(2007, 6, 14, 10, 15, 3)
        rd2 = datetime.datetime(2007, 6, 14, 11, 0, 0)
        stream = (pat() + pmt() + gop(1) + a1((0, 0, 1, 0), rd1) + ts(A0, b"x") + gop(2)
                  + a1((0, 0, 1, 12), rd1) + gop(3) + a1((0, 0, 2, 0), rd2, scene=True) + gop(4))
        cap, clean, out, files = self.run_capture("hdv", stream)
        self.assertTrue(clean)
        mkvs = [f for f in files if f.endswith(".mkv")]
        self.assertEqual(mkvs, ["2007-06-14_101503.mkv", "2007-06-14_110000.mkv"])
        self.assertEqual(cap.clips, 2)
        for name in mkvs:
            with open(os.path.join(out, name), "rb") as f:
                data = f.read()
            pids = {tapemeta.ts_pid(data[i:i + 188]) for i in range(0, len(data), 188)}
            self.assertFalse(pids & {A0, A1}, "Sony's private streams stripped")
        with open(os.path.join(out, mkvs[1] + ".args")) as f:
            args = f.read().split("\n")
        self.assertIn("DATE_RECORDED=2007-06-14 11:00:00", args)
        self.assertIn("TIMECODE=00:00:02:00", args)
        self.assertEqual(args[args.index("-map") + 1], "0:v")
        self.assertEqual(sorted(os.path.basename(p) for p in self.closed), mkvs, "hook per file")

    def test_dv_split_and_transcoder_fed(self):
        rd1 = datetime.datetime(2003, 5, 1, 9, 0, 0)
        rd2 = datetime.datetime(2003, 5, 2, 14, 30, 0)
        frames = ([dv_frame(tc=(0, 0, 0, i), recorded=rd1) for i in range(3)]
                  + [dv_frame(tc=(0, 0, 1, i), recorded=rd2, rec_st=(i == 0)) for i in range(2)])
        junk = b"\x00" * 1000                       # before the first frame: resync
        cap, clean, out, files = self.run_capture("dv", junk + b"".join(frames))
        self.assertEqual(files, ["2003-05-01_090000.dv", "2003-05-02_143000.dv"])
        sizes = [os.path.getsize(os.path.join(out, f)) for f in files]
        self.assertEqual(sizes, [3 * 144000, 2 * 144000])
        self.assertEqual([os.path.basename(p) for p in self.closed], files, "hook per file")
        self.assertIsNotNone(cap.last_data)

    def test_receiver_error_is_logged(self):
        cap = capture.DvgrabCapture(FFMPEG, "hdv", 12398, log=self.logs.append,
                                    receiver_cmd=["sh", "-c", "echo 'Error: no camera exists' >&2; exit 1"])
        self.assertTrue(wait_for(lambda: not cap.alive()))
        self.assertIsNone(cap.last_data)
        cap.stop()
        self.assertIn("dvgrab: Error: no camera exists", cap.stderr_tail())
        self.assertTrue(any("no camera exists" in m for m in self.logs))


class TestFfmpegCapture(unittest.TestCase):
    def test_dv_recordings_ignore_ffmpegs_packs(self):
        # ffmpeg's dv muxer writes its own timecode/date packs (dates of 2070):
        # no splitting or date names from them.
        with tempfile.TemporaryDirectory() as tmp:
            cap = capture.FfmpegCapture(FFMPEG, "dv", 12398, log=lambda m: None)
            cap.start_recording(tmp)
            self.assertFalse(cap._rec.use_meta)
            self.assertIsNone(cap._rec.splitter)
            cap.stop()


class FakeCap:
    def __init__(self, kind, fails):
        self.kind = kind
        self.last_data = None if fails else 1.0


class TestReceivers(unittest.TestCase):
    def make(self, setting="auto", dvgrab="/usr/bin/dvgrab", dvgrab_fails=False):
        logs = []
        r = capture.Receivers("ffmpeg", 1, log=logs.append, setting=setting, dvgrab=dvgrab,
                               make_dvgrab=lambda m: FakeCap("dvgrab", dvgrab_fails),
                               make_ffmpeg=lambda m: FakeCap("ffmpeg", False))
        return r, logs

    def test_auto_prefers_dvgrab(self):
        r, _ = self.make()
        self.assertEqual(r("hdv").kind, "dvgrab")

    def test_auto_without_dvgrab_uses_ffmpeg(self):
        r, _ = self.make(dvgrab="")
        r.dvgrab = None
        self.assertEqual(r("hdv").kind, "ffmpeg")

    def test_auto_falls_back_after_two_early_failures(self):
        r, logs = self.make(dvgrab_fails=True)
        kinds = [r("hdv").kind for _ in range(4)]
        self.assertEqual(kinds, ["dvgrab", "dvgrab", "ffmpeg", "ffmpeg"])
        self.assertTrue(any("using ffmpeg" in m for m in logs))

    def test_one_success_resets_the_count(self):
        results = iter([True, False, True, False, True])    # True: received nothing
        r = capture.Receivers("ffmpeg", 1, log=lambda m: None, dvgrab="/usr/bin/dvgrab",
                               make_dvgrab=lambda m: FakeCap("dvgrab", next(results)),
                               make_ffmpeg=lambda m: FakeCap("ffmpeg", False))
        self.assertEqual({r("hdv").kind for _ in range(5)}, {"dvgrab"})

    def test_forced_dvgrab_keeps_trying(self):
        r, _ = self.make(setting="dvgrab", dvgrab_fails=True)
        self.assertEqual({r("hdv").kind for _ in range(4)}, {"dvgrab"})

    def test_forced_ffmpeg(self):
        r, _ = self.make(setting="ffmpeg")
        self.assertEqual(r("dv").kind, "ffmpeg")


if __name__ == "__main__":
    unittest.main()
