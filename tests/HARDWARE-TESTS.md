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

Claude then checks `/tmp/firewire-live.log`, the new files in `/srv/firewire-live`, and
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

## After the session

Claude writes the results into SPEC-0.3.md (T1–T3, T5, T6), updates the plan if anything
surprises, and starts 0.3 (F1 pause handling, latency fix, armed recording).
