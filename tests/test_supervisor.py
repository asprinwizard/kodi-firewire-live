"""Supervisor tests: fakes + a virtual clock, no Kodi, no FireWire.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "script.firewire.live",
                                "resources", "lib"))

import supervisor as sv  # noqa: E402
from supervisor import Config, Supervisor, FatalError  # noqa: E402


class World:
    """Virtual time plus a shared event log that every fake appends to."""

    def __init__(self):
        self.t = 0.0
        self.events = []        # (time, "who.what", detail)
        self.schedule = []      # (time, callable)
        self.abort_at = None

    def at(self, t, fn):
        self.schedule.append((t, fn))

    def ev(self, what, detail=None):
        self.events.append((round(self.t, 2), what, detail))

    def names(self):
        return [e[1] for e in self.events]


class Clock:
    def __init__(self, w):
        self.w = w

    def now(self):
        return self.w.t

    def sleep(self, s):
        self.w.t += s
        due = [x for x in self.w.schedule if x[0] <= self.w.t]
        for x in due:
            self.w.schedule.remove(x)
            x[1]()
        if self.w.t > 3600:
            raise AssertionError("runaway test: virtual time over an hour")
        return self.w.abort_at is not None and self.w.t >= self.w.abort_at


class Bus:
    """mode_at(t) -> "hdv"/"dv"/None; camera present unless camera_at(t) is False."""

    def __init__(self, w, mode_at=lambda t: "hdv", camera_at=lambda t: True):
        self.w, self.mode_at, self.camera_at = w, mode_at, camera_at

    def find_camera(self, guid):
        return 1 if self.camera_at(self.w.t) else None

    def signal_mode(self, node):
        return self.mode_at(self.w.t)

    def reset(self):
        self.w.ev("bus.reset")


class Capture:
    """Data flows from start+data_after until data_until; stop() is clean unless
    the data has stopped flowing (mimics ffmpeg blocking and needing a kill)."""

    def __init__(self, w, mode, data_after=0.5, data_until=None, dies_at=None, rec_fails=False):
        self.w, self.mode = w, mode
        self.t0 = w.t
        self.data_after, self.data_until, self.dies_at = data_after, data_until, dies_at
        self.rec_fails = rec_fails
        self.recording = False
        self.error = None
        self.stopped = False
        w.ev("cap.start", mode)

    def _flowing(self, t):
        return (t >= self.t0 + self.data_after
                and (self.data_until is None or t < self.data_until))

    @property
    def last_data(self):
        t = self.w.t
        if t < self.t0 + self.data_after:
            return None
        if self.data_until is not None and t >= self.data_until:
            return max(self.data_until, self.t0 + self.data_after)
        return t

    def alive(self):
        return not self.stopped and (self.dies_at is None or self.w.t < self.dies_at)

    def stalled(self, s):
        ld = self.last_data
        return ld is not None and self.w.t - ld > s

    def stderr_tail(self):
        return ["fake ffmpeg message"]

    def start_recording(self, folder):
        if self.rec_fails:
            raise OSError("read-only file system")
        self.recording = True
        self.w.ev("cap.rec_start", self.mode)
        return folder + "/x"

    def stop_recording(self):
        if self.recording:
            self.w.ev("cap.rec_stop", self.mode)
        self.recording = False

    def stop(self):
        clean = self._flowing(self.w.t) or not self.alive()
        self.stopped = True
        self.stop_recording()
        self.w.ev("cap.stop", "clean" if clean else "killed")
        return clean


class Player:
    def __init__(self, w, starts_after=1.0, ends_at=None):
        self.w, self.starts_after, self.ends_at = w, starts_after, ends_at
        self.user_stopped = False
        self.expect_stop = False
        self.started = None

    def play(self, url):
        self.started = self.w.t
        self.w.ev("player.play", url)

    def is_playing(self):
        if self.started is None:
            return False
        return self.ends_at is None or self.w.t < self.ends_at

    def is_playing_video(self):
        return self.is_playing() and self.w.t >= self.started + self.starts_after

    def stop_quietly(self):
        self.expect_stop = True
        if self.started is not None:
            self.w.ev("player.stop")
        self.started = None


class Screen:
    def __init__(self, w):
        self.w = w
        self.status = "?"
        self.rec = None

    def show(self):
        self.w.ev("screen.show")

    def close(self):
        self.w.ev("screen.close")

    def set_status(self, text):
        if text != self.status:
            self.w.ev("screen.status", text)
        self.status = text

    def set_recording(self, elapsed):
        self.rec = elapsed


class Refresh:
    def __init__(self, w):
        self.w = w

    def engage(self):
        self.w.ev("refresh.engage")

    def release(self):
        self.w.ev("refresh.release")


def make(w, bus=None, capture=None, player=None, forced=sv.MODE_AUTO):
    """capture: callable(world, mode) -> Capture, or None for defaults."""
    logs, notes = [], []
    screen = Screen(w)
    s = Supervisor(
        Config(forced=forced), Clock(w), bus or Bus(w),
        make_capture=lambda mode: (capture or (lambda w_, m: Capture(w_, m)))(w, mode),
        player=player or Player(w), screen=screen, refresh=Refresh(w),
        log=lambda m, error=False: logs.append(m), notify=lambda m: notes.append(m))
    s.logs, s.notes, s.screen_fake = logs, notes, screen
    return s


def press(s, action):
    return lambda: s.on_action(action)


class TestSupervisor(unittest.TestCase):

    def test_normal_start_play_and_quit(self):
        w = World()
        s = make(w)
        w.at(10, press(s, sv.ACTION_STOP))
        s.run()
        n = w.names()
        self.assertEqual(n[0], "refresh.engage")
        self.assertIn("cap.start", n)
        self.assertIn("player.play", n)
        self.assertEqual(s.screen_fake.status, None, "picture showing: no status text")
        self.assertIn("playing hdv", s.logs)
        # On quit the refresh setting is restored before playback stops, so the
        # display switches back; capture stops cleanly; no bus reset.
        self.assertLess(n.index("refresh.release"), n.index("player.stop"))
        self.assertIn(("cap.stop", "clean"), [(e[1], e[2]) for e in w.events])
        self.assertNotIn("bus.reset", n)
        self.assertEqual(n[-1], "screen.close")

    def test_no_camera_shows_status_and_never_captures(self):
        w = World()
        s = make(w, bus=Bus(w, camera_at=lambda t: False))
        w.at(5, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertNotIn("cap.start", w.names())
        self.assertIn(("screen.status", "Connect a FireWire camera"),
                      [(e[1], e[2]) for e in w.events])

    def test_no_data_resets_bus_before_next_attempt(self):
        w = World()
        s = make(w, capture=lambda w_, m: Capture(w_, m, data_after=999))
        w.at(30, press(s, sv.ACTION_STOP))
        s.run()
        n = w.names()
        first_stop = n.index("cap.stop")
        self.assertIn("bus.reset", n[first_stop:], "no data -> bus reset before retrying")
        self.assertGreaterEqual(n.count("cap.start"), 2)
        self.assertNotIn("player.play", n)

    def test_format_switch_restarts_capture_in_new_mode(self):
        w = World()
        s = make(w, bus=Bus(w, mode_at=lambda t: "hdv" if t < 10 else "dv"))
        w.at(20, press(s, sv.ACTION_STOP))
        s.run()
        starts = [e[2] for e in w.events if e[1] == "cap.start"]
        self.assertEqual(starts[:2], ["hdv", "dv"])
        self.assertTrue(any("camera switched hdv -> dv" in m for m in s.logs))
        self.assertEqual(w.names().count("player.play"), 2, "playback restarted for the new format")

    def test_forced_mode_ignores_camera_query(self):
        w = World()
        s = make(w, bus=Bus(w, mode_at=lambda t: "hdv" if t < 10 else "dv"), forced=sv.MODE_DV)
        w.at(20, press(s, sv.ACTION_STOP))
        s.run()
        self.assertEqual([e[2] for e in w.events if e[1] == "cap.start"], ["dv"])

    def test_stall_restarts_and_killed_capture_triggers_reset(self):
        w = World()
        caps = []

        def factory(w_, m):
            c = Capture(w_, m, data_until=(8 if not caps else None))
            caps.append(c)
            return c
        s = make(w, capture=factory)
        w.at(30, press(s, sv.ACTION_STOP))
        s.run()
        self.assertIn("stream stalled", s.logs)
        ev = [(e[1], e[2]) for e in w.events]
        self.assertIn(("cap.stop", "killed"), ev)
        n = w.names()
        self.assertLess(n.index("cap.stop"), n.index("bus.reset"))
        self.assertEqual(len(caps), 2)

    def test_ffmpeg_exit_restarts(self):
        w = World()
        caps = []

        def factory(w_, m):
            c = Capture(w_, m, dies_at=(w_.t + 6 if not caps else None))
            caps.append(c)
            return c
        s = make(w, capture=factory)
        w.at(25, press(s, sv.ACTION_STOP))
        s.run()
        self.assertTrue(any(m.startswith("ffmpeg exited") for m in s.logs))
        self.assertEqual(len(caps), 2)

    def test_record_toggle_and_counter(self):
        w = World()
        s = make(w)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(15, lambda: self.assertAlmostEqual(s.screen_fake.rec, 10, delta=0.5))
        w.at(20, press(s, sv.ACTION_RECORD))
        w.at(21, lambda: self.assertIsNone(s.screen_fake.rec))
        w.at(25, press(s, sv.ACTION_STOP))
        s.run()
        n = w.names()
        self.assertEqual(n.count("cap.rec_start"), 1)
        self.assertEqual(n.count("cap.rec_stop"), 1)

    def test_recording_continues_into_new_file_after_format_switch(self):
        w = World()
        s = make(w, bus=Bus(w, mode_at=lambda t: "hdv" if t < 12 else "dv"))
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(25, lambda: self.assertAlmostEqual(s.screen_fake.rec, 20, delta=0.5,
                                                msg="counter keeps running across the switch"))
        w.at(30, press(s, sv.ACTION_STOP))
        s.run()
        recs = [e[2] for e in w.events if e[1] == "cap.rec_start"]
        self.assertEqual(recs, ["hdv", "dv"])

    def test_record_failure_notifies_and_turns_off(self):
        w = World()
        s = make(w, capture=lambda w_, m: Capture(w_, m, rec_fails=True))
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(10, press(s, sv.ACTION_STOP))
        s.run()
        self.assertTrue(any("Cannot record" in m for m in s.notes))
        self.assertFalse(s.recording)

    def test_user_stopping_kodi_player_ends_session(self):
        w = World()
        player = Player(w)
        s = make(w, player=player)

        def user_stop():
            player.user_stopped = True
        w.at(10, user_stop)
        s.run()
        self.assertEqual(w.names().count("player.play"), 1, "no restart after a user stop")

    def test_kodi_ending_playback_restarts_it(self):
        w = World()
        player = Player(w, ends_at=8)
        s = make(w, player=player)

        def unstick():
            player.ends_at = None
        w.at(12, unstick)
        w.at(20, press(s, sv.ACTION_STOP))
        s.run()
        self.assertIn("Kodi stopped playing; restarting playback", s.logs)
        self.assertGreaterEqual(w.names().count("player.play"), 2)

    def test_fatal_error_notifies_and_ends(self):
        w = World()
        bus = Bus(w)

        def boom(guid):
            raise FatalError("cannot open FireWire port 0 (permissions on /dev/fw*?)")
        bus.find_camera = boom
        s = make(w, bus=bus)
        s.run()
        self.assertEqual(s.notes, ["cannot open FireWire port 0 (permissions on /dev/fw*?)"])
        self.assertEqual(w.names()[-1], "screen.close")

    def test_kodi_abort_ends_session(self):
        w = World()
        w.abort_at = 7
        s = make(w)
        s.run()
        n = w.names()
        self.assertIn("refresh.release", n)
        self.assertEqual(n[-1], "screen.close")
        self.assertLess(w.t, 10)


if __name__ == "__main__":
    unittest.main()
