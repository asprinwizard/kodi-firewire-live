# FireWire Live: 0.3 and later

Status: **draft, revised after devil's-advocate review**, 2026-12-02. Builds on
[SPEC.md](SPEC.md), which describes 0.2.0. The "Review log" at the end records what
changed and why.

## Requested features

| # | Feature | Short version |
|---|---|---|
| F1 | Paused tapes | When the tape is paused or stopped, wait quietly: no capture restarts and no bus resets |
| F2 | Lower latency | Cut the delay between camera and HDMI out, for **live camera monitoring** |
| F3 | Clip splitting | One file per recorded scene |
| F4 | Record waits for play | Recording armed while stopped starts writing only when real footage arrives |
| F5 | Settings | Toggles for the above, plus output format: native, or deinterlaced 1920×1080 H.264 / H.265 |
| F6 | More formats | DVCAM and DVCPRO (25 Mb/s). DVCPRO50 / DVCPRO HD: see F6, not feasible on this stack. |

## Findings that shape the design

### A. 0.2.0 doesn't capture raw DV (verified)

0.2.0 records DV with `ffmpeg -f iec61883 … -c copy -f dv`. ffmpeg's DV muxer rebuilds
each frame's header, subcode, VAUX and AAUX, and re-packs the audio from PCM. Decoding a
real 0.2.0 recording (`2026-12-01_214829.dv`):

| Pack | Value in file | Meaning |
|---|---|---|
| Recording date (0x62) | `62 ff c1 01 70`: 1970-01-01 | ffmpeg default, not the tape's date |
| Recording time (0x63) | `00:00:08`, `00:00:12`, … | seconds since ffmpeg started |
| Timecode (0x13) | `00:00:08:17`, … | regenerated |

Video DIF blocks are intact. Audio is re-packed, and with 0.2.0's `-map 0:a:0`, channels
3–4 of 12-bit 32 kHz (4-channel) tapes are dropped. The tape's timecode, recording
date/time, REC ST flag and speed flag are lost. For HDV, ffmpeg drops the camera's AUX-A/AUX-V
streams (PMT types `0xA0`/`0xA1`), which carry the same metadata.

**Consequence:** clip splitting (F3) and honest lossless recording need the bytes as they
come off the bus. ffmpeg's `iec61883` input can't deliver that.

### B. Transport state (verified in headers): a hint, not the truth

`avc1394_vcr_status()` returns AV/C `TRANSPORT STATE` (`0xD0`): opcode `0xC1` LOAD
MEDIUM, `0xC2` RECORD, `0xC3` PLAY, `0xC4` WIND. Operands include PLAY forward `0x75`,
PLAY pause `0x7D`, WIND stop `0x60`. `avc1394_vcr_get_timecode2()` returns the tape
timecode.

But it doesn't say whether video is flowing:
- In **camera mode** the tape subunit typically reports RECORD-pause, WIND stop, or
  LOAD MEDIUM (no tape), **while live video streams**.
- DV camcorders keep sending (still) frames when the tape is paused, and send trick-play
  frames during PLAY cue/review (PLAY with operands other than `0x75`). WIND FF/REW
  usually sends nothing.

dvgrab (the reference Linux capture tool) gates capture on the DV frame's own **speed
flag** (`IsNormalSpeed()`), not on AV/C state. **Rule: data arrival is the primary signal.
Transport state only suppresses fault recovery and labels the screen.**

### C. libiec61883 is 25 Mb/s only (verified in source)

`dv_recv_handler` only passes on packets with `len == DIF_BLOCK_SIZE + 8` (488 bytes, one
480-byte DIF block). The frame buffer computes frames as `(DSF ? 300 : 250) * 480`.
DVCPRO50 (SMPTE 396M) uses 960-byte payloads, which are silently discarded. dvgrab's DV
code also knows only 120000/144000-byte frames. See F6.

### D. Kodi's live-stream buffering (verified in source, Kodi Omega)

- `CDVDInputStreamFFmpeg::Open()` sets `m_realtime = true` for any `udp://`/`rtp://`
  path. There is no `isrealtimestream` property to set; we're already "realtime".
- For realtime streams, `HandlePlaySpeed()` starts the clock at
  `audio.starttime − cachetotal − 400 ms` (hard-coded).
- The live speed adjust only ever **slows** the clock (−5% when the audio buffer level is
  under 5, back to normal above 10). It never speeds up to catch up. **Any stall or
  rebuffer adds latency for the rest of the playback.**
- The demuxer's read timeout is 20 s, then it retries. Playback can survive a pause,
  but with growing latency.

So the reliable latency fix is to **restart Kodi playback (not the capture) whenever the
buffer has grown**: after a pause/resume, a stall, or when measured latency drifts. With
0.2's "On start" refresh lock, a playback restart doesn't blank the display.

### E. Unknowns, to test first

| Id | Question | How |
|---|---|---|
| T1 | Transport state per camera, in camera mode and VCR mode (play, pause, stop, FF/REW, cue, no tape) | `firewire.py status` (new) |
| T2 | Confirm dvgrab's HDV AUX-V layout on our cameras: timecode at bits 298–327, date 338–359, time 369–391, scene_start = `!bit394` (Sony/Canon 1080i; JVC 720p may differ) | dvgrab raw capture → parser |
| T3 | Where the latency goes: camera→add-on vs add-on→screen | Log wall-clock time at UDP send; burned-in-clock rig for add-on→screen; stopwatch filmed by the camera for end to end |
| T4 | Hardware encode on the box (VAAPI/QSV), and software x264/x265 speed at 1080p50 | `vainfo`, ffmpeg speed tests on a recorded clip |
| T5 | DVCAM / DVCPRO25 decks over the VT6315 | dvgrab raw capture + DIF header/VAUX dump |
| T6 | dvgrab as receiver: does `-noavc -guid …` still make the CMP connection? Does it handle bus resets and mid-tape DV↔HDV changes the way we need? | Run on the box with each camera |

T1–T3, T5 and T6 need the user's cameras.

**T4 results (2026-12-02, media08):** Intel Core i3-8100T (4 cores), 7 GB RAM, Intel UHD
Graphics 630 (Coffee Lake). Software encoding of a real HDV clip, bwdif → 1080p50, scaled to
1920×1080, all cores:

| Encoder | Speed | 1 h of tape takes |
|---|---|---|
| libx264 veryfast, CRF 20 | 0.92× realtime | ~1 h 5 min |
| libx264 medium, CRF 20 | 0.29× | ~3.5 h |
| libx265 veryfast, CRF 22 | 0.29× | ~3.5 h |
| libx265 medium, CRF 22 | 0.14× | ~7 h |
| `h264_vaapi` / `hevc_vaapi` | fails: "No VA display found" | no Intel VA driver installed (`/usr/lib/x86_64-linux-gnu/dri/` has no `iHD`/`i965`) |

This confirms F5's design: conversion is a background queue, never real time, and never
during live view (x264 veryfast alone uses the whole CPU). UHD 630 supports H.264/HEVC 8-bit
hardware encode. Enabling it needs `intel-media-va-driver-non-free` (Debian non-free)
installed by the user, plus the Kodi user's access to `/dev/dri/renderD128` (group
`render`). This is a follow-up test (T4b) before 0.5. It would also let Kodi use hardware
decoding, which it can't today.

## Architecture change: out-of-process raw receiver (0.4)

The receiver runs as a **separate process**, never inside Kodi:
- A crash in a C library or a ctypes call must not take down the TV UI.
- Kodi force-killing the script must not leave a FireWire connection open.
- HDV via libiec61883 is about 16,600 Python callbacks a second. That would compete
  for the GIL with Kodi's other Python add-ons.

**Preferred: dvgrab** (Debian package, 3.5), started by the add-on:
`dvgrab -noavc [-guid G] -format raw -` (DV: raw DIF frames) or `-format hdv -` (HDV: raw TS),
writing to stdout. dvgrab already handles connection management and bus resets. The add-on
reads stdout and:
- **DV**: splits it into frames (fixed size from DSF), parses subcode/VAUX/AAUX per frame
  (cheap at 25 frames/s), writes raw `.dv`, and pipes frames to an ffmpeg transcode for display.
- **HDV**: filters TS packets: AUX PIDs parsed for metadata. The live feed to Kodi has the
  AUX PIDs stripped (Kodi doesn't need them). Recording keeps them, or remuxes to MKV.

**Fallback** (if T6 shows dvgrab can't do what we need): a small system-`python3` helper
process using libiec61883 via ctypes, writing to stdout in the same format, plus its own
bus-reset handler that calls `iec61883_cmp_reconnect`.

The capture side keeps the supervisor's "kill → reset bus" safety net. It should rarely fire.

**T1 results (2026-12-03, Sony HDV camcorder, 1080i tape, add-on 0.2.2 running):**
`firewire.py status` once a second, with the add-on's log for whether data arrived.
Response code `0xB` (IN TRANSITION) shows for 1–3 s after every change, then `0xC`
(STABLE). Timecode reads correctly throughout, including while winding.

| User action | Transport state (opcode operand) | Data from camera? | Add-on 0.2.2 did |
|---|---|---|---|
| Play | PLAY forward (`C3 75`) | yes | picture |
| Pause | PLAY pause (`C3 7D`) | **no** (HDV sends nothing while paused, unlike DV) | stall at 5 s, kill, bus reset |
| Play after pause | PLAY forward | yes | picture back **5 s** after play pressed |
| Stop | WIND stop (`C4 60`) | no; ffmpeg exits by itself ("No more input data available") | retry + bus reset every ~14 s |
| FF from stop | WIND fast-forward (`C4 75`) | no | retries/resets |
| Rewind from stop | WIND rewind (`C4 65`) | no | retries/resets |
| Cue (FF while playing) | PLAY `C3 3E` (fast forward play) | **no** | stall, restart |
| Review (REW while playing) | PLAY `C3 4E` (fast reverse play) | **no** | stall, restart |
| Eject | LOAD MEDIUM stop (`C1 60`), timecode `None` | no | retries/resets |
| Camera mode, no tape | WIND stop, timecode `None` | no (this Sony needs a tape for live output) | retries/resets |
| Camera mode, tape, record-standby | RECORD pause (`C2 7D`) | **yes** (live) | picture |

Conclusions:
- On this camera the transport state predicts data exactly: data flows only in PLAY
  forward and RECORD pause. Finding B's warning still stands for other cameras (DV
  camcorders send still frames when paused), so the F1 rule stays data-first. But
  "not playing" states can now safely suppress every restart and bus reset.
- With no data, ffmpeg's iec61883 input **ignores SIGINT**, so every retry ends in a kill
  plus bus reset (`ffmpeg did not exit on SIGINT; killing`). F1 must not start a capture
  while the state is a known non-playing one. It should poll the transport state (it
  answers instantly) and start the capture when it goes to PLAY forward or RECORD.
- On stop, ffmpeg exits by itself, so "keep the capture alive through a stop" isn't
  possible with the ffmpeg backend. Restart on resume is the 0.3 path. Still to check:
  whether a restart without a bus reset reconnects cleanly when the format hasn't
  changed (the 0.2 bus reset was added for a format change).
- Status labels map directly: `C3 7D` "Paused", `C4 60` "Stopped", `C4 75`/`C3 3E`
  "Fast-forward", `C4 65`/`C3 4E` "Rewind", `C1 xx` with no timecode "No tape".

## F1: Paused and stopped tapes (0.3)

Primary signal: **is data arriving**. Transport state only labels the screen and decides
whether a lack of data is a fault.

| Data arriving? | Transport state | Behaviour |
|---|---|---|
| yes | any (including RECORD-pause, LOAD MEDIUM in camera mode) | Normal live view. Never show "No tape"/"Stopped" while there's a picture. |
| yes, still frames (DV paused) | PLAY pause | Keep showing the still frame, with a small "Paused" label in a corner |
| no | PLAY pause, WIND (stop/FF/REW), LOAD MEDIUM | Not a fault. Keep the capture alive. Black screen with status ("Stopped", "Winding", "No tape"). No restarts, no bus resets. |
| no | PLAY forward or RECORD | Fault after 5 s: restart capture, then bus reset as today |
| no | query fails / not implemented | 0.2.0 behaviour, but with **back-off**: restart at 10 s, 30 s, then every 60 s; bus reset at most once per 5 min |

**On resume** (data starts again after a gap): **restart Kodi playback, not the capture**
(finding D). Kodi will otherwise carry the extra buffer forever. The capture process
keeps running throughout.

0.3 ships this on the current ffmpeg backend. Note the limits until 0.4: no DV speed
flag, so DV "paused" comes only from the transport state.

## F2: Lower latency (0.3, measure first)

Scope: **live camera monitoring**. For tape playback, latency barely matters. The camera's
own encoder delay (HDV in camera mode) can't be removed by us.

1. **Measure (T3)**: split camera→add-on and add-on→screen. Then decide.
2. Levers, each kept only if measurement shows a gain:

| Lever | Expectation |
|---|---|
| Restart Kodi playback after any stall/resume, and if measured latency drifts more than 0.5 s above its post-start value | **Main lever**: stops latency creeping up (finding D) |
| ffmpeg mpegts `-muxdelay 0 -muxpreload 0` | Probably about 0 (Kodi doesn't slave to PCR). Test only. |
| DV transcode: `-fflags nobuffer`, small `-probesize`/`-analyzeduration`, short GOP | Faster start, small steady-state gain |
| Kodi `advancedsettings.xml` cache | Global. Document only; the add-on must not change it |

3. **Target: decided after T3.** Kodi's 400 ms fixed offset plus the HDV GOP and the
   deinterlacer put a floor around 0.5 s or more on add-on→screen.

Setting "Low-latency live view" (default **off**): enables the drift-restart and the
transcode tweaks.

## F3: Clip splitting (0.4, needs the raw receiver)

A new clip starts when, **and only while the tape is at normal play speed** (DV speed flag
/ HDV equivalent, so FF/REW/cue scanning never cuts files):

1. **REC ST** (DV: AAUX source-control pack `0x51`; recording-start bit clear) or HDV
   AUX-V **scene_start**. This is what dvgrab's `-autosplit` uses. **Primary.**
2. Timecode discontinuity (jump > 1 s, or backwards). Secondary.
3. Recording date/time gap greater than N seconds (setting, default off; dvgrab's
   `-autosplit=N`). Third.
4. Format change HDV↔DV (already a new file since 0.2.0).

- **Reference parsers**: dvgrab's `dvframe.cc` (DV packs, REC ST, speed) and
  `iec13818-1.cc` (Sony/Canon HDV AUX-V fixed bit offsets). T2 confirms the offsets per
  camera. JVC 720p is unknown.
- **File naming**: the clip's recording date/time when present
  (`2007-06-14_101503.dv`), else the system time. `_2`, `_3` on collisions.
- **Metadata in the file**: raw `.dv` keeps everything. For HDV `.mkv`, write the
  recording date/time and start timecode as Matroska tags, so they aren't only in the
  filename. Optional `.srt` sidecar with the recording date/time (like dvgrab `-srt`).
- **On screen**: the counter resets per clip (setting: per clip / whole session).

## F4: Recording waits for play (0.3 basic, 0.4 exact)

- Pressing ● while there's no footage **arms** recording: a hollow red ring, counter
  `--:--:--`.
- **0.3**: writing starts on the first data after arming (HDV: first GOP start), unless the
  transport state says paused or winding. Data, not a 1 s transport poll, triggers it,
  so the start of a scene isn't lost.
- **0.4**: writing starts on the first normal-speed frame, and a **pre-roll** ring buffer
  (2 s) is prepended, so a scene's first frames are kept even if the decision lags.
- Pause/stop while recording: setting "On pause": **close the file** (default) or
  **continue the same file**. With splitting on, a resume that's really a new scene
  (REC ST) always makes a new file anyway.

## F5: Settings and output formats (settings 0.3; encoding 0.5)

| Category | Setting | Default |
|---|---|---|
| Live view | Stream mode (Auto/HDV/DV) | Auto |
| Live view | Low-latency mode (F2) | off |
| Recording | Folder | `/srv/firewire-live` |
| Recording | Wait for footage (F4) | on |
| Recording | On pause: close file / continue | close |
| Recording | Split into clips (F3) | on (0.4+) |
| Recording | Also split on recording-time gap of N s | off (0.4+) |
| Recording | Counter: per clip / session | per clip |
| Recording | HDV container: MKV / raw M2T | MKV |
| Recording | Write .srt with recording date | off |
| Output (0.5) | Convert to: none / H.264 / H.265 | none |
| Output (0.5) | Delete the native file after a verified conversion | **off** |
| Output (0.5) | Resolution: 1920×1080 / source | 1920×1080 |
| Output (0.5) | Quality (CRF) | 20 (H.264), 22 (H.265) |
| Advanced | ffmpeg path, UDP port, camera GUID, debug log | as now |

**Encoding: after the clip, in a service, never during live view.**
- The native recording is always written first.
- Conversion runs in an **`xbmc.service` extension** (a second extension point in the same
  add-on). The script ends when the user exits, so it can't host a queue. The service runs
  queued jobs one at a time, `nice -n 19`, and **pauses while a FireWire Live session is
  active**. Software x264/x265 at 1080p would compete with Kodi's decode and deinterlace for
  CPU, memory bandwidth and thermals. Queue persisted in `addon_data`.
- Pipeline: `bwdif=mode=send_field` with the parity set explicitly (HDV top field first, PAL
  DV bottom field first; don't trust the input tags) → 1080i50 → 1080p50, 576i → 50p → scale to
  1920×1080 (HDV 1440×1080 → square pixels; 4:3 DV pillarboxed; 16:9 DV from the VAUX aspect
  flag) → `libx264`/`libx265`, or `h264_vaapi`/`hevc_vaapi` if T4 shows they work →
  `.mp4` with AAC. 4-channel DV audio: keep channels 1–2 by default; setting to mix or keep all.
- Deleting the native file: only if the setting is on, after `ffprobe` confirms the output's
  duration matches the source within 1 frame.
- Notification when each conversion finishes, but **not** while a live session is running.

## F6: More tape formats (DVCAM/DVCPRO25 in 0.4)

| Format | Bitrate | Expectation on this stack |
|---|---|---|
| DVCAM | 25 Mb/s | Same bitstream and APT as DV (locked audio is at most hinted by the AAUX LF bit). Works as DV. Label "DV/DVCAM"; don't claim to tell them apart. |
| DVCPRO (25) | 25 Mb/s | DV-family frame, 4:1:1. Identified by **STYPE in the VAUX source pack (0x60)**. ffmpeg decodes it. Expected to work with dvgrab raw and the DV path; T5 confirms. |
| DVCPRO50 | 50 Mb/s | **Not receivable**: libiec61883 drops its 960-byte packets (finding C), and dvgrab's DV code is 25 Mb/s only. It would need our own `raw1394_iso_recv` receiver (CIP parsing at about 8,000 packets/s). |
| DVCPRO HD | 100 Mb/s | Same as DVCPRO50, plus thin evidence of any Linux capture. |

**DVCPRO50/HD are removed from the roadmap.** If a deck turns up, a one-off probe (dump raw
iso packets with a small libraw1394 tool) would show what it sends. Only then would a
custom receiver be worth scoping. S400 bandwidth would be fine (400 Mb/s raw, about 80%
isochronous). VT6315 isochronous reliability at 50–100 Mb/s would be the next risk, with a
TI/LSI card as the fix.

## Phasing

| Version | Contents | Depends on |
|---|---|---|
| **0.3** | Supervisor refactor and tests (below). F1 data-first waiting with back-off. Kodi-playback restart on resume. F4 armed recording (data-triggered). F2 measurement plus winning levers. Settings restructure. | T1, T3 |
| **0.4** | dvgrab receiver (or helper-process fallback). True raw `.dv`. F3 clip splitting (DV, then HDV). Pre-roll. MKV tags. DVCAM/DVCPRO25 labelling. | T2, T5, T6 |
| **0.5** | `xbmc.service` conversion queue, H.264/H.265 1080p | T4 |
| **0.6** | 0.4 leftovers: pre-roll, `.srt`, recording-date-gap setting, DV format label | T2, T5 |
| **0.7** | Remote buttons drive the tape (AV/C), a folder per camera, counter delayed to the preview | T3 |

## Testing

- **Supervisor first (0.3)**: move the state machine out of `default.py` into
  `resources/lib/supervisor.py`, with no Kodi imports. Test it against a fake `Bus` and
  `Capture` that replay timelines (transport state + data on/off + format changes).
  Covers F1/F4 without hardware.
- Keep the no-Kodi test hooks (`firewire.py`, `capture.py __main__`). Add `firewire.py
  status` and `clips.py` (offline split of a raw `.dv`/`.m2t`).
- **Golden files**: 0.2.0 can't produce raw captures. At T2/T5, capture short raw DV and
  HDV clips **with dvgrab on the box**, with at least two scenes each, plus pause and FF
  segments. Keep them out of git, with checksums in `tests/README.md`.
- Every release: HDV + DV live view, pause/resume (latency doesn't grow), record across a
  scene change and a format change, camera mode, exit restores the refresh setting.

### 0.3 implementation notes (2026-12-03)

Built on the T1 results:
- **The capture process stays up while the tape is paused or stopped.** T1 showed an
  ffmpeg started while the tape was stopped picks up the picture when Play is pressed
  (12:33:55 → 12:34:04 in the T1 log). So F1's "keep the capture alive" holds after
  all: the capture is only killed when the camera says it's playing (or can't say) and
  nothing arrives for 8 s, or the format changes. When ffmpeg exits by itself on a
  stop, a new one is started at once and waits.
- Pause → Kodi playback stopped (black + label) → data resumes → playback restarted.
  That's the F2 main lever for pauses. The drift-restart waits for T3.
- Faults back off 0/10/30/60 s; after the first, at most one bus reset per 5 min.
- F4: Record arms when there's no footage; writes while data flows and the transport
  isn't paused/winding (setting "Wait for footage"); "When the tape pauses" close (new
  file on resume) or continue. Counter per clip or since Record was pressed.
  The per-clip counter counts footage written, not clock time, and a continued
  file shows the ring while paused (0.3.2, after hardware test 6.8).
- Settings: Live view / Recording / Advanced. Not yet: low-latency mode (after T3),
  HDV container choice, .srt (0.4).
- Tests: 29 supervisor tests including T1 timelines, mutation-checked.
- Recording also gained (0.2.2) `TimestampFixer`: closes PTS/PCR jumps (JVC 720p,
  dropouts) with one shared offset per jump, so A/V sync is kept.
- 0.3.3: `latency drift` logged every 10 s while live (Kodi's playback clock vs the
  wall clock since the picture appeared). Measurement only; the drift-restart lever
  waits for T3.

### 0.4 implementation notes (2026-12-04, built ahead of T2/T5/T6)

The user deferred all hardware tests to the end, so 0.4 is built from dvgrab 3.5's
source and checked offline. What the source says about dvgrab as our receiver (T6):
- `dvgrab -noavc -format hdv|raw [-guid HEX] -` writes every complete frame to stdout
  (HDV: raw TS; DV: DIF frames, including paused/trick-play frames). It drops a frame
  if stdout isn't writable within 20 ms, so the add-on reads it in its own thread.
- `-noavc` matters: without it dvgrab stops and rewinds the tape at start. It still
  discovers the camera and makes the CMP connection (when no `-guid`, via its AV/C
  scan; the connection is made whenever it knows the GUID).
- It doesn't exit when data stops (no AV/C: no end-of-tape check). So the capture
  survives pauses and stops, unlike ffmpeg. It re-makes the connection after a bus
  reset and exits if the channel changes.
- Stopped (SIGINT) before any data in HDV mode, it resets the bus itself. Harmless.
- DV/HDV is fixed at start, so a format switch still restarts it (as with ffmpeg).

Design as built:
- `tapemeta.py`: DV packs (SSYB/VAUX 0x13, 0x62/0x63; AAUX 0x51 REC ST and speed) and
  Sony A1 (bits 298-394 after the pointer field, MSB-first) to `Meta(timecode,
  recorded, new_recording, normal_speed)`.
- `clips.py`: `ClipSplitter` (scene flag rising edge; timecode jump > 1 s or backwards;
  optional date gap; nothing off-speed). `HdvDemux` does one pass per chunk: strips
  A0/A1 PIDs (Kodi and the MKV writer get video/audio only), finds GOP starts, and
  places each A1 packet in the stream. `HdvClipRecorder` holds one GOP (~0.5 s) so a
  flag seen anywhere in a GOP starts the file at that GOP; each file begins PAT+PMT+GOP.
  `DvClipRecorder` splits per frame and doesn't write off-speed frames.
- `capture.py`: `Capture` base (UDP, recording, stop) with `DvgrabCapture` (DV goes
  through a queue to an ffmpeg transcoder for Kodi) and `FfmpegCapture`. `Receivers`
  picks dvgrab if installed (setting Automatic/dvgrab/ffmpeg) and falls back to
  ffmpeg after two dvgrab sessions in a row that received nothing (exited, or given up on).
- Files are named from the clip's recording date; `.mkv` tags `DATE_RECORDED` and
  `TIMECODE`. The supervisor restarts the per-clip counter when the capture starts a
  new file.
- **Finding:** ffmpeg's dv muxer rewrites the DV packs: a real 0.2 `.dv` recording has
  timecode from 0 and a recording date of 2070-01-01. So with the ffmpeg receiver DV
  isn't split or date-named (`dv_meta_trusted = False`); `.dv` from dvgrab is the
  tape's own data.
- Checked on the box with real video: an HDV `.m2t` with A1 data added by
  `tools/fake_scenes.py` (scenes at GOPs 10 and 22) recorded through
  `DvgrabCapture` (`cat` as receiver) → 3 `.mkv` files named from the injected dates,
  4.4 + 5.8 + 6.9 s = the whole input, each starting on an I-frame, decoding with no
  errors, tags present.
- Tests: 69 (clips/tapemeta on synthetic frames and packets, capture with `cat` and a
  fake ffmpeg as subprocesses, receiver fallback, supervisor clip counter),
  mutation-checked.

Still to confirm on hardware (§7 of tests/HARDWARE-TESTS.md):
- T6: dvgrab receives on the VT6315 with `-noavc`, through pause/stop/bus reset.
- T2: the A1 offsets on the Sony, and **whether a scene's first A1 packet arrives
  before or after its first sequence header** (we attribute an A1 packet to the GOP it
  arrives in; if it comes just before, splits land one GOP early). JVC 720p: no A1
  expected, so timecode only from the GOP header (not parsed yet) and no splitting.
- T5 (DV): REC ST and dates on real DV tapes via dvgrab.
- Not yet: `.srt` sidecar, pre-roll, DVCAM/DVCPRO25 labels, a recording-date-gap
  setting (the splitter supports it; no setting yet). Done in 0.6.

### 0.5 implementation notes (2026-12-04, box offline while built)

As F5, with these decisions:
- **Queue**: the live script enqueues each finished recording (capture `on_closed` hook,
  only non-empty files) as one JSON file per job in the profile's `queue/`; atomic writes,
  no locking, survives restarts. Only recordings made while conversion is on are queued;
  nothing scans the folder.
- **Service** (`service.py`, `xbmc.service` start=login) ticks every 2 s through
  `convert.Worker`. Busy = `Player.isPlayingVideo()` or the home-window property
  `firewire_live.active` (set by default.py for the whole session, including the
  waiting phase). Busy → the running ffmpeg is SIGSTOPped (keeps its progress), nothing
  new starts, no notifications. Kodi exit → the encoder is killed, the partial file
  removed, the job stays queued (restarts from 0 next time).
- **Plan** (`convert.plan`, from ffprobe): bwdif send_field with explicit parity (DV bff,
  MPEG-2 tff unless tagged bottom-first), deint=all; 720p/progressive untouched; DAR from
  ffprobe (DV aspect flag), else SAR×size; 1080 → scale to DAR×1080, pad to 1920; source
  → square pixels at source height. x264 `high` / x265 `hvc1`, CRF 18/20/23 and 20/22/25,
  presets veryfast/medium/slow; AAC 192k stereo from the first audio stream (DV 4-ch:
  ch 1-2); `-map_metadata 0` + `use_metadata_tags` + creation_time from DATE_RECORDED or
  the file name; faststart.
- **Verify**: output duration within 0.25 s of the source (F5 said 1 frame; container
  durations differ by tens of ms with AAC priming, and a truncated output is off by far
  more; tune after real runs). Then rename `.converting.mp4` → `.mp4`; delete the source
  only with the setting on. Failed jobs move to `queue/failed`.
- Software only. VAAPI waits for T4b (driver install); the encoder choice is one place
  in `CODECS`.
- Tests: 95 in all (plans for HDV/DV 4:3/16:9/NTSC/720p/source size, queue, Conversion
  with fake ffmpeg/ffprobe subprocesses incl. pause/resume/cancel and verification,
  Worker), mutation-checked.


Checked on the box (2026-12-05, 20 s clips of real recordings, speed *Faster*):
- HDV `.mkv` (1440×1080 TFF) → 1920×1080 progressive 50 fps; idet: source 200/200 TFF,
  output 400/400 progressive; no combing in frame grabs. H.264 25 s (11 Mb/s),
  H.265 44 s (2.9 Mb/s) for 20 s of tape, so about 1.25× and 2.2× real time.
- DV `.dv` (PAL 4:3) → pillarboxed 1920×1080 50p, geometry correct, 17 s (17.9 Mb/s:
  upscaled DV noise is expensive; *Balanced* or *Smaller files* shrink it).
- Durations within 0.03 s of the source, so the 0.25 s tolerance holds. Video starts
  0.12 s after audio, as in the source (sync kept). `creation_time` set.
- Found: DV outputs had a `tmcd` track from ffmpeg's made-up DV timecode. Fixed in
  0.6.1 (`-write_tmcd 0`).
- 0.6 `.srt` on real HDV (fake_scenes A1 data, `cat` as receiver): two files split at
  the injected scene, each cue ending within 0.07 s of the file's duration.

### 0.6 implementation notes (2026-12-04, box offline while built)

The 0.4 leftovers:
- **Pre-roll** (setting Off / 2 s / 5 s, default 2 s): while not recording, `Capture`
  keeps the last N seconds of what it would record (HDV demux chunks, DV frames). On ●
  the recorder replays them between `begin_preroll()` and `end_preroll()`. While held
  nothing is written or counted, and a clip start inside the pre-roll throws away what
  came before it, so there's no stub file of the previous scene. Only entries newer than
  N seconds are used, and the supervisor calls `forget_preroll()` on every tick that
  isn't footage (paused, winding, no data), so nothing from a pause, including a DV
  camera's paused still frames, which the ffmpeg receiver can't tell apart. The HDV
  recorder starts at the first GOP in the pre-roll as usual. The on-screen counter
  still starts at 0.
- **`.srt`** (setting, default off): `SrtWriter` writes a cue each time the recording
  date/time (to the second) changes, text like `14 Jun 2007  10:15:03`. Position in the
  file: DV by frame count (25 or 30000/1001 fps); HDV by each GOP's PTS, a jump counting
  as one usual GOP (as `TimestampFixer` closes it). Same stem as the recording, so Kodi
  also uses it for the converted `.mp4`. No file without dates (ffmpeg DV, JVC).
- **Recording-date gap**: setting Off / 1 min / 5 min / 15 min / 1 h, passed to
  `ClipSplitter(date_gap_s)` (unchanged since 0.4). Shown only when splitting is on.
- **DV format label**: `tapemeta.dv_format()`: APT 0 = "DV/DVCAM", else "DVCPRO", plus
  PAL/NTSC from DSF. Logged once per capture (dvgrab only: ffmpeg rewrites the header).
  Nothing on screen.
- Tests: 112 (17 new, plus a supervisor check), mutation-checked.
- To check on hardware (§9 of tests/HARDWARE-TESTS.md): pre-roll on a late press, `.srt`
  timing against the picture over a long HDV clip, DVCPRO label if a deck turns up.
## Not in scope

- Controlling the camera from the Kodi remote (play/stop/rewind over AV/C). Possible
  later; it would enable "capture whole tape".
- Syncing recordings off the box.
- DVCPRO50/HD (see F6).

## Review log

Devil's-advocate review (separate agent, primary sources) on the first draft. Changes made:

| Finding | Change |
|---|---|
| libiec61883 drops non-488-byte DV packets: DVCPRO50/HD can't be received (independently re-verified in `src/dv.c`) | F6: removed from the roadmap; probe only |
| Transport state isn't "data flowing" (camera mode, DV still frames while paused) | F1/F4: data-first; transport only labels and suppresses recovery |
| dvgrab autosplit uses REC ST / HDV scene_start, not rec-time gaps | F3: rule order changed; normal-speed gate |
| HDV AUX-V uses fixed bit offsets, not DV-style packs | F3/T2: dvgrab layout as the reference |
| In-process ctypes receiver risks Kodi crashes, GIL load, unmanaged CMP after a kill | Architecture: out-of-process; dvgrab preferred, ctypes helper fallback |
| Kodi already treats `udp://` as realtime and never catches up after a stall (independently re-verified in Kodi Omega source) | F2: dropped the ListItem lever; restart playback after stall/resume as the main lever |
| Camera encoder delay not counted | F2: scope is camera monitoring; split measurement |
| Script add-on can't host a background queue | F5: `xbmc.service` extension, paused during live view |
| Smaller points: audio re-packed / ch 3–4 lost; DVCAM not detectable; DVCPRO via VAUX STYPE; bwdif parity; settings overlap; WIND vs PLAY-cue; start-of-scene lost with 1 s polling | Folded into A, F4, F5, F6 |
| Missing: testable supervisor, source of golden files, strip AUX for Kodi, dvgrab `-noavc` CMP check, rec date in MKV | Added to Testing, architecture, T6, F3 |

### 0.7 implementation notes (2026-12-05)

From the first DV session (Panasonic AG-DVX100B, NTSC, via dvgrab): scene splitting,
dates and pre-roll worked. Asked for next: tape control from the remote, a folder per
camera, and a counter that matches the delayed picture (about 3 s behind).

- **Tape control**: `Bus.command(node, name)` sends AV/C VCR CONTROL commands: PLAY
  (0xC3) forward 0x75 / forward pause 0x7D / fastest forward 0x3F (cue) / fastest reverse
  0x4F (review); WIND (0xC4) stop 0x60 / fast forward 0x75 / rewind 0x65. Accepted =
  response ACCEPTED or INTERIM. Kodi actions: Play 79, Pause 12, PlayPause 229, Stop 13,
  FastForward 77, Rewind 78. Stop stops a tape that's playing, paused or winding, and
  exits otherwise (stopped, camera mode, no tape, state unknown); Back exits. FF/REW cue or
  review when the tape is in a PLAY state (incl. cue/review), else wind (as libavc1394's
  `avc1394_vcr_forward`). Pause from a wind pauses (still picture).
- **Stale state**: the DVX100B reported PLAY for ~7 s after its tape stopped; the
  supervisor took the missing data for a stall and restarted the capture. Now an
  accepted command sets the expected state, and for 10 s a report of the *previous*
  state is ignored as stale. Any other report is believed at once.
- **Camera folders** (setting, off): `vendor_name model_name` from
  `/sys/bus/firewire/devices/fw*/` matched by GUID (model from the unit directory if not
  on the device); fallback `Camera <GUID>`. Made filesystem-safe.
- **Counter delay** (setting Automatic / Off / 1-5 s): the displayed value is the counter
  as it was `delay` seconds ago (a short history), so a scene's reset reaches the screen
  with its picture. Not delayed while there's no picture (paused, waiting). A recording's
  first seconds show 0 until its footage is on screen. Automatic latency = (now − when Kodi
  started receiving) − Kodi's play position; "started receiving" comes from the loopback
  UDP socket, now connected, whose sends fail (ECONNREFUSED) while nothing listens. Logged
  with the drift line. DV's transcoder delay isn't included (send time, not capture time),
  so DV may read a little low: set it by hand if the reset is early.
- Also: DV decoder dropout warnings ("Concealing bitstream errors") counted, not logged;
  capture closes its process pipes on stop.
- Not yet known: whether Kodi passes Stop/Pause to its own player as well as to the
  add-on's window (it would stop or freeze playback). §10 checks.

### 0.7.1 fixes (2026-12-06, first HDV test of 0.7 on the Sony HVR-A1E)

- **HDV scenes not split, files named by the clock**: no A1 data was read at all.
  `sony_a1_meta` only accepted A1 packets with payload_unit_start set and then skipped a
  pointer field. dvgrab (`HDVPacket::pointer_field`) skips the pointer field only when
  PUSI is set and otherwise reads from the payload start. `tools/fake_scenes.py` built
  packets with PUSI and a pointer field, so the 0.4 box check passed. Now read like dvgrab.
  That alone didn't fix it: see 0.7.2.
- **Stop while recording exited and left dvgrab, the MKV writer and the record
  indicator running**: Kodi acts on Stop (and Pause, FF/REW) itself as well as passing
  it to the add-on's window (`Window::OnAction` returns the base window's result, so the
  key falls through to the app). Kodi stopped its playback, which read as the user
  leaving; the live phase then restarted playback into the stopping tape, and on exit
  Kodi's `Player.stop()` blocked for good, before the capture was stopped. Now:
  - Kodi stopping playback within 2 s of a tape button isn't an exit.
  - After a tape button the add-on stops Kodi's playback itself and starts it afresh
    when the tape sends again (clears any pause or speed change Kodi made).
  - Kodi ending playback no longer restarts it at once: the add-on waits for data, and
    data from a tape that halted under 2.5 s ago isn't shown (its last packets), only
    data that keeps coming (a paused DV camera's stills).
  - On exit, recording and capture stop before Kodi is asked to stop, and that request
    runs in a thread with a 5 s limit.

### 0.7.2 (2026-12-06): A1 as the HVR-A1E really sends it (T2 answered for Sony)

Raw `dvgrab -noavc -format hdv -` capture, 20 s, tape driven with `firewire.py cmd`:
- PMT: 0x02 video 0x810, 0x03 audio 0x814, 0xA0 0x815, 0xA1 0x811. PAT/PMT PID 0x81.
- A1: one packet per GOP (169 in 20 s), **AFC 3** (62-byte adaptation field of stuffing),
  PUSI set, payload a **PES packet** `00 00 01 BF` (private stream 2), no pointer field.
  The fields count from the payload start (bit 0 = the first `00`). dvgrab lands on the
  same byte only by accident: it treats the adaptation length as a pointer field, then
  reads the PES's first byte (0) as the adaptation length.
- Fix: skip a pointer field only for PUSI packets that don't start with a PES start code.
  Golden test with a real packet (`REAL_A1`); `fake_scenes.py` now builds the real layout.
- Result: all 169 A1 packets give timecode + recording date (tape shot 2026-12-03); two
  scene starts. Through `DvgrabCapture` (`cat`): three `.mkv` named
  `2026-12-03_115845/115914/115934`, each starting on an I-frame, tags and `.srt` right.
  **Frame grabs either side of both cuts show the scene change exactly at the cut**: the
  scene flag arrives in the GOP of the new scene's first picture. JVC: still unknown.


### 0.7.3 (2026-12-06): counter reset ~0.5 s after the cut on screen (HDV)

The HDV recorder holds a GOP until the next one starts, so a split is decided ~0.48 s
after the new scene's data arrived, and the supervisor restarted the clip counter from
then; the display delay was added on top. Now the recorder notes when each GOP started
arriving (`clip_since`, time.monotonic), the supervisor counts the clip from there and
rewrites the counter history from that moment, so the delayed counter resets with the
picture. DV splits per frame, so it was already on time. A reported start more than 3 s
back is ignored. If a small offset remains, it's the latency estimate (Kodi's position 0
is its first decoded picture, slightly after it started receiving): set the delay by hand.

### 0.7.4 (2026-12-06): Kodi froze when an HDV tape ran into DVCAM

kodi.log showed a deadlock inside Kodi: the add-on stopped playback 1.2 s after play(),
just as Kodi had probed the new HDV stream. Kodi's main thread waited in CloseFile for
the player thread, which was waiting for the main thread to switch the display to
1080/50 Hz (the previous DV tape was NTSC, 60 Hz). Nothing the add-on does afterwards
can recover that, so it must not stop Kodi in that window.

- Every Kodi stop goes through `stop_kodi()`. If Kodi is playing but has no picture yet,
  and it was fed data within `OPEN_SETTLE_S` (3 s), wait (up to `OPEN_GRACE_S`, 10 s) for
  the picture, then stop. Without recent data Kodi is blocked reading, and a stop is safe,
  so a tape paused before the picture appears still stops Kodi at once.
- At exit, the capture is stopped first (as before), with its last data time passed on.
- `Player.stop_quietly()` in default.py runs in a thread, joined for at most 6 s, so even
  a Kodi that hangs can't keep the add-on from closing the recording and the overlay.
- Tests: `FreezingKodi` fake, which logs `kodi.frozen` if stopped between probing and the
  picture: a format switch, a pause and an exit 1.2 s after play().
- Setting: "Adjust display refresh rate" should be Always (an earlier hung session had
  left it at On start).

### 0.7.5 (2026-12-07): froze again, HDV -> DV just after Kodi began opening HDV

kodi.old.log (22:37): OpenFile 40.04; the tape went back to DV at 41.06 and HDV data
stopped; 0.7.4's rule (stop once no data for 3 s, taking Kodi to be blocked reading) let
the stop through at 43.83; Kodi was still probing its buffer and switched to 50 Hz at
43.89 on the player thread: the same deadlock. Kodi probes HDV for ~3.8 s.

- `stop_kodi()` now waits for the picture whatever the data does, up to `OPEN_GRACE_S`.
- A second DV/HDV switch within `FLAP_WINDOW_S` (20 s) ends the session: log
  "giving up", notification "Tape keeps changing format (DV/HDV): stopped". Each switch
  restarts Kodi and the recording; a tape with DV recorded over HDV isn't worth following.
- `FreezingKodi` now probes from its buffer (PROBE_S 3.8 s after its first data); its
  test for this case fails with the 0.7.4 rule.
- Logs moved to /var/tmp (kept across the reboot a frozen Kodi needs); the previous
  session's log is kept as firewire-live.old.log.
- Not covered: Kodi also acts on the remote's Stop itself. Pressed while Kodi is opening,
  Kodi's own stop can deadlock it in the same way, and the add-on can't prevent that.
  Turning "Adjust display refresh rate" off for the session would remove the switch
  altogether, at the cost of a juddery preview when the format's rate differs from the GUI's.

### 0.7.6 (2026-12-07): froze on exit after giving up; refresh switching off for the session

kodi.log 14:07: the HDV capture fed Kodi ~1 s (OpenFile 24.34), the tape went back to
DV, the add-on gave up (25.39), restored the refresh setting (25.64), stopped the capture
and waited 10 s for a picture. Kodi was still probing, with nothing more to read. The stop
at 35.39 aborted the probe; the player thread went on to open the stream, switched to
50 Hz (35.48) and waited for the main thread, which was in CloseFile: frozen.

So a stop at any point while Kodi is opening can freeze it, and waiting can't always help
(no more data may come). Kodi 21 source (VideoPlayer.cpp OpenVideoStream,
RenderManager.cpp) does the switch only if `videoplayer.adjustrefreshrate` isn't Off.

- The session now sets the setting to Off (was On start); the preview plays at the GUI's
  rate. This also covers Kodi's own Stop button, which the add-on can't intercept.
- The setting is restored after the last Kodi stop, not before.
- `stop_kodi()` still waits for the picture (in case the setting couldn't be changed).
- Fakes: `World.switching` (set by the fake Refresh); `FreezingKodi` freezes when stopped
  while opening with switching on.

### 0.7.7 (2026-12-07): Stop while the picture was starting exited

0.7.6 on the box, 14:18:53: tape play, data at 52.05, Kodi OpenFile at 52.25, Stop at
53.39. While Kodi opens a stream its window has the remote, so the button went to Kodi
alone (CloseFile on Kodi's main thread; no action reached the add-on). The add-on took
an unexpected Kodi stop as the user leaving and exited, without logging why. (Kodi didn't
freeze: refresh switching was off.)

- An unexpected Kodi stop (no tape button in the last 2 s) is now taken as the Stop
  button: stop the tape if it's moving, exit if it's stopped. Logged "Kodi stopped
  playback (Stop button): treating it as Stop". If the add-on then hears the same Stop
  within 2 s, it's dropped ("already acted on").
- Back logs "Back pressed: exit"; every exit now has a reason in the log.
- `stop_kodi()` no longer waits for the picture when refresh switching is confirmed off
  (`RefreshRateLock.off`, read back after setting it): a give-up exit takes ~0 s, not 10.
  The wait remains for when the setting didn't take.
- Tests: the freeze scenarios run with switching off and with it stuck on;
  `check_stop_while_recording` now asserts the first Stop didn't exit (a mutant that
  counted Kodi's reaction as a second Stop exited early and passed).
- For 0.8: confirm dialog before exiting (user request).

### 0.7.8 (2026-12-07): stop the tape when giving up

0.7.7 confirmed on the box (Stop while the picture starts; give-up exit with recording
armed). User request: when the add-on gives up on a tape that keeps changing format, stop
the tape too, so it doesn't play on unattended. `stop_tape()` sends AV/C stop if the tape
is moving; other exits (Back, Stop) are unchanged.
