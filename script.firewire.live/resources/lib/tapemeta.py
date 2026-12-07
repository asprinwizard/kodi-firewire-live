"""Per-frame tape metadata from raw DV frames and HDV transport streams.

What it finds, per frame:
- timecode (tape position), as (h, m, s, f)
- recording date/time (when the camera recorded it), as a datetime
- new_recording: the camera marked this as the start of a recording (a scene)
- normal_speed: the tape is playing at 1x (DV only; HDV sends nothing otherwise)

Layouts follow dvgrab 3.5 (dvframe.cc, iec13818-1.cc). The DV packs are from
IEC 61834. The HDV ones are Sony's private stream (type 0xA1), which Sony and
Canon HDV cameras send. JVC 720p is unknown. SPEC-0.3 T2 checks these against
real tapes.

No Kodi imports.
"""
import datetime
from collections import namedtuple

Meta = namedtuple("Meta", "timecode recorded new_recording normal_speed")

TS_PACKET = 188
STREAM_SONY_A0 = 0xA0
STREAM_SONY_A1 = 0xA1

DIF_BLOCK = 80
BLOCKS_PER_SEQ = 150


def _bcd(v):
    return (v >> 4) * 10 + (v & 0x0F)


def _valid_bcd(v):
    return (v >> 4) <= 9 and (v & 0x0F) <= 9


def _timecode(h, m, s, f):
    if h > 23 or m > 59 or s > 59 or f > 29:
        return None
    return (h, m, s, f)


def _datetime(year, month, day, hour, minute, second):
    try:
        return datetime.datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


# --- DV -------------------------------------------------------------------

def dv_frame_size(header):
    """DIF header block byte 3, bit 7 (DSF): 1 = 625/50 (PAL), 0 = 525/60."""
    return 144000 if header[3] & 0x80 else 120000


def dv_format(frame):
    """What the DIF header says the tape is. APT (byte 4, bits 0-2) is 0 for
    consumer DV (IEC 61834) and 1 for DVCPRO (SMPTE 314M, 25 Mb/s). DVCAM is
    recorded exactly like DV, so it can't be told apart and shows as DV."""
    system = "PAL" if frame[3] & 0x80 else "NTSC"
    kind = "DV/DVCAM" if frame[4] & 0x07 == 0 else "DVCPRO"
    return f"{kind} {system}"


def _dv_packs(frame, first_block, blocks, per_block, stride, skip):
    """Yields 5-byte packs (id first) from the given DIF blocks of each sequence."""
    seqs = 12 if len(frame) >= 144000 else 10
    for seq in range(seqs):
        base = seq * BLOCKS_PER_SEQ * DIF_BLOCK
        for b in blocks:
            blk = base + (first_block + b) * DIF_BLOCK + 3
            for k in range(per_block):
                at = blk + k * stride + skip
                if at + 5 <= len(frame):
                    yield frame[at:at + 5]


def _find(packs, pack_id):
    for p in packs:
        if p[0] == pack_id:
            return p
    return None


def _ssyb(frame, pack_id):
    # 2 subcode blocks (1, 2), 6 packs each: 3-byte ID + 5-byte pack
    return _find(_dv_packs(frame, 1, (0, 1), 6, 8, 3), pack_id)


def _vaux(frame, pack_id):
    # 3 VAUX blocks (3, 4, 5), 15 packs of 5 bytes each
    return _find(_dv_packs(frame, 3, (0, 1, 2), 15, 5, 0), pack_id)


def _aaux(frame, pack_id):
    # 9 audio blocks (6, 22, 38, ...), one pack each at the start
    return _find(_dv_packs(frame, 6, range(0, 9 * 16, 16), 1, 0, 0), pack_id)


def dv_meta(frame):
    """Meta for one whole raw DV frame (120000 or 144000 bytes)."""
    tc = None
    p = _ssyb(frame, 0x13)
    if p and all(_valid_bcd(v & m) for v, m in zip(p[1:], (0x3F, 0x7F, 0x7F, 0x3F))):
        tc = _timecode(_bcd(p[4] & 0x3F), _bcd(p[3] & 0x7F), _bcd(p[2] & 0x7F), _bcd(p[1] & 0x3F))

    recorded = None
    for get in (_vaux, _ssyb):           # VAUX first, like libdv
        d, t = get(frame, 0x62), get(frame, 0x63)
        if not (d and t):
            continue
        day, month, year = d[2] & 0x3F, d[3] & 0x1F, d[4]
        sec, minute, hour = t[2] & 0x7F, t[3] & 0x7F, t[4] & 0x3F
        if not all(_valid_bcd(v) for v in (day, month, year, sec, minute, hour)):
            continue
        y = _bcd(year)
        recorded = _datetime(y + (2000 if y < 95 else 1900), _bcd(month), _bcd(day),
                             _bcd(hour), _bcd(minute), _bcd(sec))
        if recorded:
            break

    new_rec, normal = False, True
    asc = _aaux(frame, 0x51)             # AAUX source control
    if asc:
        new_rec = not asc[2] & 0x80      # REC ST: 0 = recording start point
        speed = asc[3] & 0x7F
        apt = frame[4] & 0x07            # 0: IEC 61834 (consumer DV), else SMPTE 314M
        if apt == 0:
            normal = speed == 0x20
        else:
            normal = speed == (0x64 if frame[3] & 0x80 else 0x78)
    return Meta(tc, recorded, new_rec, normal)


# --- HDV ------------------------------------------------------------------

def ts_pid(pkt):
    return ((pkt[1] & 0x1F) << 8) | pkt[2]


def ts_payload(pkt):
    afc = (pkt[3] >> 4) & 0x3
    if not afc & 0x1:
        return b""
    start = 4 + (1 + pkt[4] if afc & 0x2 else 0)
    return pkt[start:]


def psi_section(pkt):
    """The section in a PSI packet that starts one (payload_unit_start set)."""
    if not pkt[1] & 0x40:
        return b""
    payload = ts_payload(pkt)
    if not payload:
        return b""
    return payload[1 + payload[0]:]


def pat_pmt_pid(sec):
    """First program's PMT PID from a PAT section, or None."""
    end = min(len(sec), 3 + ((sec[1] & 0x0F) << 8 | sec[2])) - 4
    for i in range(8, end, 4):
        if (sec[i] << 8 | sec[i + 1]) != 0:   # skip the network PID entry
            return (sec[i + 2] & 0x1F) << 8 | sec[i + 3]
    return None


def pmt_streams(sec):
    """[(stream_type, pid)] from a PMT section."""
    out = []
    end = min(len(sec), 3 + ((sec[1] & 0x0F) << 8 | sec[2])) - 4
    i = 12 + ((sec[10] & 0x0F) << 8 | sec[11])
    while i + 5 <= end:
        out.append((sec[i], (sec[i + 1] & 0x1F) << 8 | sec[i + 2]))
        i += 5 + ((sec[i + 3] & 0x0F) << 8 | sec[i + 4])
    return out


def _bits(data, offset, length):
    """Big-endian bit field: offset counts from the first byte's top bit."""
    value = 0
    for i in range(offset, offset + length):
        byte = data[i // 8] if i // 8 < len(data) else 0
        value = (value << 1) | ((byte >> (7 - i % 8)) & 1)
    return value


def a1_data(pkt):
    """Where the A1 fields start. The Sony HVR-A1E sends A1 as a PES packet
    (00 00 01 BF, private stream 2) after an adaptation field: the fields
    count from the payload start, PUSI set but no pointer field (checked on
    a raw capture, SPEC-0.3 0.7.2). A PSI-style packet (PUSI, no start code)
    has a pointer field first."""
    payload = ts_payload(pkt)
    if pkt[1] & 0x40 and payload and not payload.startswith(b"\x00\x00\x01"):
        return payload[1 + payload[0]:]
    return payload


def sony_a1_meta(pkt):
    """Meta from one Sony private A1 packet, or None if it carries nothing."""
    data = a1_data(pkt)
    if len(data) < 50:
        return None
    f = lambda off, n: _bits(data, off, n)
    fields = (f(322, 6), f(313, 7), f(305, 7), f(298, 6),       # timecode h m s f
              f(352, 8), f(347, 5), f(338, 6),                  # date y m d
              f(386, 6), f(377, 7), f(369, 7))                  # time h m s
    if not all(_valid_bcd(v) for v in fields):
        return Meta(None, None, not f(394, 1), True)
    th, tm, ts, tf, y, mo, d, h, mi, s = (_bcd(v) for v in fields)
    return Meta(_timecode(th, tm, ts, tf), _datetime(2000 + y, mo, d, h, mi, s),
                not f(394, 1), True)


class HdvStreams:
    """Follows PAT/PMT in an HDV transport stream: which PIDs carry video and
    Sony's private streams. feed() returns Meta for each A1 packet."""

    def __init__(self):
        self.pmt_pid = None
        self.video_pid = None
        self.private = set()          # A0/A1 PIDs: not wanted by Kodi or ffmpeg
        self.a1_pid = None

    def feed(self, pkt):
        pid = ts_pid(pkt)
        if pid == 0:
            sec = psi_section(pkt)
            if sec:
                self.pmt_pid = pat_pmt_pid(sec) or self.pmt_pid
        elif pid == self.pmt_pid:
            sec = psi_section(pkt)
            if sec:
                for stype, spid in pmt_streams(sec):
                    if stype in (0x01, 0x02):
                        self.video_pid = spid
                    elif stype == STREAM_SONY_A1:
                        self.a1_pid = spid
                        self.private.add(spid)
                    elif stype == STREAM_SONY_A0:
                        self.private.add(spid)
        elif pid == self.a1_pid:
            return sony_a1_meta(pkt)
        return None
