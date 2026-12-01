"""FireWire Live: play an HDV/DV FireWire camera full screen in Kodi.

Pipeline: ffmpeg -f iec61883 -> MPEG-TS over loopback UDP -> xbmc.Player.
"""
import glob
import os
import subprocess
import threading

import xbmc
import xbmcaddon
import xbmcgui

ADDON = xbmcaddon.Addon()
NAME = ADDON.getAddonInfo("name")

MODE_AUTO, MODE_HDV, MODE_DV = 0, 1, 2
STARTUP_TIMEOUT_S = 10


def log(msg, level=xbmc.LOGINFO):
    xbmc.log(f"[{NAME}] {msg}", level)


def notify(msg, error=True):
    icon = xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO
    xbmcgui.Dialog().notification(NAME, msg, icon, 6000)


def setting_int(key, default):
    try:
        return ADDON.getSettingInt(key)
    except Exception:
        return default


def setting_str(key, default):
    value = ADDON.getSettingString(key)
    return value or default


def preflight():
    """Return an error message, or None if we look ready to capture."""
    nodes = sorted(glob.glob("/dev/fw*"))
    if not nodes:
        return "No FireWire controller found (/dev/fw*)"
    if len(nodes) < 2:
        return "No camera detected - check cable and power, set camera to play"
    denied = [n for n in nodes if not os.access(n, os.R_OK | os.W_OK)]
    if denied:
        return f"No permission on {', '.join(denied)} - install the udev rule (see README)"
    return None


def build_cmd(ffmpeg, mode, port, guid):
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning",
           "-f", "iec61883", "-i", guid or "auto"]
    if mode == MODE_DV:
        cmd += ["-c:v", "mpeg2video", "-q:v", "2", "-flags", "+ildct+ilme",
                "-c:a", "mp2", "-b:a", "256k"]
    else:
        cmd += ["-c", "copy"]
    cmd += ["-f", "mpegts", f"udp://127.0.0.1:{port}?pkt_size=1316"]
    return cmd


class Capture:
    def __init__(self, cmd):
        self.cmd = cmd
        self.stderr_tail = []
        log("starting: " + " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, text=True)
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        for line in self.proc.stderr:
            line = line.rstrip()
            log("ffmpeg: " + line, xbmc.LOGDEBUG)
            self.stderr_tail = (self.stderr_tail + [line])[-20:]

    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def start_capture(ffmpeg, mode, port, guid, monitor):
    """Start ffmpeg; in Auto mode fall back to DV transcode if copy fails."""
    tries = [MODE_HDV, MODE_DV] if mode == MODE_AUTO else [mode]
    for m in tries:
        cap = Capture(build_cmd(ffmpeg, m, port, guid))
        # Give ffmpeg a moment: a codec/muxer mismatch (DV into mpegts) exits fast.
        if not monitor.waitForAbort(2) and cap.alive():
            return cap
        cap.stop()
        log("ffmpeg exited: " + " | ".join(cap.stderr_tail), xbmc.LOGWARNING)
    return None


def main():
    err = preflight()
    if err:
        notify(err)
        return

    ffmpeg = setting_str("ffmpeg_path", "/usr/bin/ffmpeg")
    if not os.access(ffmpeg, os.X_OK):
        notify(f"ffmpeg not found at {ffmpeg}")
        return

    port = setting_int("udp_port", 12345)
    mode = setting_int("mode", MODE_AUTO)
    guid = setting_str("camera_guid", "")
    monitor = xbmc.Monitor()

    cap = start_capture(ffmpeg, mode, port, guid, monitor)
    if not cap:
        notify("Camera stream failed to start - see Kodi log")
        return

    player = xbmc.Player()
    item = xbmcgui.ListItem(path=f"udp://@127.0.0.1:{port}")
    item.setInfo("video", {"title": "FireWire camera"})
    player.play(item.getPath(), item)

    try:
        waited = 0
        while not player.isPlayingVideo() and waited < STARTUP_TIMEOUT_S:
            if monitor.waitForAbort(0.5) or not cap.alive():
                break
            waited += 0.5
        if not player.isPlayingVideo():
            notify("No video from camera - is it in play/camera mode, i.LINK set to HDV?")
            return
        # Supervise until the user stops playback, Kodi exits, or ffmpeg dies.
        while player.isPlaying() and cap.alive():
            if monitor.waitForAbort(1):
                break
        if not cap.alive():
            notify("Camera stream ended")
    finally:
        if player.isPlaying():
            player.stop()
        cap.stop()
        log("stopped")


main()
