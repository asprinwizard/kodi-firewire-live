# FireWire Live for Kodi

A Kodi add-on that plays a FireWire (IEEE 1394 / i.LINK) HDV or DV camcorder full screen,
and records it losslessly. Plug an old HDV camera into a Kodi box's FireWire card, and the
box's HDMI output carries the camera picture and sound. That makes the Kodi box a
FireWire-to-HDMI converter for cameras that have no HDMI, e.g. to feed an HDMI capture
device.

```
HDV/DV camera ──FireWire──▶ dvgrab (or ffmpeg) ──MPEG-TS over local UDP──▶ Kodi player ──HDMI──▶ TV / capture
                                    └──▶ recording, a file per scene (.mkv for HDV, .dv for DV)
```

- **HDV** is stream-copied: no re-encode, no quality loss, almost no CPU.
- **DV** is converted to MPEG-2 for display, but recorded as the original DV.
- The add-on asks the camera whether it's sending HDV or DV, and follows tapes that switch
  between the two.
- The screen stays clean: no Kodi menus or OSD on top of the picture, only a red dot and
  counter while recording.
- Recordings are split into a file per scene, named from when the scene was recorded
  (needs `dvgrab`).
- Optionally, each recording is converted in the background to an H.264/H.265 `.mp4`
  that plays anywhere, while Kodi is otherwise idle.

See [SPEC.md](SPEC.md) for the design.

## Requirements

- Linux with the kernel FireWire stack (`firewire_ohci`), so `/dev/fw*` exists
- A FireWire card. Tested on a VIA VT6315; TI/LSI chipsets are the safest choice.
- Kodi 21 (Omega) or later
- `ffmpeg` built with `--enable-libiec61883`. Check with `ffmpeg -devices | grep iec61883`.
  Debian 13's packaged ffmpeg has it.
- `libraw1394` and `libavc1394` (pulled in by ffmpeg's iec61883 support)
- `dvgrab` (Debian package `dvgrab`), recommended: it passes the tape's own data through,
  which scene splitting and recording dates need. Without it the add-on uses ffmpeg to
  receive, as before 0.4.

## Install

### 1. Allow FireWire access (once, needs root)

By default `/dev/fw*` is root-only. This rule gives the `video` group access:

```sh
sudo cp udev/65-firewire-video.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger -s firewire
```

The user Kodi runs as must be in the `video` group (`id kodi`). With a camera connected,
`ls -l /dev/fw*` should show `crw-rw---- root video` for every node.

### 2. Create the recordings folder (once, needs root)

```sh
sudo install -d -o kodi -g video -m 2775 /srv/firewire-live
```

Anyone in the `video` group can then copy recordings off. To use a different folder, set
*Recording folder* in the add-on settings.

### 3. Install the add-on

Download `script.firewire.live-<version>.zip` from
[Releases](https://github.com/asprinwizard/kodi-firewire-live/releases), or build it
yourself with `./build.sh`, which needs only `python3` and writes to `dist/`. Then either:

- **From the Kodi UI:** enable *Settings → System → Add-ons → Unknown sources*, then
  *Add-ons → Install from zip file* and pick the zip.
- **By hand:** unzip into the Kodi user's add-ons folder and enable the add-on:
  ```sh
  sudo -u kodi python3 -m zipfile -e script.firewire.live-<version>.zip /home/kodi/.kodi/addons/
  kodi-send --action="UpdateLocalAddons"
  ```
  The add-on then appears under *Add-ons → My add-ons → Program add-ons*. It may need
  enabling there the first time. When updating this way, restart Kodi afterwards: Kodi
  caches an add-on's text, so new code runs but settings labels can show blank until
  a restart.

## Use

1. Connect the camera and power it on.
2. Put it in **play (VCR) mode**. Some models also send live video over FireWire in
   camera mode.
3. Set the camera's **i.LINK output to HDV** for HD tapes. Many HDV cameras have an
   "i.LINK conv" or "HDV→DV" menu setting.
4. Open **FireWire Live** from *Add-ons* (Video or Program add-ons), or run
   `kodi-send --action="RunAddon(script.firewire.live)"`.
5. The screen goes black with a small status line until the picture arrives, normally
   within a few seconds.

| Remote button | Action |
|---|---|
| ● Record | Start/stop recording. A red dot and `HH:MM:SS` counter appear top right. Pressed while the tape is stopped or paused, it **arms** recording: a hollow ring and `--:--:--` until the tape plays. |
| ▶ / ❚❚ (Play, Pause, Play/Pause) | Play or pause the **tape** |
| ■ Stop | Stop the tape. Pressed again (tape already stopped, or the camera in camera mode), exit. Also works while the picture is starting, when Kodi gets the button rather than the add-on |
| ⏩ / ⏪ | While playing or paused: fast play with picture (cue/review). Stopped: fast wind |
| Back | Exit (also stops any recording) |
| anything else | Ignored, so no menus or OSD can appear on the output |

The tape buttons work with cameras that accept AV/C tape commands (most DV/HDV
camcorders and decks do, in VCR/play mode). The log shows each one as `tape play:
accepted` or `rejected`. Combined with armed recording: press ●, then ▶, and the
recording starts with the footage.

The add-on asks the camera what the tape is doing. When the tape is paused, stopped,
winding or ejected, the screen goes black with *Tape paused*, *Tape stopped*,
*Fast-forward*, *Rewind* or *No tape*. When the tape plays again, the picture comes
back within about a second. Kodi's playback is restarted then, so the delay doesn't
build up over a session.

If the tape changes between HDV and DV, the add-on restarts the stream automatically.
A recording carries on into a new file.

### Display refresh rate

If Kodi's *Adjust display refresh rate* is on, Kodi normally switches the HDMI output on
every playback start and stop. Each switch blanks the TV or capture device for a moment.
For the session, the add-on turns it *Off*: Kodi 21 can freeze if playback is stopped while
it's switching the display (which it does as a stream opens), and tape format changes stop
and restart playback. The preview plays at the menu's refresh rate; recordings aren't
affected. Your setting is restored when you
exit. It's also restored on the next run if Kodi crashed mid-session.

### Recordings

The counter is delayed to match the picture, which runs a few seconds behind the tape,
so at a scene change it restarts when the new scene appears on screen. The delay is
measured automatically (logged as `latency … s`); it can also be set by hand.

Recordings go to `/srv/firewire-live` (or, with *A folder per camera*, a folder in it named
from the camera, e.g. `/srv/firewire-live/Panasonic AG-DVX100B/`), **a file per scene**: a new file starts where the tape
shows a new recording, from the camera's scene marker or a jump in the tape's timecode
(the same rules as `dvgrab -autosplit`). Fast-forward, rewind and pause never split a file.
Each file is named from the date and time its scene was recorded, e.g.
`2007-06-14_101503.mkv`, with `_2`, `_3` added if two scenes share a second. If the tape
has no recording date, the file is named by the current time. HDV `.mkv` files also carry
the recording date and the start timecode as tags (`DATE_RECORDED`, `TIMECODE`).

Pressing ● also keeps the **2 seconds before** it was pressed (setting *Keep footage from
before Record is pressed*), so a late press doesn't lose a scene's opening. That footage
never reaches back past the start of the scene or a pause.

Optionally, an `.srt` subtitle file next to each recording shows the date and time it was
filmed, changing each second, like a camcorder's date display (setting *Write subtitles
with the recording date*). Kodi shows it with the recording and with its converted `.mp4`,
which has the same name.

For tapes whose scene markers are missing, you can also split where the recording time
jumps by more than a minute, 5 minutes, and so on.

With the dvgrab receiver, the log's first lines name the DV format: *DV/DVCAM* (they're
recorded identically, so can't be told apart) or *DVCPRO*, and PAL or NTSC.

Scene splitting and recording dates need the dvgrab receiver (see *Requirements*). With the
ffmpeg receiver, HDV and DV recordings are one file per Record press, named by the
current time: ffmpeg drops HDV's scene data and rewrites DV's.

Recording only writes while there's footage: the tape playing, or the camera live in
camera mode. Pausing the tape closes the file, and playing again starts a new one (see
*When the tape pauses* below). Timestamp jumps on the tape, which JVC HDV cameras
produce, are closed up as the file is written, so playback doesn't freeze.

| Source | File | Contents |
|---|---|---|
| HDV | `.mkv` | The camera's MPEG-2 video and MPEG audio, bit-for-bit (stream copy). Starts on a GOP boundary. |
| DV | `.dv` | Raw DV frames exactly as on tape (with dvgrab: including the tape's timecode and dates) |

HDV goes into MKV rather than `.m2t` because Kodi knows an MKV's frame rate up front. It
then switches the display refresh rate *before* playback starts. With `.m2t`, Kodi only
switches about 4 s in, blanking the screen mid-playback.

To play recordings in Kodi, add the folder as a video source: *Videos → Files → Add
videos… → `/srv/firewire-live/`*, content type **None**. Stop FireWire Live first:
playing a file ends the live session.

For editors that don't open MKV (Premiere Pro, Final Cut), re-wrap to `.m2t` losslessly:

```sh
ffmpeg -i 2026-12-01_214146.mkv -map 0 -c copy -f mpegts 2026-12-01_214146.m2t
```

### Converting to .mp4

The native files are lossless copies of the tape, but interlaced, in MPEG-2 or DV, and
(for HDV) with non-square pixels. Turn on *Conversion → Convert recordings to* to also get
an `.mp4` next to each recording that plays anywhere:

- deinterlaced to one frame per field (1080i50 → 1080p50, PAL DV → 50p, NTSC → 59.94p),
  with the field order set from the format (HDV top field first, DV bottom field first);
- square pixels at 1920×1080 (4:3 DV is pillarboxed), or at the tape's own size;
- H.264 or H.265 with AAC stereo; the recording date goes into the file's
  `creation_time` (and the MKV's tags are kept).

Conversion runs in the add-on's background service, one file at a time at the lowest CPU
priority, and **pauses while Kodi plays any video**, FireWire Live included. It's slow on
a small box: on media08 (Core i3-8100T), an hour of HDV takes about 1 hour at *Faster*,
3.5 hours at *Balanced* with H.264, and about 7 hours with H.265. Jobs survive a restart;
a conversion cut short starts again from the beginning.

The `.mp4` is written as `NAME.converting.mp4` and renamed when it's finished and
`ffprobe` shows it's as long as the original. Only then, and only if you turn it on, is
the original deleted. Failed jobs are set aside (in the add-on's profile folder,
`queue/failed`) and logged to `/var/tmp/firewire-live-convert.log`.

Only recordings made after conversion is turned on are converted.

## Settings

| Category | Setting | Default | Notes |
|---|---|---|---|
| Live view | Stream mode | Auto (ask the camera) | Auto asks the camera what it's sending, and keeps checking every second. You can also force HDV (copy) or DV (transcode to MPEG-2 for display). |
| Recording | Recording folder | `/srv/firewire-live` | Must be writable by the Kodi user |
| Recording | Wait for footage | on | Record only while the tape plays or the camera is live. Off: also record the still frames some DV cameras send while paused. |
| Recording | When the tape pauses | Close the file | Or *Continue the same file*: the ring shows and the counter freezes while paused, as nothing is written |
| Recording | Split recordings at scene changes | on | A file per scene, named from its recording date (dvgrab receiver) |
| Recording | Also split when the recording time jumps by more than | Off | 1 minute to 1 hour. For tapes without scene markers. Shown at settings level *Standard* and above. |
| Recording | Keep footage from before Record is pressed | 2 seconds | Or Off, or 5 seconds. Never earlier than the scene's start or a pause. The counter still starts at 0. |
| Recording | Write subtitles with the recording date | off | An `.srt` per file. Needs dates on the tape (DV via dvgrab, Sony/Canon HDV). |
| Recording | A folder per camera | off | A folder per camera make and model, as the camera reports it (else `Camera <GUID>`) |
| Recording | Delay the counter to match the picture | Automatic | Measured from Kodi's playback. Or Off, or 1 to 5 seconds. |
| Recording | Counter shows | Time in this clip | Footage written to the current file (matches its length). Or *Time since Record was pressed* (clock time) |
| Conversion | Convert recordings to | Don't convert | *H.264 .mp4* or *H.265 .mp4* (smaller files, about twice as slow) |
| Conversion | Size | 1920×1080 | Or *Same as the tape* (square pixels: HDV 1920×1080, PAL DV 768×576) |
| Conversion | Quality | Standard | CRF 20 (H.264) / 22 (H.265). *Higher*: 18/20. *Smaller files*: 23/25. |
| Conversion | Encoding speed | Balanced | x264/x265 preset *medium*. *Faster*: veryfast (bigger files), *Slower*: slow (smaller). Same picture quality. |
| Conversion | Delete the original after converting | off | Only after the `.mp4` is verified |
| Advanced | Receiver | Automatic | *Automatic* uses dvgrab if it's installed, and falls back to ffmpeg if dvgrab fails twice in a row. Or force *dvgrab* or *ffmpeg*. |
| Advanced | Loopback UDP port | 12345 | Local port between the add-on and Kodi |
| Advanced | ffmpeg path | `/usr/bin/ffmpeg` | |
| Advanced | Camera GUID | blank | Blank uses the first camera found. Set it if several are daisy-chained. |

The Advanced settings show when Kodi's settings level is *Advanced* or *Expert*.

## Troubleshooting

The add-on writes a log to **`/var/tmp/firewire-live.log`**, readable without root and kept
across a reboot; the previous session's is `/var/tmp/firewire-live.old.log`. Kodi's own log
(`~kodi/.kodi/temp/kodi.log`, previous session `kodi.old.log`) has the same lines.

| On screen | Fix |
|---|---|
| Connect a FireWire camera | No camera found on the bus. Check the cable and camera power, and put it in play mode. |
| Tape paused / Tape stopped / No tape | Normal: press play on the camera. |
| Waiting for HDV/DV signal… | The camera says it's playing (or can't say) but nothing arrives. After 8 s the add-on restarts the capture and resets the FireWire bus. Retries then slow down to once a minute, with at most one bus reset every 5 minutes. |
| Recordings not split, or named by the current time | The log's first lines show which receiver ran (`dvgrab:` or `ffmpeg:`). Install dvgrab, or check the log for why it failed. Tapes without a recording date (some JVC HDV) are named by the current time. |
| Receiver error: … | See the log. *Permission denied* means the udev rule (install step 1) is missing. |
| Notification: cannot open FireWire port | Same: install the udev rule and check the Kodi user is in `video`. |
| Notification: Cannot record to … | Create the recordings folder (install step 2), or fix its permissions. |

If a camera stops sending after a format change, the add-on resets the FireWire bus itself.
That has the same effect as unplugging and re-plugging the cable.

To test outside the add-on, with the camera playing:

```sh
ffmpeg -f iec61883 -i auto -c copy -f mpegts udp://127.0.0.1:12345
# in another shell:
kodi-send --action="PlayMedia(udp://@127.0.0.1:12345)"
```

## Development

- `script.firewire.live/default.py`: Kodi glue. Settings, overlay (record indicator,
  input capture), player, refresh-rate handling.
- `script.firewire.live/resources/lib/supervisor.py`: the session state machine (connect,
  detect HDV/DV, play, watch, restart, record, bus reset). No Kodi imports; everything
  is injected.
- `tests/`: no Kodi or hardware needed: `python3 -m unittest discover -s tests -v`.
  Supervisor tests use fakes and a virtual clock; capture tests run `cat` and a fake
  ffmpeg as subprocesses.
- `script.firewire.live/resources/lib/firewire.py`: camera discovery, HDV/DV query (AV/C)
  and bus reset via `libraw1394`/`libavc1394` (ctypes). No Kodi imports: run
  `python3 firewire.py` to see the camera, its name and mode, `python3 firewire.py reset`,
  or `python3 firewire.py cmd play` (also pause, stop, cue, review, "wind forward",
  "wind rewind").
- `script.firewire.live/resources/lib/capture.py`: the receivers (dvgrab, ffmpeg), UDP
  feed and recording. No Kodi imports: `python3 capture.py ffmpeg|cat hdv|dv FILE PORT
  FOLDER SECONDS` replays a file as if it came from a camera and records it (`cat` stands
  in for dvgrab).
- `script.firewire.live/resources/lib/clips.py`, `tapemeta.py`: clip splitting and the
  tape's metadata (timecode, recording date, scene starts). `python3 clips.py FILE`
  lists the scenes in a raw `.dv` or `.m2t`.
- `script.firewire.live/service.py` and `resources/lib/convert.py`: the background
  conversion (queue, ffmpeg plan, pause/resume, verification). `python3 convert.py FILE
  [h264|h265]` converts one file from a shell.
- `tools/fake_scenes.py`: adds HDV scene metadata to a recording that has none, for
  testing splitting on real video.
- `build.sh`: packages `dist/script.firewire.live-<version>.zip`
- `tools/make_icon.py`, `tools/make_media.py`: draw the icon and overlay graphics with
  Pillow
- `udev/65-firewire-video.rules`: device permissions

Bump `version` in `addon.xml` for every release so Kodi picks up the change.

## Licence

[MIT](LICENSE)
