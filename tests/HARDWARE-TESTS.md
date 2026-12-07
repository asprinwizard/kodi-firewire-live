# Hardware test session: refactor check + 0.3 groundwork

Needs: you at home with the FireWire camera(s) and some tapes, ideally including:
- an HDV tape;
- a DV tape;
- a tape that changes between DV and HDV;
- a tape with several separate scenes.

Claude drives the box over SSH; you work the camera and the remote and say what you see.
Expect about 45 minutes.

Already done (2026-12-02, away from home):
- The refactor build (`/tmp/script.firewire.live-0.2.0-refactor.zip`) is installed on
  media08.
- `~media08/fwtools/firewire.py` has the new `status` command (T1).
- T4 (encoding speed) is finished, with the results in SPEC-0.3.md.

## 0. Before starting (you)

1. Plug the camera into the FireWire card and power it on.
2. Tell Claude "connected". Claude checks that `/dev/fw1` exists and that
   `python3 firewire.py` finds the camera node.

## 1. Refactor regression check (blocks pushing the refactor)

Same as the 0.2.0 tests. Report anything that differs from before.

| # | You do | Expected |
|---|---|---|
| 1.1 | HDV tape playing → start **FireWire Live** | Black screen "Waiting for HDV signal…", one display blank as it goes to 50 Hz, then the picture |
| 1.2 | Press **● Record**, wait ~20 s, press **●** again | Red dot + counter from 00:00:00; disappears on the second press |
| 1.3 | Press **Stop** | Back to Kodi menu, one display blank (back to 30 Hz) |
| 1.4 | DV tape, start FireWire Live | DV picture (4:3 or 16:9) |
| 1.5 | Tape that switches DV↔HDV, recording on | Brief "Reconnecting…", picture comes back in the new format, counter keeps running, no cable re-plug needed |
| 1.6 | Play back the new recordings in Kodi (Videos → FireWire recordings) | HDV `.mkv` plays with no blank part-way in |
| 1.7 | JVC 720p HDV tape (if available): live, then record ~20 s, then play back | Detected as HDV (log shows `playing hdv`); picture, display goes to the tape's rate (50 Hz for 720p25/50); `.mkv` plays back |
| 1.8 | GY-HD110 mixed-frame-rate tape, recording on: play through a rate change; when the camera stops, change its frame-rate setting and press play | "Waiting for HDV signal…" while stopped (bus resets every ~10 s: note if the camera reacts), then picture at the new rate (one display blank if the Hz changes, e.g. 25p→24p/30p), recording continues into a new file |

Claude then checks `/var/tmp/firewire-live.log`, the new files in `/srv/firewire-live`, and
that your refresh setting is back to **Always**. If everything passes, Claude pushes the
refactor commit.

## 2. T1: what the camera reports (for F1 pause handling)

Claude runs `python3 ~/fwtools/firewire.py status 60`, which prints one line a second. Do
each step for about 5 s and say each change out loud (or note the time), so it can be
matched to the log:

**VCR / playback mode:**
1. Tape stopped
2. Play
3. Pause
4. Play again
5. Fast-forward (from stop)
6. Rewind (from stop)
7. Cue/review (FF or REW **while playing**), if the camera has it
8. Stop
9. Eject the tape (no tape)

**Camera mode** (live, if the camera sends live video over FireWire):
1. Camera mode with no tape
2. With a tape, in record-standby
3. Recording (optional, on a scratch tape)

If you have more than one camera model, repeat for each. Claude also runs a capture
alongside to record whether **data was flowing** in each state (the key question in
SPEC-0.3 finding B).

## 3. T2/T6: raw capture with dvgrab (for 0.4 clip splitting)

Needs dvgrab installed once, in your own terminal (sudo):

```
ssh -t -J pi@server.aspdendev.com:1979 media08@media08 'sudo apt install -y dvgrab'
```

Then, for an HDV tape and a DV tape, each with **at least two scenes**: cue to about 10 s
before a scene change, press play, and Claude runs ~30 s of:

```
dvgrab -noavc -format hdv -   (HDV)   /   dvgrab -noavc -format raw -   (DV)
```

Include about 5 s of pause and about 5 s of fast-forward in one of the takes. Claude keeps
the files as golden test files and checks:
- **HDV:** does AUX-V carry the scene_start flag, timecode and rec date/time at dvgrab's
  offsets?
- **DV:** REC ST, timecode, rec date/time and the speed flag.
- **dvgrab:** does it make the FireWire connection by itself with `-noavc`?

## 4. T3: latency (for F2)

Needs the camera in **camera mode** (live).

1. Run a stopwatch on your phone with milliseconds showing.
2. Point the camera at the phone so the stopwatch is on the TV.
3. With a second phone, photograph the TV and the stopwatch phone together. Take 3 photos:
   a. just after FireWire Live starts;
   b. after ~2 minutes;
   c. after switching the camera to VCR mode and back to camera mode. That forces a
      stall and restart, which is where Kodi's delay can grow.
4. Send the photos (or read out both times). Latency = stopwatch − TV.

Claude logs the add-on's timestamps at the same time to split the delay into camera →
box and box → screen.

## 5. Optional: hardware encoding (T4b)

Only if you want 1080p H.264/H.265 conversion to run in hardware later. It installs Intel's
video driver (it also lets Kodi decode in hardware), in your own terminal:

```
ssh -t -J pi@server.aspdendev.com:1979 media08@media08 'sudo apt install -y intel-media-va-driver-non-free vainfo && sudo usermod -aG render kodi'
```

That needs the `non-free` component enabled in apt sources. Claude checks first and tells
you if it isn't. Kodi needs a restart afterwards for the group change to apply.

## 6. 0.3 checks (pause handling, armed recording, settings)

Install 0.3.0, then **restart Kodi** (it caches add-on text, see README).

| # | You do | Expected |
|---|---|---|
| 6.1 | Open the add-on settings | Three categories: Live view, Recording, Advanced (Advanced needs Kodi's settings level at Advanced/Expert). All labels show. |
| 6.2 | HDV tape playing, start FireWire Live, then **Pause** for ~20 s, then **Play** | "Tape paused" on black within ~1–2 s; picture back within ~1–2 s of Play; log has no `resetting FireWire bus` |
| 6.3 | **Stop**, wait 30 s, **Play** | "Tape stopped"; no bus resets; picture back on Play |
| 6.4 | FF, Rewind, cue/review while playing, Eject | "Fast-forward" / "Rewind" / "No tape"; no resets |
| 6.5 | Tape stopped: press **● Record** | Hollow ring + `--:--:--`; no file yet |
| 6.6 | Press **Play** | Red dot, counter from 00:00:00; a file appears |
| 6.7 | Pause ~10 s, Play | Ring while paused (file closed), then a **second** file and the counter restarts |
| 6.8 | Settings: "When the tape pauses" → Continue the same file; repeat 6.7 | Ring and frozen counter while paused; counter carries on from there on Play. One file across the pause, its length matches the counter, and it plays back without a freeze |
| 6.9 | Camera mode with a tape in standby | Live picture (camera reports RECORD pause) |
| 6.10 | Exit | Back to Kodi, refresh setting restored |

Claude checks `/var/tmp/firewire-live.log` (`camera: …` lines, no resets) and the files.

## 7. 0.4 checks (dvgrab receiver, clip splitting)

Install 0.4.x and restart Kodi. dvgrab is already installed on media08. Most of this
replaces T2/T6 in §3: the add-on now does what those raw captures were for.

**First, without the add-on (T6, Claude runs it):** HDV tape playing.
`timeout 10 dvgrab -noavc -format hdv - > /tmp/t6.m2t`: does it receive? Then
`python3 clips.py /tmp/t6.m2t` shows the A1 data (timecode, date). Repeat with a
pause and a play in the 10 s.

| # | You do | Expected |
|---|---|---|
| 7.1 | HDV tape playing, start FireWire Live | Picture as before. Log: `dvgrab: …` (not `ffmpeg: …`) |
| 7.2 | Pause 20 s, Play; Stop 30 s, Play | As 6.2/6.3, and the log shows **no** new `dvgrab:` start: the same dvgrab runs through |
| 7.3 | Cue to ~10 s before a scene change, press ●, Play through 2 scene changes, Stop, exit | 3 files named from the scenes' recording dates (not today's), counter restarts at each scene. Claude checks where each file starts (T2: scene's first frame, not a GOP early/late), and the tags |
| 7.4 | Same with FF/REW while recording | No extra files from winding |
| 7.5 | DV tape (T5): as 7.3 | `.dv` files per scene, dated; picture as before. Paused DV still frame shows but isn't recorded |
| 7.6 | DV↔HDV tape, recording | Format switch as 1.5; new file at the switch |
| 7.7 | JVC 720p tape, recording through a scene change | Plays and records. Splitting: unknown (no Sony A1 data expected). Claude checks what it sends |
| 7.8 | Settings → Advanced → Receiver: ffmpeg; repeat 7.1 | Works as 0.3 (one file, named by current time) |

Claude checks `/var/tmp/firewire-live.log` (`recording to … (scene start)` lines) and the files
(`ffprobe` start frame, duration, tags).

## 8. 0.5 checks (conversion)

No camera needed for most of it. Install 0.5.x and **restart Kodi** (the service
starts at login).

First Claude runs `convert.py` by hand on a real HDV `.mkv` and DV `.dv` from
`/srv/firewire-live` (speed *Faster*), and checks: duration matches, 1920×1080, 50 fps,
square pixels, no combing on a still frame grab, A/V in sync, `creation_time` and tags.

| # | You do | Expected |
|---|---|---|
| 8.1 | Settings → Conversion → H.264, speed Faster; record ~30 s from a tape; exit | Within a few seconds, `/var/tmp/firewire-live-convert.log` shows `converting …`; an `.mp4` appears next to the `.mkv`; notification "Converted …" |
| 8.2 | Start a long conversion (a few minutes of tape), then play any video in Kodi | Log: `pausing conversion`; playback smooth; after stopping: `resuming` |
| 8.3 | Start FireWire Live during a conversion | Paused for the whole session, including while the tape is stopped |
| 8.4 | Reboot mid-conversion | After restart it starts again; no `.converting.mp4` left behind at the end |
| 8.5 | Play the `.mp4` in Kodi | Plays at 50p, picture fills the screen (DV 4:3 pillarboxed) |
| 8.6 | Delete-original on, convert one file | `.mkv` gone only after `.mp4` exists |

## 9. 0.6 checks (pre-roll, subtitles)

| # | You do | Expected |
|---|---|---|
| 9.1 | Tape playing mid-scene; press ● | The file starts about 2 s before the press |
| 9.2 | Press ● about 1 s after a scene change | The file starts at the scene change, not before; no tiny file of the previous scene |
| 9.3 | Pause, wait 5 s, press ● (armed), play | The file starts when play resumes, nothing from before the pause |
| 9.4 | Subtitles on; record a few minutes of HDV and of DV; play each in Kodi | Date and time shown, changing each second, still in step at the end |
| 9.5 | Same with conversion on; play the `.mp4` | The same subtitles appear |
| 9.6 | DV tape via dvgrab | The log shows `tape format: DV/DVCAM PAL` (or DVCPRO for a DVCPRO deck) |

## 10. 0.7 checks (remote tape control, camera folders, counter delay)

| # | You do | Expected |
|---|---|---|
| 10.1 | Tape playing: press ❚❚, then ▶ (or Play/Pause twice) | Tape pauses ("Tape paused"), then plays; picture back |
| 10.2 | ⏩ while playing, then ▶ | Fast play with picture (DV) or "Fast-forward" (HDV), then normal play |
| 10.3 | ■ while playing | Tape stops, "Tape stopped" at once, no "Reconnecting…" |
| 10.4 | ■ again | FireWire Live exits |
| 10.5 | Tape stopped: ⏪, then ■, then ▶ | Rewinds, stops, plays |
| 10.6 | Record armed with tape stopped: ●, then ▶ | Recording starts with the footage |
| 10.7 | *A folder per camera* on; record a few seconds from each camera | `/srv/firewire-live/Panasonic AG-DVX100B/…`, `…/Sony …/…` |
| 10.8 | Counter delay Automatic; record across a scene change | Counter restarts when the new scene appears on screen (log: `latency … s`) |
| 10.9 | Any button that does something unexpected | Note it; the log shows `ignored action N` for unmapped buttons |

## After the session

Claude writes the results into SPEC-0.3.md (T1–T3, T5, T6), updates the plan if anything
surprises, and starts 0.3 (F1 pause handling, latency fix, armed recording).
