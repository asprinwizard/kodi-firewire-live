"""Session state machine: connect, detect HDV/DV, capture, play, watch, pause,
restart, record, reset the bus. No Kodi imports: everything it touches is
injected, so it can be tested with fakes and a virtual clock
(see tests/test_supervisor.py).

Interfaces it expects (duck-typed):

  clock.now() -> float                  monotonic seconds
  clock.sleep(s) -> bool                wait s seconds; True if the app must abort
  bus.find_camera(guid) -> node|None
  bus.signal_mode(node) -> "hdv"|"dv"|None
  bus.transport_state(node) -> (code, opcode, operand, text)|None   (AV/C)
  bus.reset()
  make_capture(mode) -> capture         see capture.Capture: last_data, alive(),
                                        stalled(s), stop()->clean, stderr_tail(),
                                        recording, start_recording(folder),
                                        stop_recording(), forget_preroll(), error
  player.play(url), player.stop_quietly(), player.is_playing(),
  player.is_playing_video(), player.position() -> s|None,
  player.user_stopped, player.expect_stop
  screen.show(), screen.close(), screen.set_status(text|None),
  screen.set_recording(state, elapsed)  state None|"armed"|"rec"; elapsed s|None
  refresh.engage(), refresh.release()
  log(msg, error=False), notify(msg)

Design (SPEC-0.3, F1/F4, T1 results):
- Data arriving is the primary signal. The camera's transport state (play,
  pause, stop, wind, no tape) labels the screen and decides whether a lack of
  data is a fault.
- The capture process stays up while the tape is paused or stopped: it just
  waits, and picks up the picture as soon as the tape plays. It's only killed
  (which needs a bus reset afterwards) when the camera says it's playing but
  nothing arrives, or the format changes.
- When the tape pauses, Kodi's playback is stopped (black screen with a label)
  and restarted on resume, so Kodi's buffer, and the delay, don't grow.
- Recording is an intent: while it's on and there's no footage, it's armed;
  a file is written while footage flows.
"""

HDV, DV = "hdv", "dv"

ACTION_PREVIOUS_MENU = 10
ACTION_STOP = 13
ACTION_NAV_BACK = 92
ACTION_RECORD = 170
QUIT_ACTIONS = {ACTION_PREVIOUS_MENU, ACTION_STOP, ACTION_NAV_BACK}

MODE_AUTO, MODE_HDV, MODE_DV = 0, 1, 2

# Transport kinds
PLAYING, LIVE, PAUSED, STOPPED, FFWD, REWIND, NO_TAPE, UNKNOWN = (
    "playing", "live", "paused", "stopped", "ffwd", "rewind", "no tape", "unknown")
NOT_PLAYING = {PAUSED, STOPPED, FFWD, REWIND, NO_TAPE}
LABELS = {PAUSED: "Tape paused", STOPPED: "Tape stopped", FFWD: "Fast-forward",
          REWIND: "Rewind", NO_TAPE: "No tape"}

FIRST_DATA_TIMEOUT_S = 8   # camera says playing (or can't say), but no data: fault
STALL_S = 5                # data stopped while the camera says playing: fault
GAP_S = 1.0                # data gap long enough to ask the camera why
PLAY_TIMEOUT_S = 15
RESET_SETTLE_S = 2
TICK_S = 0.25
POLL_S = 0.5               # transport/signal query interval when there's no picture
POLL_LIVE_S = 1.0          # ... and while there is
BACKOFF_S = (0, 10, 30, 60)    # delay before retry after the Nth consecutive fault
RESET_MIN_INTERVAL_S = 300     # after the first fault, at most one bus reset per 5 min
EXIT_RETRY_S = 1
DRIFT_SETTLE_S = 3         # let Kodi's start-up buffering settle before the baseline
DRIFT_LOG_S = 10           # how often to log the latency drift


def classify(st):
    """AV/C TRANSPORT STATE response -> transport kind (see SPEC-0.3, T1)."""
    if st is None:
        return UNKNOWN
    code, opcode, operand = st[0], st[1], st[2]
    if code not in (0x0B, 0x0C):          # IN TRANSITION / STABLE
        return UNKNOWN
    if opcode == 0xC1:
        return NO_TAPE
    if opcode == 0xC2:
        return LIVE                       # record / record-pause: camera mode
    if opcode == 0xC3:
        if operand == 0x75:
            return PLAYING
        if operand in (0x7D, 0x6D):
            return PAUSED
        if 0x30 <= operand <= 0x3F:
            return FFWD                   # cue
        if 0x40 <= operand <= 0x4F or operand == 0x65:
            return REWIND                 # review / reverse
        return UNKNOWN                    # slow motion etc.: let the data decide
    if opcode == 0xC4:
        return {0x60: STOPPED, 0x65: REWIND, 0x75: FFWD}.get(operand, STOPPED)
    return UNKNOWN


class FatalError(Exception):
    """Raised by injected objects for errors the session can't recover from
    (e.g. no permission on /dev/fw*). The session notifies and ends."""


class Config:
    def __init__(self, port=12345, forced=MODE_AUTO, guid="", rec_folder="/srv/firewire-live",
                 log_file="/tmp/firewire-live.log", wait_for_footage=True, close_on_pause=True,
                 counter_per_clip=True):
        self.port = port
        self.forced = forced
        self.guid = guid
        self.rec_folder = rec_folder
        self.log_file = log_file
        self.wait_for_footage = wait_for_footage
        self.close_on_pause = close_on_pause
        self.counter_per_clip = counter_per_clip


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
        # recording
        self.recording = False       # the user's intent (armed or writing)
        self.rec_pressed = None      # when Record was pressed
        self.clip_started = None     # when the current file started
        self.clip_footage = 0.0      # seconds of footage written to it
        self.clips_seen = None       # cap.clips when the current file started
        self.rec_tick = None         # last handle_record() time
        # capture
        self.cap = None
        self.mode = None
        self.node = None
        self.phase = None            # None (no capture) | "waiting" | "opening" | "live"
        self.phase_since = 0.0
        self.need_reset = False
        # camera state
        self.kind = UNKNOWN
        self.kind_since = 0.0
        self.last_poll = None
        # fault back-off
        self.faults = 0
        self.next_try = 0.0
        self.last_reset = None
        # latency drift (F2): how far Kodi's playback clock has fallen behind the
        # wall clock since the picture appeared = latency added since then
        self.drift_base = None
        self.drift_logged = None
        self.drift = None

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

    # --- camera state --------------------------------------------------------

    def poll(self, every):
        """Ask the camera its transport state (and, in Auto, its signal mode)
        at most once per `every` seconds. Returns a new mode if it changed."""
        now = self.clock.now()
        if self.node is None or (self.last_poll is not None and now - self.last_poll < every):
            return None
        self.last_poll = now
        kind = classify(self.bus.transport_state(self.node))
        if kind != self.kind:
            self.log(f"camera: {kind}")
            self.kind, self.kind_since = kind, now
        if self.cfg.forced == MODE_AUTO:
            m = self.bus.signal_mode(self.node)
            if m and self.mode and m != self.mode:
                return m
        return None

    def data_flowing(self):
        ld = self.cap.last_data if self.cap else None
        return ld is not None and self.clock.now() - ld < GAP_S

    def footage(self):
        """Data that should be recorded: flowing, and (if waiting for footage)
        not a paused/winding tape sending still or trick-play frames."""
        if not self.data_flowing():
            return False
        return not self.cfg.wait_for_footage or self.kind not in NOT_PLAYING

    # --- recording ---------------------------------------------------------

    def _stop_file(self):
        if self.cap and self.cap.recording:
            self.cap.stop_recording()
        self.clip_started = None

    def handle_record(self):
        now = self.clock.now()
        if self.toggle_record:
            self.toggle_record = False
            self.recording = not self.recording
            self.rec_pressed = now if self.recording else None
            self.log("record " + ("ON" if self.recording else "OFF"))
            if not self.recording:
                self._stop_file()
        if self.cap and self.cap.alive():
            if self.cap.error:
                self.notify("Recording stopped: " + self.cap.error)
                self.cap.error = None
                self.recording, self.rec_pressed = False, None
                self._stop_file()
            elif self.recording and not self.cap.recording and self.footage():
                try:
                    self.cap.start_recording(self.cfg.rec_folder)
                    self.clip_started = now
                    self.clip_footage = 0.0
                    self.clips_seen = self.cap.clips
                except OSError as e:
                    self.log(f"cannot record: {e}", error=True)
                    self.notify(f"Cannot record to {self.cfg.rec_folder}")
                    self.recording, self.rec_pressed = False, None
            elif not self.cap.recording and not self.footage():
                # Pre-roll must not reach back into a pause (DV still frames).
                self.cap.forget_preroll()
        if self.clip_started is not None and not (self.cap and self.cap.recording):
            self.clip_started = None          # file closed underneath us (restart)
        if self.clip_started is not None and self.cap.clips != self.clips_seen:
            # The capture started a new file by itself (scene change): new clip.
            self.clips_seen = self.cap.clips
            self.clip_started, self.clip_footage = now, 0.0
        # Count only footage actually written: with "continue the same file" a
        # pause leaves no gap in the file, so it mustn't run the counter either.
        writing = self.clip_started is not None and self.footage()
        if writing and self.rec_tick is not None:
            self.clip_footage += now - max(self.rec_tick, self.clip_started)
        self.rec_tick = now
        if not self.recording:
            self.screen.set_recording(None, None)
        elif self.clip_started is not None:
            elapsed = self.clip_footage if self.cfg.counter_per_clip else now - self.rec_pressed
            self.screen.set_recording("rec" if writing else "armed", elapsed)
        else:
            self.screen.set_recording(
                "armed", None if self.cfg.counter_per_clip else now - self.rec_pressed)

    # --- capture lifecycle ---------------------------------------------------

    def pick_mode(self, node):
        if self.cfg.forced == MODE_HDV:
            return HDV
        if self.cfg.forced == MODE_DV:
            return DV
        return self.bus.signal_mode(node)

    def set_phase(self, phase):
        self.phase, self.phase_since = phase, self.clock.now()

    def waiting_status(self):
        if self.kind in NOT_PLAYING:
            return LABELS[self.kind]
        return f"Waiting for {self.mode.upper()} signal…" if self.mode else "Waiting for camera…"

    def teardown(self, fault=False, reset=False, why=None):
        """Stop playback and the capture. fault: a camera that should be
        sending isn't; back off before retrying and reset the bus if the
        capture had to be killed. reset: reset regardless (format change)."""
        now = self.clock.now()
        if why:
            self.log(why)
        self.player.stop_quietly()
        self._stop_file()
        clean = True
        if self.cap:
            clean = self.cap.stop()
            self.cap = None
        self.set_phase(None)
        if fault:
            self.faults += 1
            self.next_try = now + BACKOFF_S[min(self.faults, len(BACKOFF_S)) - 1]
            if not clean and (self.faults == 1 or self.last_reset is None
                              or now - self.last_reset >= RESET_MIN_INTERVAL_S):
                self.need_reset = True
        elif reset and not clean:
            self.need_reset = True
        if not self.should_stop():
            self.screen.set_status("Reconnecting…")

    def start(self):
        """No capture running: find the camera and start one."""
        now = self.clock.now()
        if now < self.next_try:
            return
        if self.need_reset:
            self.log("resetting FireWire bus")
            self.bus.reset()
            self.need_reset = False
            self.last_reset = now
            self.next_try = now + RESET_SETTLE_S
            return
        self.node = self.bus.find_camera(self.cfg.guid)
        if self.node is None:
            self.screen.set_status("Connect a FireWire camera")
            self.next_try = now + 1
            return
        self.last_poll = None
        self.poll(0)
        mode = self.pick_mode(self.node)
        if mode is None:
            self.screen.set_status("Waiting for camera…")
            self.next_try = now + 1
            return
        self.mode = mode
        self.cap = self.make_capture(mode)
        self.set_phase("waiting")
        self.screen.set_status(self.waiting_status())

    def play(self):
        self.player.expect_stop = False
        self.player.play(f"udp://@127.0.0.1:{self.cfg.port}")
        self.drift_base = self.drift = None
        self.set_phase("opening")

    def _tape_halted(self):
        """Data stopped: if the camera says the tape isn't playing, stop Kodi
        (it would otherwise keep a growing buffer) and wait, keeping the
        capture. Returns True if it did."""
        self.poll(0)
        if self.kind not in NOT_PLAYING:
            return False
        self.log(f"tape {self.kind}: waiting")
        self.player.stop_quietly()
        if self.cfg.close_on_pause:
            self._stop_file()
        self.set_phase("waiting")
        self.screen.set_status(self.waiting_status())
        return True

    def step(self):
        """One tick of the state machine."""
        if self.cap is None:
            self.start()
            return
        now = self.clock.now()

        if not self.cap.alive():
            # e.g. the tape stopped: ffmpeg exits by itself (dvgrab waits). Not a fault: start a
            # new capture straight away, which waits for the tape to play.
            tail = self.cap.stderr_tail()
            short_lived = now - self.phase_since < 2 and self.phase == "waiting"
            self.teardown(why="receiver exited: " + " | ".join(tail[-3:]))
            self.next_try = now + EXIT_RETRY_S
            if short_lived and tail:
                self.screen.set_status(f"Receiver error: {tail[-1][:90]}  (see {self.cfg.log_file})")
                self.next_try = now + 4
            return

        live = self.phase in ("opening", "live")
        new_mode = self.poll(POLL_LIVE_S if live and self.data_flowing() else POLL_S)
        if new_mode:
            self.teardown(reset=True, why=f"camera switched {self.mode} -> {new_mode}")
            return

        if self.phase == "waiting":
            if self.data_flowing():
                self.faults = 0
                self.poll(0)              # fresh state, e.g. just resumed
                if self.kind in NOT_PLAYING:
                    self.log(f"data while {self.kind}: showing it")
                self.play()
                return
            self.screen.set_status(self.waiting_status())
            # Only a fault if the camera says it's sending (or can't say).
            expecting = self.kind not in NOT_PLAYING
            since = max(self.phase_since, self.kind_since)
            if expecting and now - since >= FIRST_DATA_TIMEOUT_S:
                tail = self.cap.stderr_tail()
                self.teardown(fault=True, why=f"no data from camera ({self.mode}, {self.kind}): "
                              + " | ".join(tail))
            return

        if self.phase == "opening":
            if not self.data_flowing() and self._tape_halted():
                return
            if self.player.is_playing_video():
                self.screen.show()        # back on top of the fullscreen video window
                self.screen.set_status(None)
                self.log(f"playing {self.mode}")
                self.set_phase("live")
            elif now - self.phase_since >= PLAY_TIMEOUT_S:
                self.teardown(why="Kodi did not start playing the stream")
            return

        # live
        if not self.data_flowing():
            if self._tape_halted():
                return
            if self.cap.stalled(STALL_S):
                self.teardown(fault=True, why=f"stream stalled ({self.kind})")
                return
        elif self.kind in NOT_PLAYING and self.cfg.wait_for_footage and self.cfg.close_on_pause:
            self._stop_file()             # DV still/trick-play frames: not footage
        if not self.player.is_playing():
            self.log("Kodi stopped playing; restarting playback")
            self.play()
            return
        self._measure_drift(now)

    def _measure_drift(self, now):
        if now - self.phase_since < DRIFT_SETTLE_S:
            return
        pos = self.player.position()
        if pos is None:
            return
        if self.drift_base is None:
            self.drift_base, self.drift_logged = (now, pos), now
            return
        t0, p0 = self.drift_base
        self.drift = (now - t0) - (pos - p0)
        if now - self.drift_logged >= DRIFT_LOG_S:
            self.drift_logged = now
            self.log(f"latency drift: {self.drift:+.2f} s")

    def run(self):
        self.log("start")
        self.refresh.engage()
        self.screen.show()
        try:
            while not self.should_stop():
                try:
                    self.step()
                except self.fatal_errors as e:
                    self.log(str(e), error=True)
                    self.notify(str(e))
                    break
                if not self.wait(TICK_S):
                    break
        finally:
            # Restore first, so this last stop switches the display back.
            self.refresh.release()
            self.player.stop_quietly()
            self._stop_file()
            if self.cap:
                self.cap.stop()
                self.cap = None
            self.screen.close()
            self.log("stopped")
