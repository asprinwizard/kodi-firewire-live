"""TimestampFixer: jumps in tape timestamps are closed without breaking A/V sync."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "script.firewire.live", "resources", "lib"))
from capture import TS_PACKET, PTS_WRAP, REJOIN, TimestampFixer, _read_ts, _write_ts  # noqa: E402

VIDEO, AUDIO = 0x100, 0x101
S = 90000  # ticks per second


def pes_packet(pid, pts, dts=None, pcr=None):
    """One TS packet starting a PES, optionally with a PCR in an adaptation field."""
    hdr = bytearray([0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10])
    if pcr is not None:
        hdr[3] = 0x30
        af = bytearray([7, 0x10, 0, 0, 0, 0, 0x7E, 0])
        b = pcr % PTS_WRAP
        af[2:7] = bytes([(b >> 25) & 0xFF, (b >> 17) & 0xFF, (b >> 9) & 0xFF, (b >> 1) & 0xFF,
                         ((b & 1) << 7) | 0x7E])
        hdr += af
    sid = 0xE0 if pid == VIDEO else 0xC0
    flags = 0xC0 if dts is not None else 0x80
    pes = bytearray([0, 0, 1, sid, 0, 0, 0x80, flags, 10 if dts is not None else 5])
    pes += bytes(5)
    if dts is not None:
        pes += bytes(5)
    _write_ts(pes, 9, pts)
    pes[9] = (pes[9] & 0x0F) | (0x30 if dts is not None else 0x20)
    if dts is not None:
        _write_ts(pes, 14, dts)
        pes[14] = (pes[14] & 0x0F) | 0x10
    pkt = hdr + pes
    return bytes(pkt + b"\xff" * (TS_PACKET - len(pkt)))


def read(pkt):
    """(pid, pts, dts or None, pcr or None) from a packet made by pes_packet."""
    pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
    p, pcr = 4, None
    if pkt[3] & 0x20:
        b = pkt[6:11]
        pcr = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
        p += 1 + pkt[4]
    pts = _read_ts(pkt[p + 9:p + 14])
    dts = _read_ts(pkt[p + 14:p + 19]) if pkt[p + 7] >> 6 == 3 else None
    return pid, pts, dts, pcr


def run(packets, chunk=7):
    f = TimestampFixer()
    data = b"".join(packets)
    out = b"".join(f.process(data[i:i + chunk * TS_PACKET])
                   for i in range(0, len(data), chunk * TS_PACKET))
    return f, [read(out[i:i + TS_PACKET]) for i in range(0, len(out), TS_PACKET)]


def stream(seconds_before, jump, seconds_after, start=S):
    """Video at 25 fps (I/P frames with DTS, every frame a PCR) and audio every
    24 ms, interleaved by time, with the camera's clock jumping by `jump`."""
    events = []
    for t in range(0, int((seconds_before + seconds_after) * S), 3600):
        base = start + t + (jump if t >= seconds_before * S else 0)
        events.append((t, pes_packet(VIDEO, base + 7200, base, pcr=base - 9000)))
    for t in range(0, int((seconds_before + seconds_after) * S), 2160):
        base = start + t + (jump if t >= seconds_before * S + 1000 else 0)
        events.append((t + 1, pes_packet(AUDIO, base)))
    return [p for _, p in sorted(events, key=lambda e: e[0])]


class TimestampFixerTest(unittest.TestCase):
    def check_continuous(self, out):
        for pid in (VIDEO, AUDIO):
            ts = [dts if dts is not None else pts for p, pts, dts, _ in out if p == pid]
            gaps = [b - a for a, b in zip(ts, ts[1:])]
            self.assertTrue(all(0 < g <= REJOIN + 3600 for g in gaps), (hex(pid), max(gaps), min(gaps)))

    def test_no_jump_is_untouched(self):
        pkts = stream(2, 0, 2)
        f, out = run(pkts)
        self.assertEqual(f.jumps, 0)
        self.assertEqual(out, [read(p) for p in pkts])

    def test_forward_jump_closed_same_for_all_streams(self):
        f, out = run(stream(2, 7 * S, 2))
        self.assertEqual(f.jumps, 1)
        self.check_continuous(out)
        self.assertEqual(f.offset[VIDEO], f.offset[AUDIO])
        self.assertEqual(f.offset[VIDEO], f.offset[("pcr", VIDEO)])

    def test_backward_jump_closed(self):
        f, out = run(stream(2, -30 * S, 2))
        self.assertEqual(f.jumps, 1)
        self.check_continuous(out)

    def test_pts_wraparound_is_not_a_jump(self):
        f, out = run(stream(2, 0, 2, start=PTS_WRAP - S))
        self.assertEqual(f.jumps, 0)

    def test_frame_before_jump_with_new_display_time(self):
        pkts = stream(1, 0, 0)
        last_dts = [read(p)[2] for p in pkts if read(p)[0] == VIDEO][-1]
        bridge = pes_packet(VIDEO, last_dts + 3600 + 7 * S, last_dts + 3600)
        f, out = run(pkts + [bridge])
        _, pts, dts, _ = out[-1]
        self.assertEqual(pts - dts, 7200)   # usual reorder delay, not 7 s

    def test_split_across_chunks(self):
        pkts = stream(2, 5 * S, 2)
        _, a = run(pkts, chunk=1)
        _, b = run(pkts, chunk=50)
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
