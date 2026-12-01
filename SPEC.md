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
HDV camera ──1394──▶ ffmpeg -f iec61883 ──MPEG-TS over udp://127.0.0.1──▶ Kodi player (full screen) ──HDMI──▶ capture
```

1. The user starts **FireWire Live** from the Programs/Video add-ons menu.
2. The add-on checks that a camera node exists (`/sys/bus/firewire/devices/fw*` other
   than the local controller) and that it can open the device nodes.
3. It starts `ffmpeg` as a child process:
   - **HDV** (the usual case): the camera already sends an MPEG-2 transport stream
     (MPEG-2 video at 1440×1080i or 1280×720p, plus MPEG-1 Layer II audio). ffmpeg
     **stream-copies** it (`-c copy -f mpegts`), so there's no re-encode, almost no
     CPU use, and no quality loss.
   - **DV (SD)**: `dvvideo` can't go into MPEG-TS, so it's transcoded to
     high-bitrate MPEG-2 plus MP2 audio. That's cheap on any x86 CPU.
   - **Auto** (default): try copy first; if ffmpeg exits with a codec/muxer
     error, retry in DV transcode mode.
4. Kodi plays `udp://@127.0.0.1:<port>` with `xbmc.Player()`, which goes full
   screen automatically.
5. When the user presses Stop (or Kodi exits, or ffmpeg dies), the add-on
   kills ffmpeg and cleans up.

Kodi handles everything else:
- **Interlacing**: 1080i HDV gets deinterlaced by Kodi's video settings (set
  Deinterlace to Auto). If the HDMI capture should receive interlaced output,
  set Kodi's output resolution to 1080i and turn deinterlacing off instead.
- **Aspect ratio**: HDV 1440×1080 is anamorphic 16:9. The aspect flag is in the
  MPEG-2 sequence header and Kodi honours it.
- **Refresh rate**: enable *Adjust display refresh rate* in Kodi so the output
  runs at 50/25 Hz for PAL HDV (no judder in the capture).
- **OSD**: Kodi only shows the OSD on input. For a clean capture, don't touch the
  remote during the take, or hide the "buffering" notification (see below).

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
  - `default.py`: entry point (preflight → spawn ffmpeg → play → supervise → cleanup)
  - `resources/settings.xml`: settings
  - `resources/language/resource.language.en_gb/strings.po`
  - `resources/icon.png`, `fanart.jpg` (later)
- **Settings**:
  - Mode: Auto / HDV (copy) / DV (transcode)
  - UDP port (default 12345)
  - ffmpeg path (default `/usr/bin/ffmpeg`)
  - Camera GUID (blank = first found; for when several cameras are daisy-chained)
  - Debug: log ffmpeg stderr to the Kodi log
- **Error handling**: a clear Kodi notification for each case: no camera found,
  permission denied on `/dev/fw*` (tells you about the udev rule), ffmpeg missing,
  no data within N seconds (camera not in play/camera mode, or i.LINK output set
  to DV when HDV was expected).

## Camera-side gotchas

- Many HDV camcorders (Sony HDR-FX1/Z1/HC1/HC3, Canon HV20/HV30/XH-A1, JVC GY-HD…)
  have an **i.LINK conversion** menu setting (HDV / DV / auto). Set it to HDV for full
  quality.
- Some models only output over FireWire in **VCR/playback** mode, not live in camera
  mode. Check each camera; playback mode always works.
- **Tape with gaps or mixed DV/HDV sections**: the stream format changes mid-way,
  so ffmpeg stops. A later version could auto-restart on format change.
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
3. **M2**: DV transcode and Auto mode, settings, camera GUID selection.
4. **M3**: auto-restart on stream loss or format change, latency tuning, icon/fanart,
   GitHub release zip (installed via *Install from zip file*). Icon done in 0.1.1.
