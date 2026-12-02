"""FireWire Live: play an HDV/DV FireWire camera full screen in Kodi, and record it.

A transparent overlay dialog sits above the video. It keeps the screen clean
(Kodi's OSD can't open underneath it) and handles the remote:
  Record          start/stop recording (red dot + counter, top right)
  Stop / Back     quit
A supervisor loop asks the camera whether it's sending HDV or DV, restarts
capture when the tape changes format or the stream stalls, and resets the
FireWire bus when ffmpeg had to be killed (instead of re-plugging the cable).
"""
import json
import os
import sys
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ADDON = xbmcaddon.Addon()
NAME = ADDON.getAddonInfo("name")
ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo("path"))
MEDIA = os.path.join(ADDON_PATH, "resources", "media")
sys.path.insert(0, os.path.join(ADDON_PATH, "resources", "lib"))

from capture import Capture  # noqa: E402
from firewire import Bus, FireWireError, HDV, DV  # noqa: E402

LOG_FILE = "/tmp/firewire-live.log"   # readable without sudo, for debugging
PROFILE = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
SAVED_REFRESH = os.path.join(PROFILE, "saved_adjustrefreshrate")
REFRESH_SETTING = "videoplayer.adjustrefreshrate"
REFRESH_ON_START = 3   # "On start": switch when video starts, don't switch back on stop

ACTION_PREVIOUS_MENU = 10
ACTION_STOP = 13
ACTION_NAV_BACK = 92
ACTION_RECORD = 170
QUIT_ACTIONS = {ACTION_PREVIOUS_MENU, ACTION_STOP, ACTION_NAV_BACK}

MODE_AUTO, MODE_HDV, MODE_DV = 0, 1, 2
FIRST_DATA_TIMEOUT_S = 8
STALL_S = 5
PLAY_TIMEOUT_S = 15
TICK_S = 0.25


def log(msg, level=xbmc.LOGINFO):
    xbmc.log(f"[{NAME}] {msg}", level)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def notify(msg, error=True):
    icon = xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO
    xbmcgui.Dialog().notification(NAME, msg, icon, 5000)


def jsonrpc(method, params):
    resp = json.loads(xbmc.executeJSONRPC(json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})))
    return resp.get("result")


class RefreshRateLock:
    """Kodi's 'Adjust display refresh rate' normally switches the HDMI output
    to the video's rate on every start and back on every stop. Each switch blanks
    the TV/capture device for a few seconds, and a FireWire session restarts
    playback whenever the tape changes format. For the session, use 'On start'
    (switch once, then stay), and restore the user's value on exit. The original
    value is saved to a file so a crash mid-session can't leave it changed."""

    def __init__(self):
        self.original = None

    def engage(self):
        try:
            with open(SAVED_REFRESH) as f:      # left over from a crashed session
                self.original = int(f.read().strip())
            log(f"restoring refresh setting saved by an earlier session: {self.original}")
        except (OSError, ValueError):
            current = (jsonrpc("Settings.GetSettingValue", {"setting": REFRESH_SETTING}) or {}).get("value")
            if current is None:
                return
            self.original = int(current)
        if self.original in (0, REFRESH_ON_START):
            return  # 'Off' or already 'On start': nothing to change
        os.makedirs(PROFILE, exist_ok=True)
        with open(SAVED_REFRESH, "w") as f:
            f.write(str(self.original))
        jsonrpc("Settings.SetSettingValue", {"setting": REFRESH_SETTING, "value": REFRESH_ON_START})
        log(f"refresh-rate switching: {self.original} -> {REFRESH_ON_START} for this session")

    def release(self):
        if self.original is None:
            return
        jsonrpc("Settings.SetSettingValue", {"setting": REFRESH_SETTING, "value": self.original})
        try:
            os.remove(SAVED_REFRESH)
        except OSError:
            pass
        log(f"refresh-rate switching restored to {self.original}")
        self.original = None


class Overlay(xbmcgui.WindowDialog):
    """Black 'waiting' screen when there's no picture; otherwise empty except
    the recording indicator. Coordinates are Kodi's default 1280x720."""

    def __init__(self):
        super().__init__()
        self.handler = None
        white = os.path.join(MEDIA, "white.png")
        self.bg = xbmcgui.ControlImage(0, 0, 1280, 720, white, colorDiffuse="FF000000")
        self.msg = xbmcgui.ControlLabel(0, 620, 1280, 40, "", font="font13",
                                        textColor="FF808080", alignment=0x00000002)
        self.pill = xbmcgui.ControlImage(1094, 30, 160, 44, os.path.join(MEDIA, "pill.png"))
        self.dot = xbmcgui.ControlImage(1108, 40, 24, 24, os.path.join(MEDIA, "rec.png"))
        self.timer = xbmcgui.ControlLabel(1140, 34, 108, 36, "00:00:00", font="font13",
                                          textColor="FFFFFFFF")
        self.addControls([self.bg, self.msg, self.pill, self.dot, self.timer])
        self.set_recording(None)

    def onAction(self, action):
        if self.handler:
            self.handler(action.getId(), action.getButtonCode())

    def set_status(self, text):
        """text=None: picture is showing, hide the black screen."""
        self.bg.setVisible(text is not None)
        self.msg.setVisible(text is not None)
        self.msg.setLabel(text or "")

    def set_recording(self, elapsed):
        """elapsed=None hides the indicator; otherwise seconds recorded."""
        on = elapsed is not None
        for c in (self.pill, self.dot, self.timer):
            c.setVisible(on)
        if on:
            e = int(elapsed)
            self.timer.setLabel(f"{e // 3600:02d}:{e % 3600 // 60:02d}:{e % 60:02d}")


class Player(xbmc.Player):
    def __init__(self):
        super().__init__()
        self.user_stopped = False
        self.expect_stop = False

    def onPlayBackStopped(self):
        if not self.expect_stop:
            self.user_stopped = True

    def stop_quietly(self, monitor):
        self.expect_stop = True
        if self.isPlaying():
            self.stop()
            for _ in range(40):
                if not self.isPlaying() or monitor.waitForAbort(0.1):
                    break


class Session:
    def __init__(self):
        self.monitor = xbmc.Monitor()
        self.player = Player()
        self.bus = Bus()
        self.ffmpeg = ADDON.getSettingString("ffmpeg_path") or "/usr/bin/ffmpeg"
        self.port = ADDON.getSettingInt("udp_port") or 12345
        self.forced = ADDON.getSettingInt("mode")
        self.guid = ADDON.getSettingString("camera_guid").strip().lower().removeprefix("0x")
        self.rec_folder = ADDON.getSettingString("rec_folder") or "/srv/firewire-live"
        self.quit = False
        self.toggle_record = False
        self.recording = False
        self.rec_started = None
        self.cap = None
        self.need_reset = False
        self.overlay = Overlay()
        self.overlay.handler = self.on_action
        self.refresh = RefreshRateLock()

    # --- input -------------------------------------------------------------

    def on_action(self, action_id, button):
        if action_id in QUIT_ACTIONS:
            self.quit = True
        elif action_id == ACTION_RECORD:
            self.toggle_record = True
        elif action_id:
            log(f"ignored action {action_id} (button {button})", xbmc.LOGDEBUG)

    def should_stop(self):
        return self.quit or self.player.user_stopped or self.monitor.abortRequested()

    def wait(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.monitor.waitForAbort(TICK_S) or self.should_stop():
                return False
            self.handle_record()
        return True

    # --- recording ---------------------------------------------------------

    def handle_record(self):
        if self.toggle_record:
            self.toggle_record = False
            self.recording = not self.recording
            self.rec_started = time.monotonic() if self.recording else None
            log("record " + ("ON" if self.recording else "OFF"))
            if not self.recording and self.cap:
                self.cap.stop_recording()
        if self.cap and self.cap.alive():
            if self.recording and not self.cap.recording and self.cap.last_data:
                try:
                    self.cap.start_recording(self.rec_folder)
                except OSError as e:
                    log(f"cannot record: {e}", xbmc.LOGERROR)
                    notify(f"Cannot record to {self.rec_folder}")
                    self.recording, self.rec_started = False, None
            if self.cap.error:
                notify("Recording stopped: " + self.cap.error)
                self.cap.error = None
                self.recording, self.rec_started = False, None
        self.overlay.set_recording(
            time.monotonic() - self.rec_started if self.recording else None)

    # --- capture lifecycle ---------------------------------------------------

    def pick_mode(self, node):
        if self.forced == MODE_HDV:
            return HDV
        if self.forced == MODE_DV:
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
            log("resetting FireWire bus")
            self.bus.reset()
            self.need_reset = False
            if not self.wait(2):
                return

        node = self.bus.find_camera(self.guid)
        if node is None:
            self.overlay.set_status("Connect a FireWire camera")
            self.wait(1)
            return
        mode = self.pick_mode(node)
        if mode is None:
            self.overlay.set_status("Waiting for camera…")
            self.wait(1)
            return

        self.overlay.set_status(f"Waiting for {mode.upper()} signal…")
        self.cap = Capture(self.ffmpeg, mode, self.port, self.guid, log)
        deadline = time.monotonic() + FIRST_DATA_TIMEOUT_S
        while self.cap.last_data is None and self.cap.alive() and time.monotonic() < deadline:
            if not self.wait(TICK_S):
                return
        if self.cap.last_data is None:
            tail = self.cap.stderr_tail()
            log(f"no data from camera ({mode}): " + " | ".join(tail))
            self.need_reset = True  # a stuck connection is the usual cause
            if not self.cap.alive() and tail:
                self.overlay.set_status(f"ffmpeg error: {tail[-1][:90]}  (see {LOG_FILE})")
                self.wait(4)
            return

        self.player.expect_stop = False
        self.player.play(f"udp://@127.0.0.1:{self.port}")
        deadline = time.monotonic() + PLAY_TIMEOUT_S
        while not self.player.isPlayingVideo() and time.monotonic() < deadline:
            if not self.wait(TICK_S) or not self.cap.alive():
                return
        if not self.player.isPlayingVideo():
            log("Kodi did not start playing the stream")
            return
        self.overlay.show()        # back on top of the fullscreen video window
        self.overlay.set_status(None)
        log(f"playing {mode}")

        last_poll = time.monotonic()
        while self.wait(TICK_S):
            if not self.cap.alive():
                log("ffmpeg exited: " + " | ".join(self.cap.stderr_tail()))
                return
            if self.cap.stalled(STALL_S):
                log("stream stalled")
                return
            if not self.player.isPlaying():
                log("Kodi stopped playing; restarting playback")
                return
            if self.forced == MODE_AUTO and time.monotonic() - last_poll >= 1:
                last_poll = time.monotonic()
                now = self.bus.signal_mode(node)
                if now and now != mode:
                    log(f"camera switched {mode} -> {now}")
                    return

    def run(self):
        try:
            open(LOG_FILE, "w").close()
            os.chmod(LOG_FILE, 0o644)
        except OSError:
            pass
        log("start")
        self.refresh.engage()
        self.overlay.show()
        try:
            while not self.should_stop():
                try:
                    self.run_once()
                except FireWireError as e:
                    log(str(e), xbmc.LOGERROR)
                    notify(str(e))
                    break
                finally:
                    if not self.should_stop():
                        self.overlay.set_status("Reconnecting…")
                    else:
                        self.refresh.release()  # before the final stop, so the display switches back
                    self.player.stop_quietly(self.monitor)
                    self.stop_capture()
        finally:
            # Restore first, so this last stop switches the display back.
            self.refresh.release()
            self.player.stop_quietly(self.monitor)
            self.stop_capture()
            self.overlay.close()
            log("stopped")


def main():
    if not os.access(ADDON.getSettingString("ffmpeg_path") or "/usr/bin/ffmpeg", os.X_OK):
        notify("ffmpeg not found - check the add-on settings")
        return
    try:
        Session().run()
    except FireWireError as e:
        notify(str(e))


main()
