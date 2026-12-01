# FireWire Live for Kodi

A Kodi add-on that plays a FireWire (IEEE 1394 / i.LINK) HDV or DV camcorder full screen.
Plug an old HDV camera into a Kodi box's FireWire card, and the box's HDMI output carries
the camera picture and sound. That makes the Kodi box a FireWire-to-HDMI converter for
cameras that have no HDMI, e.g. to feed an HDMI capture device.

```
HDV camera ──FireWire──▶ ffmpeg (iec61883) ──MPEG-TS over local UDP──▶ Kodi player ──HDMI──▶ TV / capture
```

HDV is stream-copied (no re-encode, no quality loss, almost no CPU). DV is converted to
MPEG-2 on the fly. See [SPEC.md](SPEC.md) for the design.

## Requirements

- Linux with the kernel FireWire stack (`firewire_ohci`), so `/dev/fw*` exists
- A FireWire card. Tested on a VIA VT6315; TI/LSI chipsets are the safest choice.
- Kodi 21 (Omega) or later
- `ffmpeg` built with `--enable-libiec61883`. Check with `ffmpeg -devices | grep iec61883`.
  Debian 13's packaged ffmpeg has it.

## Install

### 1. Allow FireWire access (once, needs root)

By default `/dev/fw*` is root-only. This rule gives the `video` group access:

```sh
sudo cp udev/65-firewire-video.rules /etc/udev/rules.d/
sudo udevadm control --reload && sudo udevadm trigger -s firewire
```

The user Kodi runs as must be in the `video` group (`id kodi`). With a camera connected,
`ls -l /dev/fw*` should show `crw-rw---- root video` for every node.

### 2. Install the add-on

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
  enabling there the first time.

## Use

1. Connect the camera and power it on.
2. Put it in **play (VCR) mode**. Some models also send live video over FireWire in
   camera mode.
3. Set the camera's **i.LINK output to HDV**. Many HDV cameras have an "i.LINK conv" or
   "HDV→DV" menu setting.
4. Open **FireWire Live** from *Add-ons* (Video or Program add-ons), or run
   `kodi-send --action="RunAddon(script.firewire.live)"`.
5. The picture appears full screen after 1–3 seconds of buffering. Press **Stop** to end;
   this also stops ffmpeg.

Kodi tips for clean capture:
- Turn on *Settings → Player → Videos → Adjust display refresh rate* so PAL HDV
  plays out at 50/25 Hz.
- 1080i HDV is deinterlaced by Kodi; check *Deinterlace* in the video OSD settings.
- Don't touch the remote during a take, so no OSD appears on the output.

## Settings

| Setting | Default | Notes |
|---|---|---|
| Stream mode | Auto | Auto tries HDV stream copy, then falls back to DV transcode. You can also force HDV (copy) or DV (transcode to MPEG-2). |
| Loopback UDP port | 12345 | Local port between ffmpeg and Kodi |
| ffmpeg path | `/usr/bin/ffmpeg` | |
| Camera GUID | blank | Blank uses the first camera found. Set it if several are daisy-chained. |

## Troubleshooting

| Message | Fix |
|---|---|
| No FireWire controller found | FireWire card or driver missing. Check `lspci \| grep -i firewire` and `lsmod \| grep firewire`. |
| No camera detected | Only the card's own node (`/dev/fw0`) exists. Check the cable and camera power, and put the camera in play mode. |
| No permission on /dev/fw… | Install the udev rule (step 1) and check the Kodi user is in `video`. |
| ffmpeg not found | Install ffmpeg, or set *ffmpeg path* in the add-on settings. |
| Camera stream failed to start / No video from camera | The camera isn't sending video. Check play mode and the i.LINK HDV setting. ffmpeg's errors are in the Kodi debug log (`~kodi/.kodi/temp/kodi.log`). |

To test outside the add-on, with the camera playing:

```sh
ffmpeg -f iec61883 -i auto -c copy -f mpegts udp://127.0.0.1:12345
# in another shell:
kodi-send --action="PlayMedia(udp://@127.0.0.1:12345)"
```

## Development

- `script.firewire.live/`: the add-on (`default.py`, `addon.xml`, settings, strings, icon)
- `build.sh`: packages `dist/script.firewire.live-<version>.zip`
- `tools/make_icon.py`: draws `resources/icon.png` with Pillow
  (`python3 tools/make_icon.py script.firewire.live/resources/icon.png`)
- `udev/65-firewire-video.rules`: device permissions

Bump `version` in `addon.xml` for every release so Kodi picks up the change.

## Licence

[MIT](LICENSE)
