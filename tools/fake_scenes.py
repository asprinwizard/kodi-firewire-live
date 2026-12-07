"""Make a test HDV stream with scene metadata from a recording that has none.

Adds Sony's private streams to an HDV .m2t (as dvgrab would deliver it from a
Sony/Canon camera): the PMT gets A0/A1 entries, and an A1 packet with timecode
and recording date follows each GOP start. Scenes start at the given GOP
numbers, each with its own recording date.

  python3 fake_scenes.py IN.m2t OUT.m2t GOP [GOP ...]

The A1 packet is built like a real Sony HVR-A1E one (checked against a raw
capture, tests/test_clips.py REAL_A1), but the bit layout is tapemeta.py's own,
so this checks the plumbing (stripping, GOP cuts, files, names, tags).
"""
import datetime
import sys

A0_PID, A1_PID = 0x1F0, 0x1F1


def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def bcd(n):
    return (n // 10) << 4 | n % 10


def set_bits(buf, off, n, value):
    for i in range(n):
        bit = (value >> (n - 1 - i)) & 1
        byte, shift = (off + i) // 8, 7 - (off + i) % 8
        buf[byte] = (buf[byte] & ~(1 << shift)) | (bit << shift)


def a1_packet(cc, tc, recorded, scene):
    """As the Sony HVR-A1E sends it: an adaptation field (62 bytes of stuffing),
    then a PES packet (00 00 01 BF) whose first byte is bit 0 of the layout."""
    d = bytearray(b"\xff" * 121)
    d[0:4] = b"\x00\x00\x01\xbf"
    h, m, s, f = tc
    for off, n, v in ((322, 6, h), (313, 7, m), (305, 7, s), (298, 6, f),
                      (352, 8, recorded.year - 2000), (347, 5, recorded.month),
                      (338, 6, recorded.day), (386, 6, recorded.hour),
                      (377, 7, recorded.minute), (369, 7, recorded.second)):
        set_bits(d, off, n, bcd(v))
    set_bits(d, 394, 1, 0 if scene else 1)
    adaptation = bytes([62, 0x00]) + b"\xff" * 61
    return bytes([0x47, 0x40 | A1_PID >> 8, A1_PID & 0xFF, 0x30 | cc]) + adaptation + bytes(d)


def patch_pmt(pkt):
    """Add A0/A1 entries to a PMT that starts (and ends) in this packet."""
    p = 4 + (1 + pkt[4] if pkt[3] & 0x20 else 0)
    p += 1 + pkt[p]                               # pointer field
    length = ((pkt[p + 1] & 0x0F) << 8) | pkt[p + 2]
    body = pkt[p:p + 3 + length - 4]              # without CRC
    extra = bytes([0xA0, 0xE0 | A0_PID >> 8, A0_PID & 0xFF, 0xF0, 0,
                   0xA1, 0xE0 | A1_PID >> 8, A1_PID & 0xFF, 0xF0, 0])
    body = bytearray(body + extra)
    new_len = length + len(extra)
    body[1] = (body[1] & 0xF0) | (new_len >> 8)
    body[2] = new_len & 0xFF
    sec = bytes(body) + crc32_mpeg(body).to_bytes(4, "big")
    out = pkt[:p] + sec
    return out + b"\xff" * (188 - len(out))


def main(src, dst, scene_gops):
    data = open(src, "rb").read()
    pmt_pid = video_pid = None
    gop = 0
    cc = 0
    base = datetime.datetime(2007, 6, 14, 10, 0, 0)
    recorded = base
    frame = 0
    out = bytearray()
    for off in range(0, len(data) - 187, 188):
        pkt = data[off:off + 188]
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        start = pkt[1] & 0x40
        if pid == 0 and start and pmt_pid is None:
            p = 5 + pkt[4]
            pmt_pid = ((pkt[p + 10] & 0x1F) << 8) | pkt[p + 11]
        elif pid == pmt_pid and start:
            p = 5 + pkt[4]
            info = ((pkt[p + 10] & 0x0F) << 8) | pkt[p + 11]
            video_pid = ((pkt[p + 12 + info + 1] & 0x1F) << 8) | pkt[p + 12 + info + 2]
            pkt = patch_pmt(pkt)
        out += pkt
        if pid == video_pid and start and b"\x00\x00\x01\xb3" in pkt:
            gop += 1
            scene = gop in scene_gops
            if scene:
                recorded = base + datetime.timedelta(hours=scene_gops.index(gop) + 1)
            frame += 12
            tc = (0, frame // 1500, frame // 25 % 60, frame % 25)
            out += a1_packet(cc, tc, recorded, scene)
            cc = (cc + 1) % 16
            out += bytes([0x47, A0_PID >> 8, A0_PID & 0xFF, 0x10]) + b"\xa0" * 184
    open(dst, "wb").write(out)
    print(f"{gop} GOPs, scenes at {scene_gops}, PMT PID {pmt_pid}, video PID {video_pid}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], [int(g) for g in sys.argv[3:]])
