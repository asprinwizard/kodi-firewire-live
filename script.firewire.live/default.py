"""FireWire Live: play an HDV/DV FireWire camera full screen in Kodi, and record it.

This file is the Kodi glue: settings, the overlay dialog, the player, the
refresh-rate lock, logging. The session logic lives in resources/lib/supervisor.py
(no Kodi imports, tested with fakes in tests/).

The overlay sits above the video. It keeps the screen clean (Kodi's OSD can't
open underneath it) and handles the remote:
  Record          start/stop recording (red dot + counter, top right; a hollow
                  ring while armed, waiting for the tape to play)
  Stop / Back     quit
"""
import json
import os
import sys
import threading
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

from capture import Receivers  # noqa: E402
import convert  # noqa: E402
from firewire import Bus, FireWireError  # noqa: E402
from supervisor import Config, Supervisor  # noqa: E402

# Readable without sudo, and kept across a reboot (a frozen Kodi gets rebooted;
# /tmp is cleared). The previous session's log is kept as LOG_FILE_OLD.
LOG_FILE = "/var/tmp/firewire-live.log"
LOG_FILE_OLD = "/var/tmp/firewire-live.old.log"
PROFILE = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
SAVED_REFRESH = os.path.join(PROFILE, "saved_adjustrefreshrate")
REFRESH_SETTING = "videoplayer.adjustrefreshrate"
REFRESH_OFF = 0        # "Off": Kodi never switches the display while opening a stream
QUEUE_DIR = os.path.join(PROFILE, "queue")   # conversion jobs, run by service.py
ACTIVE_PROPERTY = "firewire_live.active"     # on the home window while a session runs
SPLIT_GAPS_S = (None, 60, 300, 900, 3600)          # setting split_gap
PREROLL_S = (0, 2, 5)                              # setting preroll
COUNTER_DELAY_S = (None, 0, 1, 2, 3, 4, 5)         # setting counter_delay; None: measured


def log(msg, error=False):
    xbmc.log(f"[{NAME}] {msg}", xbmc.LOGERROR if error else xbmc.LOGINFO)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def notify(msg, error=True):
    icon = xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO
    xbmcgui.Dialog().notification(NAME, msg, icon, 5000)


def conversion_settings():
    """convert.Settings from the add-on settings, or None if conversion is off."""
    codec = ADDON.getSettingInt("convert")
    if codec == 0:
        return None
    return convert.Settings(
        codec=("h264", "h265")[codec - 1],
        resolution=("1080", "source")[ADDON.getSettingInt("conv_resolution")],
        quality=("high", "standard", "small")[ADDON.getSettingInt("conv_quality")],
        speed=("fast", "balanced", "small")[ADDON.getSettingInt("conv_speed")],
        delete_source=ADDON.getSettingBool("conv_delete"),
    )


def queue_conversion(path):
    settings = conversion_settings()
    if settings:
        convert.enqueue(QUEUE_DIR, path, settings)
        log(f"queued for {settings.codec}: {path}")


def jsonrpc(method, params):
    resp = json.loads(xbmc.executeJSONRPC(json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})))
    return resp.get("result")


class RefreshRateLock:
    """Kodi's 'Adjust display refresh rate' normally switches the HDMI output
    to the video's rate on every start and back on every stop. Each switch blanks
    the TV/capture device for a few seconds, and a FireWire session restarts
    playback whenever the tape changes format. Worse, Kodi 21 makes that switch
    from its player thread while opening the stream and waits for the main
    thread; a stop at that moment (the add-on's, or Kodi's own Stop button) has
    the main thread waiting for the player thread: Kodi freezes for good (seen
    three times on media08, 2026-12-06/07). So turn it Off for the session (the
    preview plays at the GUI's rate) and restore the user's value on exit, after
    Kodi has stopped. The original value is saved to a file so a crash
    mid-session can't leave it changed."""

    def __init__(self):
        self.original = None
        self.off = False     # switching confirmed off: stopping Kodi is always safe

    def _check_off(self):
        value = (jsonrpc("Settings.GetSettingValue", {"setting": REFRESH_SETTING}) or {}).get("value")
        self.off = value == REFRESH_OFF
        if not self.off:
            log(f"refresh-rate switching is {value}, not off: stops will wait for the picture")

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
        if self.original == REFRESH_OFF:
            self.off = True
            return  # already Off: nothing to change
        os.makedirs(PROFILE, exist_ok=True)
        with open(SAVED_REFRESH, "w") as f:
            f.write(str(self.original))
        jsonrpc("Settings.SetSettingValue", {"setting": REFRESH_SETTING, "value": REFRESH_OFF})
        log(f"refresh-rate switching: {self.original} -> {REFRESH_OFF} (off) for this session")
        self._check_off()

    def release(self):
        self.off = False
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
        self.ring = xbmcgui.ControlImage(1108, 40, 24, 24, os.path.join(MEDIA, "ring.png"))
        self.timer = xbmcgui.ControlLabel(1140, 34, 108, 36, "00:00:00", font="font13",
                                          textColor="FFFFFFFF")
        self.addControls([self.bg, self.msg, self.pill, self.dot, self.ring, self.timer])
        self.state = "?"
        self.set_recording(None, None)

    def onAction(self, action):
        if self.handler:
            self.handler(action.getId(), action.getButtonCode())

    def set_status(self, text):
        """text=None: picture is showing, hide the black screen."""
        if text == getattr(self, "status", "?"):
            return
        self.status = text
        self.bg.setVisible(text is not None)
        self.msg.setVisible(text is not None)
        self.msg.setLabel(text or "")

    def set_recording(self, state, elapsed):
        """state None: hidden; "rec": red dot (writing); "armed": hollow ring
        (waiting for footage). elapsed: seconds for the counter, or None for
        --:--:--. Called every tick, so only touch controls on a change."""
        if state != self.state:
            self.state = state
            self.pill.setVisible(state is not None)
            self.timer.setVisible(state is not None)
            self.dot.setVisible(state == "rec")
            self.ring.setVisible(state == "armed")
        if state is not None:
            if elapsed is None:
                text = "--:--:--"
            else:
                e = int(elapsed)
                text = f"{e // 3600:02d}:{e % 3600 // 60:02d}:{e % 60:02d}"
            if text != self.timer.getLabel():
                self.timer.setLabel(text)


class Player(xbmc.Player):
    def __init__(self, monitor):
        super().__init__()
        self.monitor = monitor
        self.user_stopped = False
        self.expect_stop = False

    def onPlayBackStopped(self):
        if not self.expect_stop:
            self.user_stopped = True

    def is_playing(self):
        return self.isPlaying()

    def is_playing_video(self):
        return self.isPlayingVideo()

    def position(self):
        try:
            return self.getTime()
        except RuntimeError:          # not playing
            return None

    def stop_quietly(self):
        """Stop playback and wait for it to end, at most a few seconds. All in a
        thread: if Kodi itself is stuck (even isPlaying() then blocks), the
        add-on still finishes the recording and clears the screen."""
        self.expect_stop = True
        t = threading.Thread(target=self._stop_and_wait, daemon=True)
        t.start()
        t.join(6)
        if t.is_alive():
            log("Kodi did not stop playback within 6 s; carrying on", error=True)

    def _stop_and_wait(self):
        if self.isPlaying():
            self.stop()
            for _ in range(40):
                if not self.isPlaying() or self.monitor.waitForAbort(0.1):
                    break


class Clock:
    def __init__(self, monitor):
        self.monitor = monitor

    def now(self):
        return time.monotonic()

    def sleep(self, seconds):
        return self.monitor.waitForAbort(seconds)


def main():
    ffmpeg = ADDON.getSettingString("ffmpeg_path") or "/usr/bin/ffmpeg"
    if not os.access(ffmpeg, os.X_OK):
        notify("ffmpeg not found - check the add-on settings")
        return
    try:
        if os.path.exists(LOG_FILE):
            os.replace(LOG_FILE, LOG_FILE_OLD)
        open(LOG_FILE, "w").close()
        os.chmod(LOG_FILE, 0o644)
    except OSError:
        pass
    log(f"FireWire Live {ADDON.getAddonInfo('version')}, {time.strftime('%Y-%m-%d')}")

    cfg = Config(
        port=ADDON.getSettingInt("udp_port") or 12345,
        forced=ADDON.getSettingInt("mode"),
        guid=ADDON.getSettingString("camera_guid").strip().lower().removeprefix("0x"),
        rec_folder=ADDON.getSettingString("rec_folder") or "/srv/firewire-live",
        log_file=LOG_FILE,
        wait_for_footage=ADDON.getSettingBool("wait_for_footage"),
        close_on_pause=ADDON.getSettingInt("on_pause") == 0,
        counter_per_clip=ADDON.getSettingInt("counter") == 0,
        camera_folders=ADDON.getSettingBool("camera_folders"),
        counter_delay=COUNTER_DELAY_S[ADDON.getSettingInt("counter_delay")],
    )
    monitor = xbmc.Monitor()
    try:
        bus = Bus()
    except FireWireError as e:
        notify(str(e))
        return
    overlay = Overlay()
    receivers = Receivers(
        ffmpeg, cfg.port, cfg.guid, log,
        setting=("auto", "dvgrab", "ffmpeg")[ADDON.getSettingInt("receiver")],
        split=ADDON.getSettingBool("split_scenes"),
        date_gap_s=SPLIT_GAPS_S[ADDON.getSettingInt("split_gap")],
        preroll_s=PREROLL_S[ADDON.getSettingInt("preroll")],
        srt=ADDON.getSettingBool("write_srt"),
        on_closed=queue_conversion,
    )
    sup = Supervisor(
        cfg, Clock(monitor), bus,
        make_capture=receivers,
        player=Player(monitor), screen=overlay, refresh=RefreshRateLock(),
        log=log, notify=notify, fatal_errors=(FireWireError,),
    )
    overlay.handler = sup.on_action
    home = xbmcgui.Window(10000)
    home.setProperty(ACTIVE_PROPERTY, "1")    # the conversion service pauses
    try:
        sup.run()
    finally:
        home.clearProperty(ACTIVE_PROPERTY)


main()
