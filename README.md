# kodi-firewire-live

A Kodi add-on that plays a FireWire (IEEE 1394 / i.LINK) HDV or DV camcorder full screen.
Use it to get HDMI out of old HDV cameras that don't have HDMI.

See [SPEC.md](SPEC.md) for the design.

## Install

1. Allow FireWire access (once, as root):
   ```sh
   sudo cp udev/65-firewire-video.rules /etc/udev/rules.d/
   sudo udevadm control --reload && sudo udevadm trigger -s firewire
   ```
   The Kodi user must be in the `video` group.
2. Build the zip: `./build.sh` → `dist/script.firewire.live-<version>.zip`
3. In Kodi: *Add-ons → Install from zip file*, then pick the zip.

## Use

Connect the camera, set it to play (or camera mode, if it supports live i.LINK out),
set i.LINK output to HDV, then open *Add-ons → FireWire Live*. Press Stop to end.

## Manual test (no add-on)

```sh
ffmpeg -f iec61883 -i auto -c copy -f mpegts udp://127.0.0.1:12345
# then in Kodi play: udp://@127.0.0.1:12345
```
