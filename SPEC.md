# FireWire Live: Kodi add-on spec

## Goal

Play the live output of a FireWire (IEEE 1394 / i.LINK) HDV or DV camera full screen
through Kodi on `media08`. The box's HDMI output then goes into an HDMI capture
device. This makes the Kodi box a FireWire-to-HDMI converter for old HDV
camcorders that have no HDMI output.

## Feasibility: yes

What's on `media08` today (checked 2026-12-01):

| Item | State |
|---|---|
| OS | Debian 13 (trixie), kernel 6.12 |
| FireWire card | VIA VT6315 (`1106:3403`), `firewire_ohci` / `firewire_core` loaded (the "juju" stack) |
| Device nodes | `/dev/fw0` = the card itself, `root:root 0600`. A camera shows up as `/dev/fw1` when plugged in. |
| ffmpeg | 7.1.2, built with `--enable-libiec61883`, so it has the `iec61883` input device |
| libs | `libiec61883-0`, `libraw1394-11`, `libavc1394-0` installed |
| Kodi | 21.2 (Omega), standalone `kodi.bin` on tty1, runs as user `kodi` (in the `video` group) |
| dvgrab | not installed (available in apt; useful for debugging only) |

**Tested 2026-12-01:** the M0 manual proof works. ffmpeg `iec61883` capture from
an HDV camera on the VT6315, played in Kodi via
`kodi-send --action="PlayMedia(udp://@127.0.0.1:12345)"`.

## Approach

Kodi can't read a FireWire device directly, but its player plays live MPEG-TS
over UDP without trouble. So the add-on works like this:

```
HDV camera ──1394──▶ ffmpeg -f iec61883 ──stdout──▶ add-on ──MPEG-TS over udp://127.0.0.1──▶ Kodi player (full screen) ──HDMI──▶ capture
                                                       └──▶ recording (.mkv / .dv)
```

1. The user starts **FireWire Live** from the Programs/Video add-ons menu.
2. The add-on finds the camera on the FireWire bus and asks it over AV/C
   (`OUTPUT SIGNAL MODE`, the same query ffmpeg uses) whether it is sending HDV or DV.
   This uses `libraw1394`/`libavc1394` through ctypes (`resources/lib/firewire.py`).
3. It starts `ffmpeg` as a child process with `-dvtype hdv|dv`. ffmpeg writes to a pipe,
   and the add-on forwards that to Kodi over UDP (and to a file while recording):
   - **HDV** (the usual case): the camera already sends an MPEG-2 transport stream
     (MPEG-2 video at 1440×1080i or 1280×720p, plus MPEG-1 Layer II audio). ffmpeg
     **stream-copies** it (`-c copy -f mpegts`), so there's no re-encode, almost no
     CPU use, and no quality loss.
   - **DV (SD)**: `dvvideo` can't go into MPEG-TS (ffmpeg muxes it as an unplayable
     private data stream, without an error, which is why 0.1's "try copy first" Auto
     mode failed on DV). So DV is transcoded to high-bitrate MPEG-2 plus MP2 for
     display. A second ffmpeg output carries the raw DV frames for recording.
4. Kodi plays `udp://@127.0.0.1:<port>` with `xbmc.Player()`, which goes full
   screen automatically. A transparent overlay dialog sits on top: it takes all remote
   input (so Kodi's OSD can't appear), shows the recording indicator, and shows a
   black status screen when there's no picture.
5. A supervisor loop restarts the capture when the camera's signal mode changes
   (polled every second), ffmpeg exits, or the stream stalls for 5 s.
6. ffmpeg is stopped with SIGINT so libiec61883 releases the camera's isochronous
   connection. If ffmpeg has to be killed (it blocks when the camera stops sending),
   the connection is left open and the camera won't stream again until a bus reset.
   The add-on then resets the bus itself (`raw1394_reset_bus`), which has the same effect
   as re-plugging the cable.

### Recording

The ● Record button (Kodi action `Record`, id 170) toggles recording into
`/srv/firewire-live` (setting). Recording is lossless:

- **HDV → `.mkv`**: the TS is cut at the first video packet containing an MPEG-2
  sequence header (a GOP start). The latest PAT/PMT go in front, and the result is
  piped through a stream-copy ffmpeg into Matroska. MKV rather than `.m2t`: Kodi
  doesn't trust a TS file's frame rate, so with *Adjust display refresh rate* it
  plays at the GUI rate and switches about 4 s in, blanking the screen. With MKV it
  switches before the first frame (measured on media08: 4.2 s vs 0.2 s).
- **DV → `.dv`**: raw DV frames, written in whole frames (144000 bytes PAL /
  120000 NTSC, from the DSF bit in the first DIF block).
- A format change mid-recording starts a new file. The on-screen counter keeps
  running.

Kodi handles everything else:
- **Interlacing**: 1080i HDV gets deinterlaced by Kodi's video settings (set
  Deinterlace to Auto). If the HDMI capture should receive interlaced output,
  set Kodi's output resolution to 1080i and turn deinterlacing off instead.
- **Aspect ratio**: HDV 1440×1080 is anamorphic 16:9. The aspect flag is in the
  MPEG-2 sequence header and Kodi honours it.
- **Refresh rate**: with *Adjust display refresh rate* on, Kodi switches the HDMI
  output on each playback start (and, with *Always*, back on each stop). Every
  switch blanks the capture device for a second or two, and the add-on restarts
  playback on every tape format change. For the session the add-on sets the
  setting to *Off* (0.7.6: a stop while Kodi switches the display freezes Kodi). It restores the user's value on exit,
  before the final stop so the GUI rate comes back. The original value is saved to
  `addon_data/…/saved_adjustrefreshrate` so a crash can't leave it changed.
  Setting `videoscreen.screenmode` directly over JSON-RPC was tried and rejected:
  it pops a "Keep this resolution?" dialog and reverts.

### Alternatives considered

| Option | Verdict |
|---|---|
| Launch mpv full screen from the add-on | Kodi runs standalone on tty1 and holds the display (DRM/KMS master). A second player can't take the screen without stopping Kodi. Rejected. |
| `inputstream.ffmpegdirect` opening the device | It opens URLs, not libavdevice inputs, and isn't reliable for `iec61883`. Rejected. |
| Named pipe (FIFO) to Kodi | Kodi's file layer tries to seek and probe; that's brittle. UDP over loopback is simpler. Kept as a fallback. |
| Local HTTP (`ffmpeg -listen 1 http://…`) | Works and is lossless (TCP), but adds connect timing issues. Fallback if UDP shows packet loss. |

## One-time system setup (needs root)

The camera's node gets `GROUP=video` from the stock udev rules, but libraw1394
also needs the **local controller node** (`/dev/fw0`), which is `root 0600`. Add:

```
# /etc/udev/rules.d/65-firewire-video.rules
SUBSYSTEM=="firewire", KERNEL=="fw*", GROUP="video", MODE="0660"
```

Then run `sudo udevadm control --reload && sudo udevadm trigger -s firewire`.
The `kodi` user is already in `video`.

Optional: `sudo apt install dvgrab` for testing outside Kodi.

## Add-on design

- **ID**: `script.firewire.live` (type `xbmc.python.script`, provides `video executable`)
- **Python**: Kodi 21 API (`xbmc.python` 3.0.1)
- **Files**:
  - `addon.xml`: metadata
  - `default.py`: Kodi side. Session supervisor, overlay, refresh-rate lock.
  - `resources/lib/firewire.py`: AV/C camera discovery, signal-mode query, bus reset
  - `resources/lib/capture.py`: ffmpeg, UDP feed, recording (`TsStartGate`, `MkvRecorder`)
  - `resources/settings.xml`, `resources/language/resource.language.en_gb/strings.po`
  - `resources/icon.png`, `resources/media/*.png` (overlay graphics)
- **Settings**:
  - Mode: Auto (ask the camera) / HDV (copy) / DV (transcode)
  - Recording folder (default `/srv/firewire-live`)
  - UDP port (default 12345)
  - ffmpeg path (default `/usr/bin/ffmpeg`)
  - Camera GUID (blank = first found; for when several cameras are daisy-chained)
- **Error handling**: status text on the black screen (no camera, waiting for signal,
  ffmpeg error) and notifications for setup problems (FireWire permissions, recording
  folder). A debug log goes to `/tmp/firewire-live.log`, readable without root.

## Camera-side gotchas

- Many HDV camcorders (Sony HDR-FX1/Z1/HC1/HC3, Canon HV20/HV30/XH-A1, JVC GY-HD…)
  have an **i.LINK conversion** menu setting (HDV / DV / auto). Set it to HDV for full
  quality.
- Some models only output over FireWire in **VCR/playback** mode, not live in camera
  mode. Check each camera; playback mode always works.
- **Tape with gaps or mixed DV/HDV sections**: the stream format changes mid-way.
  Since 0.2.0 the add-on notices and restarts the capture in the new format.
- **Paused or stopped tape**: the camera sends nothing, and ffmpeg blocks. The add-on
  retries (with bus resets) about every 10 s until the tape plays again.
- Only one app can own the camera's isochronous channel at a time.

## Risks / unknowns

1. **VIA VT6315 isochronous reliability.** VIA chips have a mixed history on
   Linux; the VT6315 is generally fine for DV/HDV, but this needs testing with a
   real camera. If it drops packets, a TI/LSI-chipset card fixes it.
2. **Latency.** Kodi buffers 1–3 s of live UDP. That's fine for capture but not for
   live monitoring. It can be tuned down with ffmpeg `-fflags nobuffer` and Kodi's
   `advancedsettings.xml` cache settings.
3. **A/V sync over a long capture.** HDV carries its own PCR/PTS and stream copy
   keeps it, so this should be fine. DV transcode uses `-use_wallclock_as_timestamps`
   if drift shows up.

## Milestones

1. ✅ **M0, manual proof** (no add-on, done 2026-12-01): add the udev rule, plug in a camera, run
   `ffmpeg -f iec61883 -i auto -c copy -f mpegts udp://127.0.0.1:12345` and play the URL
   in Kodi. If that shows a picture, everything else is packaging.
2. ✅ **M1, MVP add-on** (0.1.x, done 2026-12-01): start/stop, HDV copy mode, notifications.
3. ✅ **M2** (0.2.0): DV transcode, Auto mode via AV/C signal-mode query, settings,
   camera GUID selection.
4. **M3**: ✅ auto-restart on format change and stall, with a bus reset instead of
   re-plugging (0.2.0); ✅ icon (0.1.1); ✅ GitHub release zip (0.1.1). Still open:
   latency tuning.
5. ✅ **M4, recording** (0.2.0): ● Record toggles lossless recording (HDV `.mkv`,
   DV `.dv`) with an on-screen red dot and counter. Session-scoped refresh-rate lock.

Ideas for later: don't bus-reset while a tape is simply paused (query the transport
state over AV/C instead); fanart; lower latency for live monitoring.
