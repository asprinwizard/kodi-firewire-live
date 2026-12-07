"""Conversion planning, the job queue, Conversion with fake ffmpeg/ffprobe
subprocesses, and the service Worker."""
import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "script.firewire.live", "resources", "lib"))
import convert  # noqa: E402
from convert import Settings  # noqa: E402


def info(codec="mpeg2video", w=1440, h=1080, order="tt", sar="4:3", dar="16:9", audio=1,
         dur="10.0", tags=None):
    streams = [{"index": 0, "codec_type": "video", "codec_name": codec, "width": w, "height": h,
                "field_order": order, "sample_aspect_ratio": sar, "display_aspect_ratio": dar}]
    streams += [{"index": 1 + i, "codec_type": "audio", "codec_name": "mp2", "channels": 2}
                for i in range(audio)]
    fmt = {"duration": dur}
    if tags:
        fmt["tags"] = tags
    return {"streams": streams, "format": fmt}


def arg(cmd, flag):
    return cmd[cmd.index(flag) + 1]


class TestPlan(unittest.TestCase):
    def test_hdv_1080i(self):
        cmd = convert.plan("/r/2007-06-14_101503.mkv", info(), Settings())
        self.assertEqual(arg(cmd, "-vf"), "bwdif=mode=send_field:parity=tff:deint=all,"
                                          "scale=1920:1080:flags=lanczos,setsar=1")
        self.assertEqual((arg(cmd, "-c:v"), arg(cmd, "-crf"), arg(cmd, "-preset")),
                         ("libx264", "20", "medium"))
        self.assertEqual(arg(cmd, "-metadata"), "creation_time=2007-06-14T10:15:03")
        self.assertEqual(cmd[-1], "/r/2007-06-14_101503.converting.mp4")
        self.assertIn("-map", cmd)
        self.assertEqual(arg(cmd, "-c:a"), "aac")

    def test_dv_pal_4_3_is_pillarboxed_bottom_field_first(self):
        cmd = convert.plan("/r/a.dv", info("dvvideo", 720, 576, "bb", "16:15", "4:3"), Settings())
        self.assertEqual(arg(cmd, "-vf"), "bwdif=mode=send_field:parity=bff:deint=all,"
                                          "scale=1440:1080:flags=lanczos,setsar=1,"
                                          "pad=1920:1080:(ow-iw)/2:0")

    def test_dv_parity_is_bff_even_if_tagged_otherwise(self):
        cmd = convert.plan("/r/a.dv", info("dvvideo", 720, 480, "tt", "8:9", "4:3"), Settings())
        self.assertIn("parity=bff", arg(cmd, "-vf"))

    def test_dv_16_9(self):
        cmd = convert.plan("/r/a.dv", info("dvvideo", 720, 576, "bb", "64:45", "16:9"), Settings())
        self.assertIn("scale=1920:1080", arg(cmd, "-vf"))
        self.assertNotIn("pad", arg(cmd, "-vf"))

    def test_720p_progressive_not_deinterlaced(self):
        cmd = convert.plan("/r/a.mkv", info(w=1280, h=720, order="progressive", sar="1:1"),
                           Settings())
        self.assertEqual(arg(cmd, "-vf"), "scale=1920:1080:flags=lanczos,setsar=1")

    def test_source_resolution_square_pixels(self):
        cmd = convert.plan("/r/a.mkv", info(), Settings(resolution="source"))
        self.assertEqual(arg(cmd, "-vf"), "bwdif=mode=send_field:parity=tff:deint=all,"
                                          "scale=1920:1080:flags=lanczos,setsar=1")
        cmd = convert.plan("/r/a.dv", info("dvvideo", 720, 576, "bb", "16:15", "4:3"),
                           Settings(resolution="source"))
        self.assertTrue(arg(cmd, "-vf").endswith("scale=768:576:flags=lanczos,setsar=1"))

    def test_missing_dar_uses_sar(self):
        cmd = convert.plan("/r/a.mkv", info(dar="N/A"), Settings())
        self.assertIn("scale=1920:1080", arg(cmd, "-vf"))

    def test_h265_and_options(self):
        cmd = convert.plan("/r/a.mkv", info(audio=0),
                           Settings(codec="h265", quality="small", speed="fast"))
        self.assertEqual((arg(cmd, "-c:v"), arg(cmd, "-crf"), arg(cmd, "-preset"), arg(cmd, "-tag:v")),
                         ("libx265", "25", "veryfast", "hvc1"))
        self.assertNotIn("-c:a", cmd)

    def test_no_timecode_track(self):
        # Seen on the box: DV's made-up timecode became a tmcd track.
        cmd = convert.plan("/r/a.dv", info(), Settings())
        self.assertEqual(arg(cmd, "-write_tmcd"), "0")

    def test_date_from_tag_wins(self):
        cmd = convert.plan("/r/2026-01-01_000000.mkv",
                           info(tags={"DATE_RECORDED": "2007-06-14 10:15:03"}), Settings())
        self.assertEqual(arg(cmd, "-metadata"), "creation_time=2007-06-14T10:15:03")

    def test_no_date(self):
        cmd = convert.plan("/r/clip.mkv", info(), Settings())
        self.assertNotIn("-metadata", cmd)


class TestQueue(unittest.TestCase):
    def test_round_trip_in_order(self):
        with tempfile.TemporaryDirectory() as q:
            convert.enqueue(q, "/r/a.mkv", Settings(codec="h265"))
            time.sleep(0.01)
            convert.enqueue(q, "/r/b.dv", Settings(delete_source=True))
            js = convert.jobs(q)
            self.assertEqual(len(js), 2)
            src, s = convert.load_job(js[0])
            self.assertEqual((src, s.codec), ("/r/a.mkv", "h265"))
            src, s = convert.load_job(js[1])
            self.assertEqual((src, s.delete_source), ("/r/b.dv", True))

    def test_missing_queue_dir(self):
        self.assertEqual(convert.jobs("/nonexistent/queue"), [])


class TestConversion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        tools = os.path.join(HERE, "fake_media_tools.py")
        for name in ("ffmpeg", "ffprobe"):
            p = os.path.join(d, name)
            with open(p, "w") as f:
                f.write(f"#!/bin/sh\nexec {sys.executable} {tools} {name} \"$@\"\n")
            os.chmod(p, 0o755)
        self.src = os.path.join(d, "2007-06-14_101503.mkv")
        with open(self.src, "w") as f:
            json.dump(info(), f)
        self.logs = []
        for k in ("FAKE_EXIT", "FAKE_DURATION", "FAKE_SLEEP"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.tmp.cleanup()
        for k in ("FAKE_EXIT", "FAKE_DURATION", "FAKE_SLEEP"):
            os.environ.pop(k, None)

    def run_conv(self, settings=None):
        c = convert.Conversion(self.src, settings or Settings(),
                               ffmpeg=os.path.join(self.tmp.name, "ffmpeg"),
                               ffprobe=os.path.join(self.tmp.name, "ffprobe"), log=self.logs.append)
        end = time.monotonic() + 10
        while c.step() is None and time.monotonic() < end:
            time.sleep(0.02)
        return c

    def files(self):
        return sorted(f for f in os.listdir(self.tmp.name) if not f.startswith("ff")
                      and not f.endswith(".args"))

    def test_done_keeps_source_by_default(self):
        c = self.run_conv()
        self.assertEqual(c.result, "done", c.error)
        self.assertEqual(c.progress, 1.0)
        self.assertEqual(self.files(), ["2007-06-14_101503.mkv", "2007-06-14_101503.mp4"])

    def test_delete_source_after_verified(self):
        c = self.run_conv(Settings(delete_source=True))
        self.assertEqual(c.result, "done")
        self.assertEqual(self.files(), ["2007-06-14_101503.mp4"])

    def test_short_output_fails_and_keeps_source(self):
        os.environ["FAKE_DURATION"] = "9.0"
        c = self.run_conv(Settings(delete_source=True))
        self.assertEqual(c.result, "failed")
        self.assertIn("9.0", c.error)
        self.assertEqual(self.files(), ["2007-06-14_101503.mkv"], "no partial, source kept")

    def test_small_difference_passes(self):
        os.environ["FAKE_DURATION"] = "10.05"
        self.assertEqual(self.run_conv().result, "done")

    def test_ffmpeg_error(self):
        os.environ["FAKE_EXIT"] = "1"
        c = self.run_conv()
        self.assertEqual(c.result, "failed")
        self.assertIn("fake failure", c.error)
        self.assertEqual(self.files(), ["2007-06-14_101503.mkv"])

    def test_skips_missing_or_done(self):
        open(os.path.join(self.tmp.name, "2007-06-14_101503.mp4"), "w").close()
        self.assertEqual(self.run_conv().result, "skipped")
        os.remove(self.src)
        self.assertEqual(self.run_conv().result, "skipped")

    def test_pause_resume_and_cancel(self):
        os.environ["FAKE_SLEEP"] = "0.4"          # 5 steps: 2 s in all
        c = convert.Conversion(self.src, Settings(), ffmpeg=os.path.join(self.tmp.name, "ffmpeg"),
                               ffprobe=os.path.join(self.tmp.name, "ffprobe"), log=self.logs.append)
        time.sleep(0.5)
        c.step()
        c.pause()
        before = c.progress
        time.sleep(0.6)
        c.step()
        self.assertEqual(c.progress, before, "no progress while paused")
        self.assertTrue(c.paused)
        c.resume()
        time.sleep(0.5)
        c.step()
        self.assertGreater(c.progress, before)
        c.pause()
        c.cancel()
        self.assertEqual(self.files(), ["2007-06-14_101503.mkv"])


class FakeConv:
    def __init__(self, src, results, immediate=None):
        self.src, self.results = src, list(results)
        self.paused = False
        self.progress = 0.5
        self.error = "boom" if "failed" in self.results or immediate == "failed" else "gone"
        self.result = immediate
        self.cancelled = False
        self.calls = []

    def pause(self):
        self.paused = True
        self.calls.append("pause")

    def resume(self):
        self.paused = False
        self.calls.append("resume")

    def step(self):
        self.calls.append("step")
        return self.results.pop(0) if self.results else None

    def cancel(self):
        self.cancelled = True


class TestWorker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = self.tmp.name
        self.busy = False
        self.notes, self.logs, self.made = [], [], []
        self.plans = {}

    def tearDown(self):
        self.tmp.cleanup()

    def worker(self):
        def make(src, settings):
            c = FakeConv(src, *self.plans.get(src, ([None, "done"],)))
            self.made.append(c)
            return c
        return convert.Worker(self.q, lambda: self.busy, self.logs.append, self.notes.append, make)

    def test_runs_jobs_in_order_and_notifies(self):
        convert.enqueue(self.q, "/r/a.mkv", Settings())
        time.sleep(0.01)
        convert.enqueue(self.q, "/r/b.mkv", Settings())
        w = self.worker()
        for _ in range(6):
            w.tick()
        self.assertEqual([c.src for c in self.made], ["/r/a.mkv", "/r/b.mkv"])
        self.assertEqual(self.notes, ["Converted a.mkv", "Converted b.mkv"])
        self.assertEqual(convert.jobs(self.q), [])

    def test_waits_while_busy_and_pauses_running_job(self):
        convert.enqueue(self.q, "/r/a.mkv", Settings())
        self.plans["/r/a.mkv"] = ([None, None, "done"],)
        w = self.worker()
        self.busy = True
        w.tick()
        self.assertEqual(self.made, [], "nothing starts while busy")
        self.busy = False
        w.tick()                       # starts
        w.tick()                       # step -> None
        self.busy = True
        w.tick()
        c = self.made[0]
        self.assertTrue(c.paused)
        self.assertNotIn("step", c.calls[c.calls.index("pause"):], "no steps while paused")
        w.tick()
        self.busy = False
        w.tick()                       # resume, step -> None
        w.tick()                       # step -> done
        self.assertFalse(c.paused)
        self.assertEqual(convert.jobs(self.q), [])
        self.assertEqual(self.notes, ["Converted a.mkv"])

    def test_no_notification_while_busy(self):
        convert.enqueue(self.q, "/r/a.mkv", Settings())
        self.plans["/r/a.mkv"] = (["done"],)
        w = self.worker()
        w.tick()                       # starts
        w.is_busy = iter([False, True]).__next__     # done arrives as playback starts
        w.tick()
        self.assertEqual(self.notes, [])

    def test_failed_is_shelved_and_queue_moves_on(self):
        convert.enqueue(self.q, "/r/bad.mkv", Settings())
        time.sleep(0.01)
        convert.enqueue(self.q, "/r/good.mkv", Settings())
        self.plans["/r/bad.mkv"] = (["failed"],)
        w = self.worker()
        for _ in range(5):
            w.tick()
        self.assertEqual(convert.jobs(self.q), [])
        self.assertEqual(len(os.listdir(os.path.join(self.q, "failed"))), 1)
        self.assertEqual(self.notes, ["Conversion failed: bad.mkv", "Converted good.mkv"])

    def test_skipped_at_start_moves_on(self):
        convert.enqueue(self.q, "/r/gone.mkv", Settings())
        time.sleep(0.01)
        convert.enqueue(self.q, "/r/b.mkv", Settings())
        self.plans["/r/gone.mkv"] = ([], "skipped")
        w = self.worker()
        w.tick()
        self.assertEqual([c.src for c in self.made], ["/r/gone.mkv", "/r/b.mkv"])
        self.assertEqual(len(convert.jobs(self.q)), 1)

    def test_bad_job_file_shelved(self):
        with open(os.path.join(self.q, "1.json"), "w") as f:
            f.write("{not json")
        w = self.worker()
        w.tick()
        self.assertEqual(convert.jobs(self.q), [])
        self.assertEqual(os.listdir(os.path.join(self.q, "failed")), ["1.json"])

    def test_stop_cancels_but_keeps_job(self):
        convert.enqueue(self.q, "/r/a.mkv", Settings())
        w = self.worker()
        w.tick()
        w.stop()
        self.assertTrue(self.made[0].cancelled)
        self.assertEqual(len(convert.jobs(self.q)), 1)


if __name__ == "__main__":
    unittest.main()
