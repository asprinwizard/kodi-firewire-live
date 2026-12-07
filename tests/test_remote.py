"""0.7: remote buttons drive the tape, a folder per camera, the counter
delayed to match the picture. Same fakes as test_supervisor."""
import os
import socket
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_supervisor import (World, Bus, Capture, Player, make, press, timeline,  # noqa: E402
                             sv, PLAY, PAUSE, STOP, CUE, FF)
import capture  # noqa: E402
import firewire  # noqa: E402


def commands(w):
    return [e[2] for e in w.events if e[1] == "bus.command"]


class TestTapeButtons(unittest.TestCase):
    def test_stop_stops_a_playing_tape_then_exits_once_stopped(self):
        w = World()
        s = make(w)
        w.at(10, press(s, sv.ACTION_STOP))
        w.at(15, lambda: self.assertFalse(s.quit, "first Stop: tape only"))
        w.at(15, lambda: self.assertEqual(s.screen_fake.status, "Tape stopped"))
        w.at(16, press(s, sv.ACTION_STOP))
        s.run()
        self.assertEqual(commands(w), ["stop"])
        self.assertTrue(s.quit)
        self.assertLess(w.t, 17)

    def test_stop_exits_when_the_tape_isnt_in_use(self):
        for state in (STOP, (0x0C, 0xC2, 0x7D, "RECORD pause")):    # stopped; camera mode
            w = World(transport=lambda t, st=state: st)
            s = make(w)
            w.at(5, press(s, sv.ACTION_STOP))
            s.run()
            self.assertEqual(commands(w), [])
            self.assertLess(w.t, 6)

    def test_stop_exits_when_the_camera_cant_say(self):
        w = World()
        s = make(w, bus=Bus(w, transport_works=False))
        w.at(5, press(s, sv.ACTION_STOP))
        s.run()
        self.assertEqual(commands(w), [])

    def test_play_from_stopped_starts_armed_recording(self):
        w = World(transport=lambda t: STOP)
        s = make(w)
        w.at(2, press(s, sv.ACTION_RECORD))
        w.at(5, press(s, sv.ACTION_PLAYER_PLAYPAUSE))
        w.at(15, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), ["play"])
        recs = [e[0] for e in w.events if e[1] == "cap.rec_start"]
        self.assertEqual(len(recs), 1)
        self.assertLess(recs[0], 7)

    def test_pause_buttons_toggle(self):
        w = World()
        s = make(w)
        w.at(5, press(s, sv.ACTION_PAUSE))
        w.at(8, press(s, sv.ACTION_PAUSE))
        w.at(11, press(s, sv.ACTION_PLAYER_PLAYPAUSE))
        w.at(14, press(s, sv.ACTION_PLAYER_PLAYPAUSE))
        w.at(17, press(s, sv.ACTION_PLAYER_PLAY))
        w.at(18, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), ["pause", "play", "pause", "play", "play"])

    def test_forward_and_rewind_cue_in_play_and_wind_when_stopped(self):
        w = World()
        s = make(w)
        w.at(5, press(s, sv.ACTION_PLAYER_FORWARD))     # playing: cue
        w.at(7, press(s, sv.ACTION_PLAYER_REWIND))      # cueing: still play mode -> review
        w.at(9, press(s, sv.ACTION_STOP))
        w.at(11, press(s, sv.ACTION_PLAYER_FORWARD))    # stopped: wind
        w.at(13, press(s, sv.ACTION_PLAYER_REWIND))     # winding: wind
        w.at(15, press(s, sv.ACTION_PAUSE))             # from a wind: pause (still picture)
        w.at(17, press(s, sv.ACTION_PAUSE))             # paused: play
        w.at(18, press(s, sv.ACTION_PAUSE))             # playing: pause
        w.at(19, press(s, sv.ACTION_PLAYER_FORWARD))    # paused: cue
        w.at(21, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), ["cue", "review", "stop", "wind forward", "wind rewind",
                                       "pause", "play", "pause", "cue"])

    def test_cue_reported_by_the_camera_counts_as_play_mode(self):
        w = World(transport=timeline((0, PLAY), (5, CUE)))
        s = make(w)
        w.at(8, press(s, sv.ACTION_PLAYER_REWIND))
        w.at(9, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), ["review"])

    def test_wind_reported_by_the_camera_is_not_play_mode(self):
        w = World(transport=timeline((0, STOP), (5, FF)))
        s = make(w)
        w.at(8, press(s, sv.ACTION_PLAYER_REWIND))
        w.at(9, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), ["wind rewind"])

    def test_slow_reporting_camera_stop_is_not_a_fault(self):
        # Seen on the DVX100B: it reported "playing" for ~7 s after the tape stopped,
        # so the supervisor took the lack of data for a stall and restarted.
        w = World()
        s = make(w, bus=Bus(w, report_lag=7))
        w.at(10, press(s, sv.ACTION_STOP))
        w.at(16, lambda: self.assertEqual(s.screen_fake.status, "Tape stopped"))
        w.at(30, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(w.names().count("cap.start"), 1, "capture kept")
        self.assertFalse(any("stalled" in m for m in s.logs), s.logs)
        self.assertNotIn("bus.reset", w.names())

    def test_trust_ends_when_the_camera_reports_something_else(self):
        # A slow-reporting camera accepts Stop but ends up paused (say the user
        # pressed pause on the camera). Once it reports that, it's believed.
        w = World()
        s = make(w, bus=Bus(w, report_lag=3))
        w.at(10, press(s, sv.ACTION_STOP))
        w.at(10.1, lambda: w.tape.__setitem__(-1, (10.0, PAUSE)))
        w.at(12.5, lambda: self.assertEqual(s.kind, sv.STOPPED, "stale PLAY: trust the command"))
        w.at(15, lambda: self.assertEqual(s.kind, sv.PAUSED))
        w.at(16, press(s, sv.ACTION_NAV_BACK))
        s.run()

    def test_rejected_command_changes_nothing(self):
        w = World()
        s = make(w, bus=Bus(w, accepts=False))
        w.at(5, press(s, sv.ACTION_PAUSE))
        w.at(7, lambda: self.assertEqual(s.kind, sv.PLAYING))
        w.at(8, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertIn("tape pause: rejected", s.logs)

    def test_other_buttons_still_ignored(self):
        w = World()
        s = make(w)
        w.at(5, lambda: s.on_action(7, 61453))
        w.at(6, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), [])
        self.assertIn("ignored action 7 (button 61453)", s.logs)


class TestCameraFolders(unittest.TestCase):
    def rec_folder(self, **kw):
        w = World()
        folders = []

        class Cap(Capture):
            def start_recording(self, folder):
                folders.append(folder)
                return super().start_recording(folder)
        s = make(w, capture=lambda w_, m: Cap(w_, m), rec_folder="/srv/fw", **kw)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(7, press(s, sv.ACTION_NAV_BACK))
        s.run()
        return folders, s

    def test_off_by_default(self):
        folders, _ = self.rec_folder()
        self.assertEqual(folders, ["/srv/fw"])

    def test_folder_per_camera(self):
        folders, s = self.rec_folder(camera_folders=True)
        self.assertEqual(folders, ["/srv/fw/Sony HDR-FX1E"])
        self.assertIn("camera found: Sony HDR-FX1E", s.logs)

    def test_folder_names_are_safe(self):
        self.assertEqual(sv.folder_name("JVC GY-HD100/101"), "JVC GY-HD100-101")
        self.assertEqual(sv.folder_name(" ..\x01. "), "-")
        self.assertEqual(sv.folder_name(".."), "Unknown camera")
        self.assertEqual(sv.folder_name(None), "Unknown camera")


class TestSysfsNames(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = self.dir.name

    def tearDown(self):
        self.dir.cleanup()

    def dev(self, name, **files):
        d = os.path.join(self.root, name)
        os.makedirs(d)
        for k, v in files.items():
            with open(os.path.join(d, k), "w") as f:
                f.write(v + "\n")

    def test_names_by_guid(self):
        self.dev("fw0", guid="0x0011223333555555", vendor_name="Linux Firewire",
                 model_name="Juju")
        self.dev("fw1", guid="0x0080458214dad203", vendor_name="Panasonic",
                 model_name="AG-DVX100B")
        self.assertEqual(firewire.device_name(0x0080458214dad203, self.root),
                         "Panasonic AG-DVX100B")
        self.assertIsNone(firewire.device_name(0x1234, self.root))

    def test_model_on_the_unit_only(self):
        self.dev("fw1", guid="0x080046010203", vendor_name="Sony")
        self.dev("fw1.0", model_name="HDR-HC1E")
        self.assertEqual(firewire.device_name(0x080046010203, self.root), "Sony HDR-HC1E")

    def test_no_names(self):
        self.dev("fw1", guid="0x42")
        self.assertIsNone(firewire.device_name(0x42, self.root))


class TestCounterDelay(unittest.TestCase):
    def run_split(self, lag, split_lag=0.0, **kw):
        """Scene change at t=20 while recording; the counter sampled each second."""
        w = World()
        s = make(w, capture=lambda w_, m: Capture(w_, m, scenes_at=(20,), split_lag=split_lag),
                 player=Player(w, lag=lambda t: lag), **kw)
        seen = {}
        for t in range(6, 31):
            w.at(t + 0.01, lambda t=t: seen.update({t: s.screen_fake.rec}))
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(31, press(s, sv.ACTION_NAV_BACK))
        s.run()
        return seen, s

    def reset_at(self, seen):
        return next(t for t in range(21, 31) if seen[t][1] < seen[t - 1][1])

    def test_measured_latency_delays_the_reset(self):
        seen, s = self.run_split(3.0)
        self.assertAlmostEqual(s.latency, 3.0, delta=0.01)
        self.assertEqual(self.reset_at(seen), 23)
        self.assertAlmostEqual(seen[22][1], 14, delta=0.6, msg="old clip still counting")
        self.assertAlmostEqual(seen[28][1], 5, delta=0.6)
        self.assertEqual(seen[22][0], "rec")
        self.assertTrue(any("(latency 3.00 s)" in m for m in s.logs))

    def test_fixed_delay_wins(self):
        seen, _ = self.run_split(3.0, counter_delay=1)
        self.assertEqual(self.reset_at(seen), 21)

    def test_off(self):
        seen, _ = self.run_split(3.0, counter_delay=0)
        self.assertAlmostEqual(seen[21][1], 1, delta=0.6)

    def test_recording_start_shows_zero_until_its_picture_arrives(self):
        w = World(transport=timeline((0, STOP), (20, PLAY)))
        s = make(w, player=Player(w, lag=lambda t: 3.0), counter_delay=3)
        seen = {}
        for t in (10, 21, 22, 25):
            w.at(t + 0.01, lambda t=t: seen.update({t: s.screen_fake.rec}))
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(26, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(seen[10], ("armed", None))
        self.assertEqual(seen[22], ("rec", 0.0))
        self.assertAlmostEqual(seen[25][1], 2, delta=0.6)

    def test_paused_shows_the_files_length_at_once(self):
        w = World(transport=timeline((0, PLAY), (30, PAUSE)))
        s = make(w, close_on_pause=False, counter_delay=5)
        seen = {}
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(31.01, lambda: seen.update(p=s.screen_fake.rec))
        w.at(32, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(seen["p"][0], "armed")
        self.assertAlmostEqual(seen["p"][1], 25, delta=1.1, msg="not the delayed ~21")

    def test_bad_latency_reading_ignored(self):
        _, s = self.run_split(-2.0)
        self.assertIsNone(s.latency)


class TestListeningSince(unittest.TestCase):
    def test_set_when_a_receiver_listens(self):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()                              # a free port, nobody listening
        cap = capture.Capture("ffmpeg", "hdv", port, log=lambda m: None)
        self.addCleanup(cap.stop)
        for _ in range(4):
            cap._send(b"\x47" * 188)
        self.assertIsNone(cap.listening_since)
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", port))
        self.addCleanup(rx.close)
        before = time.monotonic()
        for _ in range(3):
            cap._send(b"\x47" * 188)
        self.assertIsNotNone(cap.listening_since)
        self.assertGreaterEqual(cap.listening_since, before)
        self.assertEqual(len(rx.recv(2000)), 188)
        rx.close()
        for _ in range(4):
            cap._send(b"\x47" * 188)
        self.assertIsNone(cap.listening_since, "Kodi stopped: until it listens again")


if __name__ == "__main__":
    unittest.main()


class KodiPlayer(Player):
    """Like Kodi: its own player also acts on the Stop button."""

    def kodi_stop(self):
        if self.started is not None:
            self.started = None
            self.w.ev("kodi.stopped_itself")
            if not self.expect_stop:
                self.user_stopped = True


class TestKodiAlsoActs(unittest.TestCase):
    def kodi_and_addon_stop(self, s, player, kodi_first):
        def go():
            if kodi_first:
                player.kodi_stop()
                s.on_action(sv.ACTION_STOP)
            else:
                s.on_action(sv.ACTION_STOP)
                player.kodi_stop()
        return go

    def check_stop_while_recording(self, kodi_first):
        # Seen on the box (0.7.0): Stop while recording exited, with the capture
        # left running and the record indicator up. The tape sends for a moment
        # after the stop command.
        w = World(data=lambda t: t < 10.8)
        player = KodiPlayer(w)
        s = make(w, player=player)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(10, self.kodi_and_addon_stop(s, player, kodi_first))
        w.at(14, lambda: self.assertFalse(s.should_stop(), "a tape Stop, not an exit"))
        w.at(14, lambda: self.assertEqual(s.screen_fake.status, "Tape stopped"))
        w.at(15, press(s, sv.ACTION_STOP))           # tape stopped: exit
        s.run()
        self.assertGreaterEqual(w.t, 15, "the first Stop only stopped the tape")
        self.assertEqual(commands(w), ["stop"])
        plays = [e[0] for e in w.events if e[1] == "player.play"]
        self.assertFalse([t for t in plays if t >= 10], "never restarted into a stopping tape")
        n = w.names()
        # On exit: recording and capture stop before Kodi is asked to stop.
        self.assertLess(n.index("cap.stop"), len(n) - 1 - n[::-1].index("screen.close"))
        self.assertIn("screen.close", n)
        self.assertIn("cap.rec_stop", n)

    def test_addon_hears_stop_first(self):
        self.check_stop_while_recording(kodi_first=False)

    def test_kodi_hears_stop_first(self):
        self.check_stop_while_recording(kodi_first=True)

    def test_stop_reaching_only_kodi_stops_the_tape(self):
        # While Kodi opens the stream the remote goes to Kodi alone (14:18:53):
        # its stop is our Stop. The tape stops; the session carries on.
        w = World()
        player = KodiPlayer(w)
        s = make(w, player=player)
        w.at(10, player.kodi_stop)
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), ["stop"])
        self.assertGreaterEqual(w.t, 20, "didn't exit")
        self.assertTrue(any("treating it as Stop" in m for m in s.logs), s.logs)
        self.assertEqual(w.names().count("player.play"), 1, "no restart into a stopped tape")

    def test_stop_reaching_only_kodi_then_stop_again_exits(self):
        w = World()
        player = KodiPlayer(w)
        s = make(w, player=player)
        w.at(10, player.kodi_stop)
        w.at(15, press(s, sv.ACTION_STOP))
        s.run()
        self.assertEqual(commands(w), ["stop"])
        self.assertLess(w.t, 16)
        self.assertTrue(any("tape stopped: exit" in m for m in s.logs), s.logs)

    def test_pause_restarts_kodi_playback_when_the_tape_plays_again(self):
        w = World()
        s = make(w)
        w.at(5, press(s, sv.ACTION_PAUSE))
        w.at(10, press(s, sv.ACTION_PAUSE))
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        plays = [e[0] for e in w.events if e[1] == "player.play"]
        self.assertEqual(len(plays), 2)
        self.assertGreaterEqual(plays[1], 10)

    def test_cue_on_dv_restarts_kodi_at_normal_speed(self):
        # DV sends trick-play pictures while cueing; Kodi may have changed its
        # own speed for the same button, so playback is started afresh.
        w = World(data=lambda t: True)
        s = make(w)
        w.at(5, press(s, sv.ACTION_PLAYER_FORWARD))
        w.at(10, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        self.assertEqual(n.count("player.play"), 2)
        self.assertIn("data while ffwd: showing it", s.logs)


class TestShutdownOrder(unittest.TestCase):
    def test_capture_and_recording_stop_before_kodi(self):
        w = World()
        s = make(w)
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(10, press(s, sv.ACTION_NAV_BACK))
        s.run()
        n = w.names()
        last_kodi_stop = len(n) - 1 - n[::-1].index("player.stop")
        self.assertLess(n.index("cap.rec_stop"), last_kodi_stop)
        self.assertLess(n.index("cap.stop"), last_kodi_stop)
        self.assertGreater(n.index("refresh.release"), last_kodi_stop,
                           "switching back on only once Kodi has stopped")


class TestKodiAlsoActsMore(unittest.TestCase):
    def test_kodi_stop_seen_before_the_same_stop_button_counts_once(self):
        w = World()
        player = KodiPlayer(w)
        s = make(w, player=player)
        w.at(10, player.kodi_stop)
        w.at(10.6, press(s, sv.ACTION_STOP))
        w.at(20, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), ["stop"])
        self.assertGreaterEqual(w.t, 20, "didn't exit")

    def test_kodi_stopping_long_after_a_tape_button_is_a_new_stop(self):
        w = World()
        player = KodiPlayer(w)
        s = make(w, player=player)
        w.at(5, press(s, sv.ACTION_PAUSE))
        w.at(7, press(s, sv.ACTION_PAUSE))
        w.at(20, player.kodi_stop)
        w.at(30, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(commands(w), ["pause", "play", "stop"])
        self.assertGreaterEqual(w.t, 30)

    def test_play_while_playing_leaves_kodi_alone(self):
        w = World()
        s = make(w)
        w.at(5, press(s, sv.ACTION_PLAYER_PLAY))
        w.at(10, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertEqual(w.names().count("player.play"), 1)
        self.assertEqual(commands(w), ["play"])

    def test_kodi_ending_as_the_tape_stops_waits_for_data(self):
        # Kodi's playback ends by itself just as the tape is stopped on the
        # camera; the last data is still arriving. Don't restart into it.
        w = World(transport=timeline((0, PLAY), (10, STOP)), data=lambda t: t < 10.8)
        s = make(w, player=Player(w, ends_at=10))
        w.at(14, press(s, sv.ACTION_NAV_BACK))
        s.run()
        plays = [e[0] for e in w.events if e[1] == "player.play"]
        self.assertFalse([t for t in plays if t >= 10], plays)


class TestSplitDecidedLate(unittest.TestCase):
    """HDV decides a split one GOP (~0.5 s) after the scene's data arrived. Seen
    on the box: the counter reset about 0.5 s after the cut on screen."""

    def sample(self, delay, times):
        w = World()
        s = make(w, capture=lambda w_, m: Capture(w_, m, scenes_at=(20,), split_lag=0.5),
                 counter_delay=delay)
        seen = {}
        for t in times:
            w.at(t, lambda t=t: seen.update({t: s.screen_fake.rec[1]}))
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(31, press(s, sv.ACTION_NAV_BACK))
        s.run()
        return seen

    def test_counter_counts_from_the_scenes_data(self):
        seen = self.sample(0, (20.76, 25.01))
        self.assertAlmostEqual(seen[20.76], 0.75, delta=0.1)
        self.assertAlmostEqual(seen[25.01], 5.0, delta=0.1)

    def test_delayed_reset_lines_up_with_the_picture(self):
        seen = self.sample(3, (22.76, 23.26, 23.51, 28.01))
        self.assertGreater(seen[22.76], 10, "old clip until the cut reaches the screen")
        self.assertLess(seen[23.26], 0.6, "reset with the cut, not half a second later")
        self.assertAlmostEqual(seen[28.01], 5.0, delta=0.26)

    def test_implausible_clip_start_ignored(self):
        class Stale(Capture):
            @property
            def clip_since(self):
                return 1.0 if self._scenes_passed() else self._rec_t0
        w = World()
        s = make(w, capture=lambda w_, m: Stale(w_, m, scenes_at=(20,), split_lag=0.5))
        seen = {}
        w.at(21.01, lambda: seen.update(v=s.screen_fake.rec[1]))
        w.at(5, press(s, sv.ACTION_RECORD))
        w.at(22, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertLess(seen["v"], 1, "counts from when the split was noticed instead")

    def test_recorder_reports_when_the_gop_arrived(self):
        import datetime
        from test_clips import gop, pat, pmt, a1, Sink, clips as cl
        d = datetime.datetime(2007, 6, 14, 10, 15, 3)
        with tempfile.TemporaryDirectory() as folder:
            demux = cl.HdvDemux()
            rec = cl.HdvClipRecorder(folder, lambda m: None, cl.ClipSplitter(),
                                     lambda p, m: Sink(p, m), demux)
            now = [1.0]
            rec.clock = lambda: now[0]
            rec.feed(*demux.feed(pat() + pmt() + gop(1) + a1((0, 0, 1, 0), d)))
            now[0] = 2.0
            rec.feed(*demux.feed(gop(2) + a1((0, 9, 0, 0), d, scene=True)))
            now[0] = 3.0                      # the split is decided when GOP 3 starts
            rec.feed(*demux.feed(gop(3)))
            self.assertEqual(rec.clips, 2)
            self.assertEqual(rec.clip_since, 2.0)
            rec.close()


class FreezingKodi(Player):
    """Like Kodi 21 on media08. PROBE_S after its first data it has probed the
    stream, from its buffer even if no more data comes (kodi.old.log
    2026-12-06 22:37), and shows the picture. While it's opening, a stop
    freezes it for good if refresh-rate switching is on: the stop aborts the
    probe, the player thread goes on to switch the display and waits for the
    main thread, which is waiting for it (kodi.log 2026-12-07 14:07:35, after
    10 s of probing ~1 s of HDV). With switching off there's no switch."""
    PROBE_S = 3.8

    def play(self, url):
        super().play(url)
        self.first_data = None

    def is_playing_video(self):
        return self.is_playing() and self.first_data is not None \
            and self.w.t >= self.first_data + self.PROBE_S

    def tick(self, dt):
        if self.started is not None and self.first_data is None and self.w.data(self.w.t):
            self.first_data = self.w.t

    def stop_quietly(self):
        if self.is_playing() and not self.is_playing_video() and self.w.switching:
            self.w.ev("kodi.frozen")
        super().stop_quietly()


def run_freezing(w, until):
    kodi = FreezingKodi(w)
    s = make(w, player=kodi)
    t = [0.0]

    def ticker():
        kodi.tick(sv.TICK_S)
        t[0] += sv.TICK_S
        if t[0] < until:
            w.at(w.t + sv.TICK_S, ticker)
    w.at(0, ticker)
    w.at(until, press(s, sv.ACTION_NAV_BACK))
    s.run()
    return s


class TestNoStopWhileKodiOpens(unittest.TestCase):
    """The session turns Kodi's refresh switching off: stops while Kodi opens
    are then safe and immediate. STUCK: it stayed on (the setting couldn't be
    changed), so stops wait for the picture."""
    STUCK = False

    def world(self, **kw):
        w = World(**kw)
        w.switch_off_fails = self.STUCK
        return w

    def waits(self, s):
        return [float(m.split()[1]) for m in s.logs if "finish opening" in m]

    def setUp(self):
        self.base = self.world()
        run_freezing(self.base, 6)
        self.p = self.base.play_started
        self.assertIsNotNone(self.p)

    def test_format_switch_just_after_play(self):
        # HDV tape runs into DV 1.2 s after Kodi was told to play.
        sw = self.p + 1.2
        w = self.world(mode=lambda t: "hdv" if t < sw else "dv")
        s = run_freezing(w, 20)
        self.assertNotIn("kodi.frozen", w.names())
        if self.STUCK:
            self.assertTrue(self.waits(s), s.logs)
            self.assertLess(max(self.waits(s)), FreezingKodi.PROBE_S + 0.5,
                            "stops once the picture is up")
        else:
            self.assertFalse(self.waits(s), s.logs)
        self.assertGreaterEqual(w.names().count("player.play"), 2, "plays the new format")

    def test_format_switch_back_just_after_play(self):
        # The 0.7.4 freeze: DV -> HDV, Kodi opens HDV, 1 s later the tape is
        # back to DV and HDV data stops; Kodi goes on probing its buffer.
        w = self.world(mode=lambda t: "hdv" if t < self.p + 1.0 or t > self.p + 20 else "dv",
                       data=lambda t: t < self.p + 1.0 or t > self.p + 6)
        run_freezing(w, 30)
        self.assertNotIn("kodi.frozen", w.names())

    def test_tape_paused_just_after_play(self):
        pause = self.p + 1.2
        w = self.world(transport=timeline((0, PLAY), (pause, PAUSE)))
        run_freezing(w, 15)
        self.assertNotIn("kodi.frozen", w.names())

    def test_exit_just_after_play(self):
        w = self.world()
        kodi = FreezingKodi(w)
        s = make(w, player=kodi)

        def ticker():
            kodi.tick(sv.TICK_S)
            w.at(w.t + sv.TICK_S, ticker)
        w.at(0, ticker)
        w.at(self.p + 1.2, press(s, sv.ACTION_NAV_BACK))
        s.run()
        self.assertNotIn("kodi.frozen", w.names())
        limit = sv.OPEN_GRACE_S + 2 if self.STUCK else 1
        self.assertLess(w.t, self.p + 1.2 + limit)


class TestNoStopWhileKodiOpensSwitchingStuckOn(TestNoStopWhileKodiOpens):
    STUCK = True


class TestFormatKeepsChanging(unittest.TestCase):
    def test_dv_hdv_dv_within_seconds_gives_up_cleanly(self):
        # Last night's tape: DV, then old HDV showing through for ~10 s, then DV.
        w = World(mode=lambda t: "dv" if t < 10 or t > 20 else "hdv")
        s = run_freezing(w, 60)
        self.assertNotIn("kodi.frozen", w.names())
        self.assertTrue(any("giving up" in m for m in s.logs), s.logs)
        self.assertTrue(any("keeps changing format" in m for m in s.notes), s.notes)
        self.assertEqual(commands(w), ["stop"], "tape stopped, not left playing")
        self.assertLess(w.t, 22, "exited at once")
        n = w.names()
        self.assertEqual(n[-1], "screen.close")
        self.assertIn("refresh.release", n)

    def test_giving_up_with_the_tape_already_stopped_sends_nothing(self):
        w = World(mode=lambda t: "dv" if t < 10 or t > 20 else "hdv")
        s = run_freezing(w, 60)
        s.kind = None
        s.stop_tape()
        self.assertEqual(commands(w), ["stop"], "only the give-up's own stop")

    def test_switches_far_apart_are_followed(self):
        w = World(mode=lambda t: "dv" if t < 10 or t > 40 else "hdv")
        s = run_freezing(w, 60)
        self.assertNotIn("kodi.frozen", w.names())
        self.assertFalse(any("giving up" in m for m in s.logs), s.logs)
        self.assertEqual(sum("camera switched" in m for m in s.logs), 2, s.logs)
        self.assertGreaterEqual(w.t, 60)
