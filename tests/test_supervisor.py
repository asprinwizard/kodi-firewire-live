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

# AV/C TRANSPORT STATE responses as the Sony reported them (SPEC-0.3, T1)
PLAY = (0x0C, 0xC3, 0x75, "PLAY forward")
PAUSE = (0x0C, 0xC3, 0x7D, "PLAY forward pause")
STOP = (0x0C, 0xC4, 0x60, "WIND stop")
FF = (0x0C, 0xC4, 0x75, "WIND forward")
CUE = (0x0C, 0xC3, 0x3E, "PLAY fast forward")
EJECTED = (0x0C, 0xC1, 0x60, "LOAD MEDIUM stop")
STANDBY = (0x0C, 0xC2, 0x7D, "RECORD forward pause")


def timeline(*points):
    """timeline((0, PLAY), (10, PAUSE), ...) -> f(t): the state at time t."""
    def at(t):
        cur = points[0][1]
        for start, v in points:
            if t >= start:
                cur = v
        return cur
    return at


def sends(state):
    """Whether the camera sends data in a transport state (Sony HDV, T1)."""
    return state is None or state[1] == 0xC2 or (state[1] == 0xC3 and state[2] == 0x75)


class World:
    """Virtual time plus a shared event log that every fake appends to."""

    def __init__(self, transport=lambda t: PLAY, mode=lambda t: "hdv", camera=lambda t: True,
                 data=None):
        self.t = 0.0
        self.tape = []          # (time, state): changes made by tape commands
        self.play_started = None
        self.switching = True   # Kodi's "Adjust display refresh rate" in effect
        self.switch_off_fails = False
        self.events = []        # (time, "who.what", detail)
        self.schedule = []      # (time, callable)
        self.abort_at = None
        self.mode, self.camera = mode, camera
        self._timeline = transport
        # data(t): is the camera sending? Default: whenever the transport says so.
        self.data = data or (lambda t: sends(self.transport(t)))

    def transport(self, t):
        """The tape's actual state: the timeline, or the latest command before t."""
        state = self._timeline(t)
        for at, st in self.tape:
            if at <= t:
                state = st
        return state

    def at(self, t, fn):
        self.schedule.append((t, fn))

    def ev(self, what, detail=None):
        self.events.append((round(self.t, 2), what, detail))

    def names(self):
        return [e[1] for e in self.events]

    def pairs(self):
        return [(e[1], e[2]) for e in self.events]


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


COMMAND_STATES = {"play": PLAY, "pause": PAUSE, "stop": STOP, "cue": CUE,
                  "review": (0x0C, 0xC3, 0x4F, "PLAY fastest reverse"),
                  "wind forward": FF, "wind rewind": (0x0C, 0xC4, 0x65, "WIND rewind")}


class Bus:
    def __init__(self, w, transport_works=True, accepts=True, report_lag=0.0,
                 name="Sony HDR-FX1E"):
        """report_lag: the camera reports its state this late (DVX100B: ~7 s)."""
        self.w, self.transport_works = w, transport_works
        self.accepts, self.report_lag, self.name = accepts, report_lag, name

    def command(self, node, name):
        self.w.ev("bus.command", name)
        if self.accepts:
            self.w.tape.append((self.w.t, COMMAND_STATES[name]))
        return self.accepts

    def camera_name(self, node):
        return self.name

    def find_camera(self, guid):
        return 1 if self.w.camera(self.w.t) else None

    def signal_mode(self, node):
        return self.w.mode(self.w.t)

    def transport_state(self, node):
        return self.w.transport(self.w.t - self.report_lag) if self.transport_works else None

    def reset(self):
        self.w.ev("bus.reset")


class Capture:
    """Receives data while the world sends it (after a short start-up), in the
    mode it was started in. stop() is clean unless data has stopped flowing
    (ffmpeg ignores SIGINT while blocked and is killed)."""

    def __init__(self, w, mode, data_after=0.5, dies_at=None, rec_fails=False,
                 exits_when_stopped=False, match_mode=True, scenes_at=(), split_lag=0.0):
        self.w, self.mode = w, mode
        self.t0 = w.t
        self.data_after, self.dies_at, self.rec_fails = data_after, dies_at, rec_fails
        self.exits_when_stopped, self.match_mode = exits_when_stopped, match_mode
        self.scenes_at = scenes_at       # tape times where a new scene starts
        self.split_lag = split_lag       # the split is decided this late (HDV: a GOP)
        self.forgets = []                # times forget_preroll() was called
        self.recording = False
        self.error = None
        self.stopped = False
        self._last = None
        w.ev("cap.start", mode)

    def _flowing(self, t):
        return (t >= self.t0 + self.data_after and self.w.data(t)
                and (not self.match_mode or self.w.mode(t) == self.mode))

    @property
    def last_data(self):
        if self.alive() and self._flowing(self.w.t):
            self._last = self.w.t
        return self._last

    def alive(self):
        if self.stopped:
            return False
        if self.dies_at is not None and self.w.t >= self.dies_at:
            return False
        # like ffmpeg on a real tape stop: "No more input data available"
        if self.exits_when_stopped and self._last is not None and self.w.transport(self.w.t) == STOP:
            return False
        return True

    @property
    def listening_since(self):
        """Kodi binds the port when it's told to play."""
        return self.w.play_started

    def stalled(self, s):
        ld = self.last_data
        return ld is not None and self.w.t - ld > s

    def stderr_tail(self):
        return ["fake ffmpeg message"]

    @property
    def clips(self):
        """Files started: 1 once recording, +1 per scene passed while recording."""
        if not self.recording:
            return self._clips
        return self._clips + len(self._scenes_passed())

    def _scenes_passed(self):
        return [t for t in self.scenes_at if self._rec_t0 < t <= self.w.t - self.split_lag]

    @property
    def clip_since(self):
        if not self.recording:
            return None
        passed = self._scenes_passed()
        return passed[-1] if passed else self._rec_t0

    def start_recording(self, folder):
        if self.rec_fails:
            raise OSError("read-only file system")
        self.recording = True
        self._rec_t0 = self.w.t
        self._clips = getattr(self, "_clips", 0) + 1
        self.w.ev("cap.rec_start", self.mode)
        return folder + "/x"

    def forget_preroll(self):
        self.forgets.append(self.w.t)

    def stop_recording(self):
        if self.recording:
            self._clips = self.clips
            self.w.ev("cap.rec_stop", self.mode)
        self.recording = False

    def stop(self):
        clean = not self.alive() or self._flowing(self.w.t)
        self.stopped = True
        self.stop_recording()
        self.w.ev("cap.stop", "clean" if clean else "killed")
        return clean


class Player:
    def __init__(self, w, starts_after=1.0, ends_at=None, lag=lambda t: 0.0):
        """lag(t): extra delay Kodi has built up by time t (its clock falls behind)."""
        self.w, self.starts_after, self.ends_at, self.lag = w, starts_after, ends_at, lag
        self.user_stopped = False
        self.expect_stop = False
        self.started = None
        self.opened = None

    def play(self, url):
        self.started = self.w.t
        self.w.play_started = self.w.t
        self.opened = None
        self.w.ev("player.play", url)

    def is_playing(self):
        if self.started is None:
            return False
        return self.ends_at is None or self.w.t < self.ends_at

    def is_playing_video(self):
        # Kodi needs data to open the stream; once open it keeps showing video.
        if self.opened is None and self.is_playing() and self.w.data(self.w.t) \
                and self.w.t >= self.started + self.starts_after:
            self.opened = self.started
        return self.is_playing() and self.opened == self.started

    def position(self):
        if not self.is_playing_video():
            return None
        return self.w.t - self.started - self.lag(self.w.t)

    def stop_quietly(self):
        self.expect_stop = True
        if self.started is not None:
            self.w.ev("player.stop")
        self.started = None


class Screen:
    def __init__(self, w):
        self.w = w
        self.status = "?"
        self.rec = None          # (state, elapsed) or None

    def show(self):
        self.w.ev("screen.show")

    def close(self):
        self.w.ev("screen.close")

    def set_status(self, text):
        if text != self.status:
            self.w.ev("screen.status", text)
        self.status = text

    def set_recording(self, state, elapsed):
        new = None if state is None else (state, elapsed)
        if (new and new[0]) != (self.rec and self.rec[0]):
            self.w.ev("screen.rec", state)
        self.rec = new


class Refresh:
    def __init__(self, w):
        self.w = w

    def engage(self):
        self.w.switching = self.w.switch_off_fails   # the add-on turns it off
        self.off = not self.w.switching
        self.w.ev("refresh.engage")

    def release(self):
        self.w.switching = True
        self.off = False
        self.w.ev("refresh.release")


def make(w, bus=None, capture=None, player=None, **cfg):
    """capture: callable(world, mode) -> Capture, or None for defaults."""
    logs, notes = [], []
    screen = Screen(w)
    s = Supervisor(
        Config(**cfg), Clock(w), bus or Bus(w),
        make_capture=lambda mode: (capture or (lambda w_, m: Capture(w_, m)))(w, mode),
        player=player or Player(w), screen=screen, refresh=Refresh(w),
        log=lambda m, error=False: logs.append(m), notify=lambda m: notes.append(m))
    s.logs, s.notes, s.screen_fake = logs, notes, screen
    return s


def press(s, action):
    return lambda: s.on_action(action)


class TestSupervisor(unittest.TestCase):

    # --- 0.2 behaviour, kept ------------------------------------------------

    def test_normal_start_play_and_quit(self):
        w = World()
        s = make(w)
        w.at(10, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n[0], "refresh.engage")
        self.assertIn("cap.start", n)
        self.assertIn("player.play", n)
        self.assertEqual(s.screen_fake.status, None, "picture showing: no status text")
        self.assertIn("playing hdv", s.logs)
        # On quit the refresh setting is restored before playback stops, so the
        # display switches back; capture stops cleanly; no bus reset.
        self.assertGreater(n.index("refresh.release"), n.index("player.stop"))
        self.assertIn(("cap.stop", "clean"), w.pairs())
        self.assertNotIn("bus.reset", n)
        self.assertEqual(n[-1], "screen.close")

    def test_no_camera_shows_status_and_never_captures(self):
        w = World(camera=lambda t: False)
        s = make(w)
        w.at(5, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertNotIn("cap.start", w.names())
        self.assertIn(("screen.status", "Connect a FireWire camera"), w.pairs())

    def test_playing_but_no_data_resets_bus_before_next_attempt(self):
        w = World(data=lambda t: False)          # says PLAY, sends nothing
        s = make(w)
        w.at(30, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        first_stop = n.index("cap.stop")
        self.assertIn("bus.reset", n[first_stop:], "no data -> bus reset before retrying")
        self.assertGreaterEqual(n.count("cap.start"), 2)
        self.assertNotIn("player.play", n)

    def test_format_switch_restarts_capture_in_new_mode(self):
        w = World(mode=lambda t: "hdv" if t < 10 else "dv")
        s = make(w)
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        starts = [e[2] for e in w.events if e[1] == "cap.start"]
        self.assertEqual(starts[:2], ["hdv", "dv"])
        self.assertTrue(any("camera switched hdv -> dv" in m for m in s.logs))
        self.assertEqual(w.names().count("player.play"), 2, "playback restarted for the new format")

    def test_format_switch_with_killed_capture_resets_bus(self):
        # The 0.2 re-plug bug: after a format change the old connection must go.
        w = World(mode=lambda t: "hdv" if t < 10 else "dv")
        s = make(w)
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertIn(("cap.stop", "killed"), w.pairs(), "HDV capture gets no DV data")
        n = w.names()
        self.assertLess(n.index("cap.stop"), n.index("bus.reset"))

    def test_forced_mode_ignores_camera_query(self):
        w = World(mode=lambda t: "hdv" if t < 10 else "dv")
        s = make(w, forced=sv.MODE_DV,
                 capture=lambda w_, m: Capture(w_, m, match_mode=False))
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual([e[2] for e in w.events if e[1] == "cap.start"], ["dv"])

    def test_stall_while_playing_restarts_and_resets(self):
        w = World(data=lambda t: t < 8 or t > 20)   # camera says PLAY throughout
        s = make(w)
        w.at(35, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertTrue(any(m.startswith("stream stalled") for m in s.logs))
        self.assertIn(("cap.stop", "killed"), w.pairs())
        n = w.names()
        self.assertLess(n.index("cap.stop"), n.index("bus.reset"))
        self.assertGreaterEqual(n.count("cap.start"), 2)

    def test_ffmpeg_exit_restarts_without_reset(self):
        w = World()
        caps = []

        def factory(w_, m):
            c = Capture(w_, m, dies_at=(w_.t + 6 if not caps else None))
            caps.append(c)
            return c
        s = make(w, capture=factory)
        w.at(25, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertTrue(any(m.startswith("receiver exited") for m in s.logs))
        self.assertEqual(len(caps), 2)
        self.assertNotIn("bus.reset", w.names())

    def test_record_toggle_and_counter(self):
        w = World()
        s = make(w)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(15, lambda: self.assertEqual(s.screen_fake.rec[0], "rec"))
        w.at(15, lambda: self.assertAlmostEqual(s.screen_fake.rec[1], 10, delta=0.5))
        w.at(20, press(s, sv.ACTION_RECORD))
        w.at(21, lambda: self.assertIsNone(s.screen_fake.rec))
        w.at(25, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n.count("cap.rec_start"), 1)
        self.assertEqual(n.count("cap.rec_stop"), 1)

    def test_recording_continues_into_new_file_after_format_switch(self):
        w = World(mode=lambda t: "hdv" if t < 12 else "dv")
        s = make(w, counter_per_clip=False)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(25, lambda: self.assertAlmostEqual(s.screen_fake.rec[1], 20, delta=0.5,
                                                msg="session counter keeps running"))
        w.at(30, press(s, sv.ACTION_NAV_BACK))
        s.run()
        recs = [e[2] for e in w.events if e[1] == "cap.rec_start"]
        self.assertEqual(recs, ["hdv", "dv"])

    def test_record_failure_notifies_and_turns_off(self):
        w = World()
        s = make(w, capture=lambda w_, m: Capture(w_, m, rec_fails=True))
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(10, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertTrue(any("Cannot record" in m for m in s.notes))
        self.assertFalse(s.recording)

    def test_user_stopping_kodi_player_stops_the_tape(self):
        w = World()
        player = Player(w)
        s = make(w, player=player)

        def user_stop():
            player.user_stopped = True
        w.at(10, user_stop)
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(w.names().count("player.play"), 1, "no restart after a user stop")
        self.assertIn(("bus.command", "stop"), [(e[1], e[2]) for e in w.events if len(e) > 2])
        self.assertGreaterEqual(w.t, 20, "stops the tape rather than exiting")

    def test_kodi_ending_playback_restarts_it(self):
        w = World()
        player = Player(w, ends_at=8)
        s = make(w, player=player)

        def unstick():
            player.ends_at = None
        w.at(12, unstick)
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertIn("Kodi stopped playing; waiting to restart playback", s.logs)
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

    # --- 0.3: F1 paused / stopped tapes --------------------------------------

    def test_classify_matches_t1(self):
        self.assertEqual(sv.classify(PLAY), sv.PLAYING)
        self.assertEqual(sv.classify(PAUSE), sv.PAUSED)
        self.assertEqual(sv.classify(STOP), sv.STOPPED)
        self.assertEqual(sv.classify(FF), sv.FFWD)
        self.assertEqual(sv.classify((0x0C, 0xC4, 0x65, "")), sv.REWIND)
        self.assertEqual(sv.classify(CUE), sv.FFWD)
        self.assertEqual(sv.classify((0x0C, 0xC3, 0x4E, "")), sv.REWIND)
        self.assertEqual(sv.classify(EJECTED), sv.NO_TAPE)
        self.assertEqual(sv.classify(STANDBY), sv.LIVE)
        self.assertEqual(sv.classify((0x0B, 0xC3, 0x7D, "")), sv.PAUSED, "in transition")
        self.assertEqual(sv.classify((0x08, 0, 0, "")), sv.UNKNOWN, "not implemented")
        self.assertEqual(sv.classify(None), sv.UNKNOWN)

    def test_pause_and_resume_keeps_capture_and_restarts_playback(self):
        w = World(transport=timeline((0, PLAY), (10, PAUSE), (40, PLAY)))
        s = make(w)
        w.at(30, lambda: self.assertEqual(s.screen_fake.status, "Tape paused"))
        w.at(55, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n.count("cap.start"), 1, "one capture throughout")
        self.assertNotIn("bus.reset", n)
        self.assertEqual(n.count("player.play"), 2, "playback restarted on resume")
        plays = [e[0] for e in w.events if e[1] == "player.play"]
        self.assertLess(plays[1] - 40, 1.5, "picture back within ~1 s of play")
        stops = [e[0] for e in w.events if e[1] == "player.stop"]
        self.assertTrue(any(10 < t < 12 for t in stops), "Kodi stopped while paused")

    def test_pause_before_kodi_starts_waits_instead_of_timing_out(self):
        # Seen on hardware: Play, then Stop 4 s later while Kodi was still
        # opening the stream -> "Kodi did not start playing" and a killed ffmpeg.
        w = World(transport=timeline((0, PLAY), (3, PAUSE), (40, PLAY)))
        s = make(w, player=Player(w, starts_after=6))
        # This fake never opens without fresh data, so the stop waits the full
        # OPEN_GRACE_S (real Kodi opens on what it buffered, then stops).
        w.at(3 + sv.OPEN_GRACE_S + 3, lambda: self.assertEqual(s.screen_fake.status, "Tape paused"))
        w.at(60, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n.count("cap.start"), 1, "capture kept")
        self.assertFalse(any("did not start" in m for m in s.logs), s.logs)
        self.assertEqual(n.count("player.play"), 2, "playback restarted on resume")

    def test_latency_drift_is_logged(self):
        # Kodi's clock falls 2 s behind between t=20 and t=40.
        lag = lambda t: min(max(t - 20, 0), 20) / 10
        w = World()
        s = make(w, player=Player(w, lag=lag))
        w.at(15, lambda: self.assertAlmostEqual(s.drift, 0, delta=0.05))
        w.at(50, lambda: self.assertAlmostEqual(s.drift, 2, delta=0.05))
        w.at(51, press(s, sv.ACTION_NAV_BACK))
        s.run()
        drift_logs = [m for m in s.logs if m.startswith("latency drift")]
        self.assertGreaterEqual(len(drift_logs), 4, s.logs)
        self.assertTrue(drift_logs[-1].startswith("latency drift: +2.00 s"), drift_logs[-1])

    def test_latency_drift_baseline_resets_on_playback_restart(self):
        lag = lambda t: min(max(t - 5, 0), 10) / 10      # 1 s behind by t=15
        w = World(transport=timeline((0, PLAY), (20, PAUSE), (30, PLAY)))
        s = make(w, player=Player(w, lag=lambda t: lag(t) if t < 20 else 0.0))
        w.at(19, lambda: self.assertAlmostEqual(s.drift, 1, delta=0.1))
        w.at(45, lambda: self.assertAlmostEqual(s.drift, 0, delta=0.05))
        w.at(46, press(s, sv.ACTION_NAV_BACK))
        s.run()

    def test_stopped_tape_waits_without_faults(self):
        w = World(transport=timeline((0, STOP), (120, PLAY)))
        s = make(w)
        w.at(60, lambda: self.assertEqual(s.screen_fake.status, "Tape stopped"))
        w.at(130, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n.count("cap.start"), 1)
        self.assertNotIn("bus.reset", n)
        self.assertIn("player.play", n)

    def test_ffmpeg_exits_on_stop_then_waits_for_play(self):
        w = World(transport=timeline((0, PLAY), (10, STOP), (60, PLAY)))
        s = make(w, capture=lambda w_, m: Capture(w_, m, exits_when_stopped=True))
        w.at(30, lambda: self.assertEqual(s.screen_fake.status, "Tape stopped"))
        w.at(70, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n.count("cap.start"), 2, "one restart after ffmpeg exits, then it waits")
        self.assertNotIn("bus.reset", n)
        self.assertEqual(n.count("player.play"), 2)

    def test_labels_follow_the_tape(self):
        w = World(transport=timeline((0, STOP), (5, FF), (10, STOP), (15, EJECTED)))
        s = make(w)
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        shown = [e[2] for e in w.events if e[1] == "screen.status"]
        for label in ("Tape stopped", "Fast-forward", "No tape"):
            self.assertIn(label, shown)
        self.assertNotIn("bus.reset", w.names())

    def test_camera_mode_standby_is_live(self):
        w = World(transport=lambda t: STANDBY)
        s = make(w)
        w.at(10, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertIn("player.play", w.names())
        self.assertEqual(s.screen_fake.status, None)

    def test_data_wins_over_a_not_playing_state(self):
        # Some camcorders stream live while reporting WIND stop (finding B).
        w = World(transport=lambda t: STOP, data=lambda t: True)
        s = make(w)
        w.at(10, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertIn("player.play", w.names())
        self.assertNotIn("bus.reset", w.names())

    def test_cue_is_not_a_fault(self):
        w = World(transport=timeline((0, PLAY), (10, CUE), (20, PLAY)))
        s = make(w)
        w.at(30, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertNotIn("bus.reset", w.names())
        self.assertEqual(w.names().count("cap.start"), 1)

    def test_unknown_transport_backs_off_and_limits_resets(self):
        w = World(data=lambda t: False)
        s = make(w, bus=Bus(w, transport_works=False))
        w.at(600, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        starts = [e[0] for e in w.events if e[1] == "cap.start"]
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertTrue(all(g >= 8 for g in gaps))
        self.assertGreater(gaps[-1], 60, "retries settle to about once a minute")
        self.assertLessEqual(len(starts), 14)
        self.assertLessEqual(n.count("bus.reset"), 3, "first fault, then once per 5 min")

    # --- 0.3: F4 recording waits for footage -----------------------------------

    def test_record_while_stopped_arms_then_writes_on_play(self):
        w = World(transport=timeline((0, STOP), (20, PLAY)))
        s = make(w)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(10, lambda: self.assertEqual(s.screen_fake.rec, ("armed", None)))
        w.at(30, lambda: self.assertEqual(s.screen_fake.rec[0], "rec"))
        w.at(30, lambda: self.assertAlmostEqual(s.screen_fake.rec[1], 10, delta=1.0,
                                                msg="per-clip counter starts at the footage"))
        w.at(35, press(s, sv.ACTION_NAV_BACK))
        s.run()
        recs = [e for e in w.events if e[1] == "cap.rec_start"]
        self.assertEqual(len(recs), 1)
        self.assertGreaterEqual(recs[0][0], 20)

    def test_pause_closes_the_file_and_rearms(self):
        w = World(transport=timeline((0, PLAY), (20, PAUSE), (30, PLAY)))
        s = make(w)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(25, lambda: self.assertEqual(s.screen_fake.rec, ("armed", None)))
        w.at(40, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n.count("cap.rec_start"), 2, "a new file after the pause")
        self.assertGreaterEqual(n.count("cap.rec_stop"), 2)

    def test_continue_on_pause_keeps_one_file(self):
        w = World(transport=timeline((0, PLAY), (20, PAUSE), (30, PLAY)))
        s = make(w, close_on_pause=False)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(40, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(w.names().count("cap.rec_start"), 1)

    def test_continue_on_pause_counter_counts_footage_only(self):
        # Seen on hardware: the counter kept running through the pause, but the
        # file has no paused section. Ring + frozen counter while paused.
        w = World(transport=timeline((0, PLAY), (20, PAUSE), (30, PLAY)))
        s = make(w, close_on_pause=False)
        w.at(5, press(s, sv.ACTION_RECORD))
        seen = {}
        w.at(19, lambda: seen.update(before=s.screen_fake.rec))
        w.at(25, lambda: seen.update(paused=s.screen_fake.rec))
        w.at(29, lambda: seen.update(paused_later=s.screen_fake.rec))
        w.at(40, lambda: seen.update(after=s.screen_fake.rec))
        w.at(41, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(seen["paused"][0], "armed", "ring while paused")
        self.assertEqual(seen["paused"][1], seen["paused_later"][1], "counter frozen")
        self.assertAlmostEqual(seen["paused"][1], seen["before"][1] + 1, delta=1.1)
        self.assertEqual(seen["after"][0], "rec")
        # 5..20 and 30..40 of footage, give or take the ~1 s pause detection
        self.assertAlmostEqual(seen["after"][1], 25, delta=2)

    def test_still_frames_while_paused_are_shown_but_not_recorded(self):
        # DV camcorders keep sending still frames while paused.
        w = World(transport=timeline((0, PLAY), (20, PAUSE), (30, PLAY)), data=lambda t: True)
        caps = []
        s = make(w, capture=lambda w_, m: caps.append(Capture(w_, m)) or caps[-1])
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(40, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n.count("player.play"), 1, "picture stays up")
        self.assertEqual(n.count("cap.rec_start"), 2)
        rec_stops = [e[0] for e in w.events if e[1] == "cap.rec_stop"]
        self.assertTrue(any(20 <= t < 22 for t in rec_stops))
        # Pre-roll at the second file can't include paused frames: forgotten
        # through the pause, up to about the poll before play resumed.
        resumed = [e[0] for e in w.events if e[1] == "cap.rec_start"][1]
        forgets = caps[0].forgets
        self.assertFalse([t for t in forgets if 1 <= t < 20], "not while playing")
        self.assertGreaterEqual(max(forgets), 29)
        self.assertLessEqual(max(forgets), resumed)

    def test_scene_split_restarts_the_clip_counter(self):
        w = World()
        s = make(w, capture=lambda w_, m: Capture(w_, m, scenes_at=(20,)))
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(19, lambda: self.assertAlmostEqual(s.screen_fake.rec[1], 14, delta=1))
        w.at(25, lambda: self.assertAlmostEqual(s.screen_fake.rec[1], 5, delta=1))
        w.at(26, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(w.names().count("cap.rec_start"), 1, "the capture splits by itself")

    def test_session_counter_counts_from_record_press(self):
        w = World(transport=timeline((0, STOP), (20, PLAY)))
        s = make(w, counter_per_clip=False)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(10, lambda: self.assertAlmostEqual(s.screen_fake.rec[1], 5, delta=0.5))
        w.at(10, lambda: self.assertEqual(s.screen_fake.rec[0], "armed"))
        w.at(30, lambda: self.assertAlmostEqual(s.screen_fake.rec[1], 25, delta=0.5))
        w.at(35, press(s, sv.ACTION_NAV_BACK))
        s.run()


if __name__ == "__main__":
    unittest.main()
