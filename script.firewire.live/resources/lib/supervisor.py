"""Session state machine: connect, detect HDV/DV, capture, play, watch, restart,
record, reset the bus. No Kodi imports: everything it touches is injected, so it
can be tested with fakes and a virtual clock (see tests/test_supervisor.py).

Interfaces it expects (duck-typed):

  clock.now() -> float                  monotonic seconds
  clock.sleep(s) -> bool                wait s seconds; True if the app must abort
  bus.find_camera(guid) -> node|None
  bus.signal_mode(node) -> "hdv"|"dv"|None
  bus.reset()
  make_capture(mode) -> capture         see capture.Capture: last_data, alive(),
                                        stalled(s), stop()->clean, stderr_tail(),
                                        recording, start_recording(folder),
                                        stop_recording(), error
  player.play(url), player.stop_quietly(), player.is_playing(),
  player.is_playing_video(), player.user_stopped, player.expect_stop
  screen.show(), screen.close(), screen.set_status(text|None),
  screen.set_recording(seconds|None)
  refresh.engage(), refresh.release()
  log(msg, error=False), notify(msg)
"""

HDV, DV = "hdv", "dv"

ACTION_PREVIOUS_MENU = 10
ACTION_STOP = 13
ACTION_NAV_BACK = 92
ACTION_RECORD = 170
QUIT_ACTIONS = {ACTION_PREVIOUS_MENU, ACTION_STOP, ACTION_NAV_BACK}

MODE_AUTO, MODE_HDV, MODE_DV = 0, 1, 2

FIRST_DATA_TIMEOUT_S = 8
STALL_S = 5
PLAY_TIMEOUT_S = 15
RESET_SETTLE_S = 2
TICK_S = 0.25


class FatalError(Exception):
    """Raised by injected objects for errors the session can't recover from
    (e.g. no permission on /dev/fw*). The session notifies and ends."""


class Config:
    def __init__(self, port=12345, forced=MODE_AUTO, guid="", rec_folder="/srv/firewire-live",
                 log_file="/tmp/firewire-live.log"):
        self.port = port
        self.forced = forced
        self.guid = guid
        self.rec_folder = rec_folder
        self.log_file = log_file


class Supervisor:
    def __init__(self, cfg, clock, bus, make_capture, player, screen, refresh, log, notify,
                 fatal_errors=(FatalError,)):
        self.cfg = cfg
        self.clock = clock
        self.bus = bus
        self.make_capture = make_capture
        self.player = player
        self.screen = screen
        self.refresh = refresh
        self.log = log
        self.notify = notify
        self.fatal_errors = tuple(fatal_errors)
        self.quit = False
        self.aborted = False
        self.toggle_record = False
        self.recording = False
        self.rec_started = None
        self.cap = None
        self.need_reset = False

    # --- input -------------------------------------------------------------

    def on_action(self, action_id, button=0):
        if action_id in QUIT_ACTIONS:
            self.quit = True
        elif action_id == ACTION_RECORD:
            self.toggle_record = True
        elif action_id:
            self.log(f"ignored action {action_id} (button {button})")

    def should_stop(self):
        return self.quit or self.aborted or self.player.user_stopped

    def wait(self, seconds):
        """Sleep in ticks, servicing the record button. False = time to stop."""
        end = self.clock.now() + seconds
        while self.clock.now() < end:
            if self.clock.sleep(TICK_S):
                self.aborted = True
            if self.should_stop():
                return False
            self.handle_record()
        return True

    # --- recording ---------------------------------------------------------

    def _recording_off(self):
        self.recording, self.rec_started = False, None

    def handle_record(self):
        if self.toggle_record:
            self.toggle_record = False
            self.recording = not self.recording
            self.rec_started = self.clock.now() if self.recording else None
            self.log("record " + ("ON" if self.recording else "OFF"))
            if not self.recording and self.cap:
                self.cap.stop_recording()
        if self.cap and self.cap.alive():
            if self.recording and not self.cap.recording and self.cap.last_data:
                try:
                    self.cap.start_recording(self.cfg.rec_folder)
                except OSError as e:
                    self.log(f"cannot record: {e}", error=True)
                    self.notify(f"Cannot record to {self.cfg.rec_folder}")
                    self._recording_off()
            if self.cap.error:
                self.notify("Recording stopped: " + self.cap.error)
                self.cap.error = None
                self._recording_off()
        self.screen.set_recording(
            self.clock.now() - self.rec_started if self.recording else None)

    # --- capture lifecycle ---------------------------------------------------

    def pick_mode(self, node):
        if self.cfg.forced == MODE_HDV:
            return HDV
        if self.cfg.forced == MODE_DV:
            return DV
        return self.bus.signal_mode(node)

    def stop_capture(self):
        if self.cap:
            if not self.cap.stop():
                self.need_reset = True
            self.cap = None

    def run_once(self):
        """One capture session: returns when it should be restarted."""
        if self.need_reset:
            self.log("resetting FireWire bus")
            self.bus.reset()
            self.need_reset = False
            if not self.wait(RESET_SETTLE_S):
                return

        node = self.bus.find_camera(self.cfg.guid)
        if node is None:
            self.screen.set_status("Connect a FireWire camera")
            self.wait(1)
            return
        mode = self.pick_mode(node)
        if mode is None:
            self.screen.set_status("Waiting for camera…")
            self.wait(1)
            return

        self.screen.set_status(f"Waiting for {mode.upper()} signal…")
        self.cap = self.make_capture(mode)
        deadline = self.clock.now() + FIRST_DATA_TIMEOUT_S
        while self.cap.last_data is None and self.cap.alive() and self.clock.now() < deadline:
            if not self.wait(TICK_S):
                return
        if self.cap.last_data is None:
            tail = self.cap.stderr_tail()
            self.log(f"no data from camera ({mode}): " + " | ".join(tail))
            self.need_reset = True  # a stuck connection is the usual cause
            if not self.cap.alive() and tail:
                self.screen.set_status(f"ffmpeg error: {tail[-1][:90]}  (see {self.cfg.log_file})")
                self.wait(4)
            return

        self.player.expect_stop = False
        self.player.play(f"udp://@127.0.0.1:{self.cfg.port}")
        deadline = self.clock.now() + PLAY_TIMEOUT_S
        while not self.player.is_playing_video() and self.clock.now() < deadline:
            if not self.wait(TICK_S) or not self.cap.alive():
                return
        if not self.player.is_playing_video():
            self.log("Kodi did not start playing the stream")
            return
        self.screen.show()        # back on top of the fullscreen video window
        self.screen.set_status(None)
        self.log(f"playing {mode}")

        last_poll = self.clock.now()
        while self.wait(TICK_S):
            if not self.cap.alive():
                self.log("ffmpeg exited: " + " | ".join(self.cap.stderr_tail()))
                return
            if self.cap.stalled(STALL_S):
                self.log("stream stalled")
                return
            if not self.player.is_playing():
                self.log("Kodi stopped playing; restarting playback")
                return
            if self.cfg.forced == MODE_AUTO and self.clock.now() - last_poll >= 1:
                last_poll = self.clock.now()
                now = self.bus.signal_mode(node)
                if now and now != mode:
                    self.log(f"camera switched {mode} -> {now}")
                    return

    def run(self):
        self.log("start")
        self.refresh.engage()
        self.screen.show()
        try:
            while not self.should_stop():
                try:
                    self.run_once()
                except self.fatal_errors as e:
                    self.log(str(e), error=True)
                    self.notify(str(e))
                    break
                finally:
                    if not self.should_stop():
                        self.screen.set_status("Reconnecting…")
                    else:
                        self.refresh.release()  # before the final stop, so the display switches back
                    self.player.stop_quietly()
                    self.stop_capture()
        finally:
            # Restore first, so this last stop switches the display back.
            self.refresh.release()
            self.player.stop_quietly()
            self.stop_capture()
            self.screen.close()
            self.log("stopped")
