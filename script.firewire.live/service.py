"""FireWire Live's background service: converts finished recordings (0.5).

Runs from Kodi start-up. Jobs are queued by the live script (default.py) when
a recording closes, as files in the add-on's profile folder. One runs at a
time, at the lowest CPU priority, paused while Kodi plays any video or a
FireWire Live session is open. The logic is in resources/lib/convert.py.
"""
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
sys.path.insert(0, os.path.join(ADDON_PATH, "resources", "lib"))

import convert  # noqa: E402

PROFILE = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
QUEUE_DIR = os.path.join(PROFILE, "queue")
LOG_FILE = "/var/tmp/firewire-live-convert.log"
ACTIVE_PROPERTY = "firewire_live.active"
TICK_S = 2


def log(msg):
    xbmc.log(f"[{NAME} service] {msg}", xbmc.LOGINFO)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        os.chmod(LOG_FILE, 0o644)
    except OSError:
        pass


def notify(msg):
    xbmcgui.Dialog().notification(NAME, msg, xbmcgui.NOTIFICATION_INFO, 5000)


def main():
    monitor = xbmc.Monitor()
    player = xbmc.Player()
    home = xbmcgui.Window(10000)

    def busy():
        return player.isPlayingVideo() or home.getProperty(ACTIVE_PROPERTY) == "1"

    def make_conversion(src, settings):
        ffmpeg = ADDON.getSettingString("ffmpeg_path") or "/usr/bin/ffmpeg"
        ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
        return convert.Conversion(src, settings, ffmpeg=ffmpeg, ffprobe=ffprobe, log=log)

    worker = convert.Worker(QUEUE_DIR, busy, log, notify, make_conversion)
    while not monitor.waitForAbort(TICK_S):
        try:
            worker.tick()
        except Exception as e:      # keep the service alive; the job stays queued
            log(f"error: {e!r}")
            worker.stop()
            monitor.waitForAbort(60)
    worker.stop()


main()
