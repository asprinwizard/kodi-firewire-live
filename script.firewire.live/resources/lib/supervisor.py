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
  bus.command(node, name) -> accepted   tape commands, names as firewire.COMMANDS
  bus.camera_name(node) -> "Make Model"|None
  bus.reset()
  make_capture(mode) -> capture         see capture.Capture: last_data, alive(),
                                        stalled(s), stop()->clean, stderr_tail(),
                                        recording, start_recording(folder),
                                        stop_recording(), forget_preroll(), error,
                                        listening_since (Kodi receiving since),
                                        clip_since (current file's data since)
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
- The remote's transport buttons drive the tape (AV/C). Stop stops a moving
  tape and exits if it's already stopped. A command the camera accepts is
  trusted over its reported state for a while, as some cameras (Panasonic
  DVX100B) keep reporting the old state for seconds.
- The on-screen counter is delayed by the preview's latency, so a new clip's
  counter starts when its first picture reaches the screen.
- Recording is an intent: while it's on and there's no footage, it's armed;
  a file is written while footage flows.
"""
import collections
import os

HDV, DV = "hdv", "dv"

ACTION_PREVIOUS_MENU = 10
ACTION_PAUSE = 12
ACTION_STOP = 13
ACTION_PLAYER_FORWARD = 77
ACTION_PLAYER_REWIND = 78
ACTION_PLAYER_PLAY = 79
ACTION_NAV_BACK = 92
ACTION_RECORD = 170
ACTION_PLAYER_PLAYPAUSE = 229
QUIT_ACTIONS = {ACTION_PREVIOUS_MENU, ACTION_NAV_BACK}
TAPE_ACTIONS = {ACTION_STOP, ACTION_PAUSE, ACTION_PLAYER_FORWARD, ACTION_PLAYER_REWIND,
                ACTION_PLAYER_PLAY, ACTION_PLAYER_PLAYPAUSE}

MODE_AUTO, MODE_HDV, MODE_DV = 0, 1, 2

# Transport kinds
PLAYING, LIVE, PAUSED, STOPPED, FFWD, REWIND, NO_TAPE, UNKNOWN = (
    "playing", "live", "paused", "stopped", "ffwd", "rewind", "no tape", "unknown")
NOT_PLAYING = {PAUSED, STOPPED, FFWD, REWIND, NO_TAPE}
LABELS = {PAUSED: "Tape paused", STOPPED: "Tape stopped", FFWD: "Fast-forward",
          REWIND: "Rewind", NO_TAPE: "No tape"}
TAPE_IN_USE = {PLAYING, PAUSED, FFWD, REWIND}    # Stop stops it; otherwise Stop exits

# Tape commands (names as firewire.COMMANDS): the state they lead to, and
# whether it's a PLAY-mode state (cue/review) rather than a wind.
COMMANDS = {"play": (PLAYING, True), "pause": (PAUSED, True), "stop": (STOPPED, False),
            "cue": (FFWD, True), "review": (REWIND, True),
            "wind forward": (FFWD, False), "wind rewind": (REWIND, False)}
COMMAND_TRUST_S = 10       # believe an accepted command over a stale reported state
STILLS_AFTER_S = 2.5       # data still arriving this long after the tape halted: stills
TAPE_BUTTON_S = 2          # Kodi stopping playback this soon after a tape button: not an exit
SPLIT_LATE_MAX_S = 3       # a clip start reported further back than this is ignored
OPEN_GRACE_S = 10          # longest wait for Kodi to finish opening before stopping it
FLAP_WINDOW_S = 20         # a second format switch within this long: give up
LATENCY_MAX_S = 15         # a measured preview latency above this is a bad reading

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


def folder_name(camera):
    """A safe folder name for a camera ("Panasonic AG-DVX100B")."""
    name = "".join("-" if c in '/\\:*?"<>|' or ord(c) < 32 else c for c in camera or "")
    return name.strip(" .") or "Unknown camera"


class FatalError(Exception):
    """Raised by injected objects for errors the session can't recover from
    (e.g. no permission on /dev/fw*). The session notifies and ends."""


class Config:
    def __init__(self, port=12345, forced=MODE_AUTO, guid="", rec_folder="/srv/firewire-live",
                 log_file="/var/tmp/firewire-live.log", wait_for_footage=True, close_on_pause=True,
                 counter_per_clip=True, camera_folders=False, counter_delay=None):
        self.port = port
        self.forced = forced
        self.guid = guid
        self.rec_folder = rec_folder
        self.log_file = log_file
        self.wait_for_footage = wait_for_footage
        self.close_on_pause = close_on_pause
        self.counter_per_clip = counter_per_clip
        self.camera_folders = camera_folders    # recordings in a folder per camera model
        self.counter_delay = counter_delay      # seconds; None: the measured latency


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
        self.last_switch = None     # clock time of the last DV/HDV switch
        self.toggle_record = False
        self.tape_actions = []       # remote transport buttons, oldest first
        self.last_tape_button = None # when one was last pressed
        self.kodi_stop_at = None     # when a stop by Kodi alone was taken as Stop
        # recording
        self.recording = False       # the user's intent (armed or writing)
        self.rec_pressed = None      # when Record was pressed
        self.clip_started = None     # when the current file started
        self.clip_footage = 0.0      # seconds of footage written to it
        self.clips_seen = None       # cap.clips when the current file started
        self.rec_tick = None         # last handle_record() time
        self.counter_hist = collections.deque()   # (time, counter value) for the delay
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
        self.play_mode = False       # kind came from a PLAY state (so FF/REW cue)
        self.commanded = None        # (kind, play_mode, stale kind, until) after a command
        self.last_poll = None
        self.camera = None           # "Make Model"
        # fault back-off
        self.faults = 0
        self.next_try = 0.0
        self.last_reset = None
        # latency drift (F2): how far Kodi's playback clock has fallen behind the
        # wall clock since the picture appeared = latency added since then
        self.drift_base = None
        self.drift_logged = None
        self.drift = None
        self.latency = None          # measured preview delay, s

    # --- input -------------------------------------------------------------

    def on_action(self, action_id, button=0):
        if action_id in QUIT_ACTIONS:
            if not self.quit:
                self.log("Back pressed: exit")
            self.quit = True
        elif action_id == ACTION_RECORD:
            self.toggle_record = True
        elif action_id in TAPE_ACTIONS:
            # Kodi acts on these too (stops, pauses or speeds up its own
            # playback): see should_stop().
            now = self.clock.now()
            if action_id == ACTION_STOP and self.kodi_stop_at is not None \
                    and now - self.kodi_stop_at < TAPE_BUTTON_S:
                self.log("Stop: already acted on through Kodi's stop")
                return
            self.last_tape_button = now
            self.tape_actions.append(action_id)
        elif action_id:
            self.log(f"ignored action {action_id} (button {button})")

    def should_stop(self):
        if self.player.user_stopped:
            self.player.user_stopped = False
            now = self.clock.now()
            if self.last_tape_button is None or now - self.last_tape_button >= TAPE_BUTTON_S:
                # Not Kodi's own reaction to a button we saw: the Stop button went
                # to Kodi alone, as it does while Kodi is opening the stream (its
                # window has the remote until our overlay is back on top; seen
                # 2026-12-07 14:18:53). Act on it as our Stop: stop the tape, or
                # exit if it's stopped already.
                self.log("Kodi stopped playback (Stop button): treating it as Stop")
                self.last_tape_button = self.kodi_stop_at = now
                self.tape_actions.append(ACTION_STOP)
        return self.quit or self.aborted

    def wait(self, seconds):
        """Sleep in ticks, servicing the record button. False = time to stop."""
        end = self.clock.now() + seconds
        while self.clock.now() < end:
            if self.clock.sleep(TICK_S):
                self.aborted = True
            if self.should_stop():
                return False
            self.handle_tape()
            if self.should_stop():
                return False
            self.handle_record()
        return True

    # --- tape transport (remote buttons) -------------------------------------

    def tape_command(self, action):
        """The command for a remote button in the current state, "quit", or None."""
        k = self.kind
        if action == ACTION_STOP:
            return "stop" if k in TAPE_IN_USE else "quit"
        if action == ACTION_PLAYER_PLAY:
            return "play"
        if action == ACTION_PAUSE:
            return "play" if k == PAUSED else "pause"
        if action == ACTION_PLAYER_PLAYPAUSE:
            return "pause" if k == PLAYING else "play"
        # Like the camera's own buttons: with the tape in play (or pause), fast
        # play with picture; stopped, a fast wind.
        cue = k in (PLAYING, PAUSED) or (k in (FFWD, REWIND) and self.play_mode)
        if action == ACTION_PLAYER_FORWARD:
            return "cue" if cue else "wind forward"
        if action == ACTION_PLAYER_REWIND:
            return "review" if cue else "wind rewind"
        return None

    def handle_tape(self):
        while self.tape_actions:
            cmd = self.tape_command(self.tape_actions.pop(0))
            if cmd == "quit":
                self.log(f"stop pressed, tape {self.kind}: exit")
                self.quit = True
                return
            if cmd is None or self.node is None:
                continue
            was = self.kind
            try:
                ok = self.bus.command(self.node, cmd)
            except self.fatal_errors as e:
                self.log(f"tape {cmd}: {e}")
                ok = False
            self.log(f"tape {cmd}: " + ("accepted" if ok else "rejected"))
            if ok:
                kind, play_mode = COMMANDS[cmd]
                self.commanded = (kind, play_mode, was, self.clock.now() + COMMAND_TRUST_S)
                self._set_kind(kind, play_mode)
            # Kodi may have paused, stopped or sped up its own playback for the
            # same button: start it afresh once the tape sends again.
            if self.phase in ("opening", "live") and not (cmd == "play" and was == PLAYING):
                self.stop_kodi()
                self.set_phase("waiting")
            if self.phase == "waiting":
                self.screen.set_status(self.waiting_status())

    def stop_tape(self):
        """Stop the tape when giving up, so it doesn't play on unattended."""
        if self.node is None or self.kind not in TAPE_IN_USE:
            return
        try:
            ok = self.bus.command(self.node, "stop")
        except self.fatal_errors as e:
            self.log(f"tape stop: {e}")
            return
        self.log("tape stop: " + ("accepted" if ok else "rejected"))

    def _set_kind(self, kind, play_mode):
        self.play_mode = play_mode
        if kind != self.kind:
            self.log(f"camera: {kind}")
            self.kind, self.kind_since = kind, self.clock.now()

    # --- camera state --------------------------------------------------------

    def poll(self, every):
        """Ask the camera its transport state (and, in Auto, its signal mode)
        at most once per `every` seconds. Returns a new mode if it changed."""
        now = self.clock.now()
        if self.node is None or (self.last_poll is not None and now - self.last_poll < every):
            return None
        self.last_poll = now
        st = self.bus.transport_state(self.node)
        kind = classify(st)
        play_mode = bool(st) and st[1] == 0xC3
        if self.commanded:
            want, want_play, stale, until = self.commanded
            if kind == stale and kind != want and now < until:
                kind, play_mode = want, want_play     # the camera hasn't caught up yet
            else:
                self.commanded = None
        self._set_kind(kind, play_mode)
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
                folder = self.rec_folder()
                try:
                    self.cap.start_recording(folder)
                    self.clip_started = now
                    self.clip_footage = 0.0
                    self.clips_seen = self.cap.clips
                except OSError as e:
                    self.log(f"cannot record: {e}", error=True)
                    self.notify(f"Cannot record to {folder}")
                    self.recording, self.rec_pressed = False, None
            elif not self.cap.recording and not self.footage():
                # Pre-roll must not reach back into a pause (DV still frames).
                self.cap.forget_preroll()
        if self.clip_started is not None and not (self.cap and self.cap.recording):
            self.clip_started = None          # file closed underneath us (restart)
        if self.clip_started is not None and self.cap.clips != self.clips_seen:
            # The capture started a new file by itself (scene change): new clip,
            # counted from when its first data arrived (HDV decides a GOP later).
            self.clips_seen = self.cap.clips
            since = getattr(self.cap, "clip_since", None)
            if since is None or not now - SPLIT_LATE_MAX_S <= since <= now:
                since = now
            # (footage up to the last tick; this tick's is added below)
            self.clip_started = since
            self.clip_footage = max(0.0, (self.rec_tick or since) - since)
            if self.cfg.counter_per_clip:
                # What was captured from `since` on is the new clip: correct the
                # counter history the delayed display reads.
                self.counter_hist = collections.deque(
                    (t, t - since if t >= since and v is not None else v)
                    for t, v in self.counter_hist)
        # Count only footage actually written: with "continue the same file" a
        # pause leaves no gap in the file, so it mustn't run the counter either.
        writing = self.clip_started is not None and self.footage()
        if writing and self.rec_tick is not None:
            self.clip_footage += now - max(self.rec_tick, self.clip_started)
        self.rec_tick = now
        if not self.recording:
            self.counter_hist.clear()
            self.screen.set_recording(None, None)
            return
        if self.clip_started is not None:
            state = "rec" if writing else "armed"
            elapsed = self.clip_footage if self.cfg.counter_per_clip else now - self.rec_pressed
        else:
            state = "armed"
            elapsed = None if self.cfg.counter_per_clip else now - self.rec_pressed
        self.screen.set_recording(state, self._delayed(now, elapsed))

    def counter_delay(self):
        if self.cfg.counter_delay is not None:
            return self.cfg.counter_delay
        return self.latency or 0.0

    def _delayed(self, now, value):
        """The counter as it was when the picture now on screen was captured.
        Not delayed while there's no picture (paused: Kodi is stopped), so it
        then shows the file's length at once."""
        hist = self.counter_hist
        hist.append((now, value))
        delay = self.counter_delay()
        while len(hist) > 1 and hist[1][0] <= now - delay:
            hist.popleft()
        if not delay or self.phase not in ("opening", "live"):
            return value
        shown = hist[0][1] if hist[0][0] <= now - delay else None
        if shown is None and value is not None:
            shown = 0.0          # recording, but its first picture isn't on screen yet
        return shown

    def rec_folder(self):
        if not self.cfg.camera_folders:
            return self.cfg.rec_folder
        return os.path.join(self.cfg.rec_folder, folder_name(self.camera))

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
        self.stop_kodi()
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
        name = self.bus.camera_name(self.node)
        if name != self.camera:
            self.camera = name
            self.log(f"camera found: {name or 'no name'}")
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

    def stop_kodi(self):
        """Stop Kodi's playback, but never while it's still opening the stream.
        Seen on the box (kodi.log 2026-12-06): stopped 1.2 s into opening,
        Kodi's main thread waited for the player thread, which was waiting for
        the main thread to switch the display refresh rate: Kodi froze for good.
        So wait until the picture has started (the switch is done). 0.7.4 also
        stopped waiting once data had stopped for 3 s, taking Kodi to be blocked
        reading: wrong. It went on probing what it had buffered and switched the
        refresh rate 2.8 s after the last data (3.8 s after opening began),
        0.07 s after the stop: frozen
        again (HDV -> DV, kodi.old.log 2026-12-06 22:37:43).
        (The add-on only starts Kodi once data is flowing.)
        0.7.6 turns Kodi's switching off for the session (refresh.off), and then
        there's no switch and nothing to wait for; the wait is the fallback for
        when that didn't take."""
        if self.player.is_playing() and not getattr(self.refresh, "off", False):
            start = self.clock.now()
            while not self.player.is_playing_video() \
                    and self.clock.now() - start < OPEN_GRACE_S:
                if self.clock.sleep(TICK_S):
                    self.aborted = True
                    break
            waited = self.clock.now() - start
            if waited >= TICK_S:
                how = "picture up" if self.player.is_playing_video() else "no picture, stopping anyway"
                self.log(f"waited {waited:.1f} s for Kodi to finish opening ({how})")
        self.player.stop_quietly()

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
        self.stop_kodi()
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
            flapping = self.last_switch is not None and now - self.last_switch < FLAP_WINDOW_S
            self.last_switch = now
            if flapping:
                # e.g. DV recorded over HDV: DV -> HDV -> DV within seconds. Not worth
                # following (each switch restarts Kodi and the recording): stop cleanly.
                self.log(f"camera switched {self.mode} -> {new_mode} again within "
                         f"{FLAP_WINDOW_S} s: giving up")
                self.notify("Tape keeps changing format (DV/HDV): stopped")
                self.stop_tape()
                self.quit = True
                return
            self.teardown(reset=True, why=f"camera switched {self.mode} -> {new_mode}")
            return

        if self.phase == "waiting":
            # A halted tape's last data trickles in for a moment: only data that
            # keeps coming (a paused DV camera's stills) is shown.
            halting = self.kind in NOT_PLAYING and \
                now - max(self.phase_since, self.kind_since) < STILLS_AFTER_S
            if self.data_flowing() and not halting:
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
            # Kodi stopped by itself (or for a tape button): play again once
            # data flows, never into a tape that's stopping.
            self.log("Kodi stopped playing; waiting to restart playback")
            self.set_phase("waiting")
            self.screen.set_status(self.waiting_status())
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
        # Latency: time since Kodi started receiving, minus how far it has played.
        since = getattr(self.cap, "listening_since", None)
        if since is not None:
            latency = (now - since) - pos
            if 0 <= latency <= LATENCY_MAX_S:
                self.latency = latency
        if now - self.drift_logged >= DRIFT_LOG_S:
            self.drift_logged = now
            lat = f" (latency {self.latency:.2f} s)" if self.latency is not None else ""
            self.log(f"latency drift: {self.drift:+.2f} s{lat}")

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
            # Recording and capture before Kodi: its stop is the step that can hang.
            self._stop_file()
            if self.cap:
                self.cap.stop()
                self.cap = None
            self.stop_kodi()
            # Only after Kodi has stopped: restoring 'Always' while it's still
            # opening brings back the refresh switch that can freeze it (14:07:25).
            self.refresh.release()
            self.screen.close()
            self.log("stopped")
