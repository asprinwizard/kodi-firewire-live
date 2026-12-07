"""Minimal FireWire / AV/C control via libraw1394 + libavc1394 (ctypes).

No Kodi imports, so this can be tested from a shell:
    python3 firewire.py              # list camera node and its signal mode
    python3 firewire.py status [N]   # transport state + timecode, N times a second apart
    python3 firewire.py reset        # issue a bus reset
    python3 firewire.py cmd play     # tape command: play pause stop cue review
                                     #   "wind forward" "wind rewind"
"""
import ctypes
import glob
import os
import sys

# AV/C constants (libavc1394/avc1394.h)
_CTYPE_CONTROL = 0x00000000
_CTYPE_STATUS = 0x01000000
_SUBUNIT_VCR = 4 << 19
_SUBUNIT_ID_0 = 0 << 16
_VCR_OUTPUT_SIGNAL_MODE = 0x00007800
_VCR_TRANSPORT_STATE = 0x0000D000
_TRANSPORT_OPCODES = {0xC1: "LOAD MEDIUM", 0xC2: "RECORD", 0xC3: "PLAY", 0xC4: "WIND"}
_TRANSPORT_OPERANDS = {0x75: "forward", 0x7D: "forward pause", 0x6D: "reverse pause",
                       0x60: "stop", 0x65: "rewind", 0x3E: "fast forward", 0x4E: "fast reverse",
                       0x7F: "?"}
_RESPONSE_ACCEPTED = 0x09
_RESPONSE_STABLE = 0x0C
_RESPONSE_INTERIM = 0x0F
_RESPONSE_NOT_IMPLEMENTED = 0x08
_QUERY_FAILED = 0xFFFFFFFF
# Output signal modes that mean MPEG-2 TS (HDV), as used by ffmpeg's iec61883.c.
_HDV_MODES = {0x10, 0x90, 0x1A, 0x9A}

HDV, DV = "hdv", "dv"

# Tape commands (AV/C VCR subunit): name -> (opcode, operand)
PLAY = "play"
PAUSE = "pause"
STOP = "stop"
WIND_FORWARD = "wind forward"
WIND_REWIND = "wind rewind"
CUE = "cue"             # fast play with picture
REVIEW = "review"       # fast reverse play with picture
COMMANDS = {
    PLAY: (0xC3, 0x75),
    PAUSE: (0xC3, 0x7D),
    STOP: (0xC4, 0x60),
    WIND_FORWARD: (0xC4, 0x75),
    WIND_REWIND: (0xC4, 0x65),
    CUE: (0xC3, 0x3F),
    REVIEW: (0xC3, 0x4F),
}
SYSFS_DEVICES = "/sys/bus/firewire/devices"


class FireWireError(Exception):
    pass


def _load():
    try:
        raw = ctypes.CDLL("libraw1394.so.11")
        avc = ctypes.CDLL("libavc1394.so.0")
        rom = ctypes.CDLL("librom1394.so.0")
    except OSError as e:
        raise FireWireError(f"FireWire libraries missing: {e}")
    raw.raw1394_new_handle_on_port.argtypes = [ctypes.c_int]
    raw.raw1394_new_handle_on_port.restype = ctypes.c_void_p
    raw.raw1394_destroy_handle.argtypes = [ctypes.c_void_p]
    raw.raw1394_get_nodecount.argtypes = [ctypes.c_void_p]
    raw.raw1394_get_local_id.argtypes = [ctypes.c_void_p]
    raw.raw1394_get_local_id.restype = ctypes.c_uint16
    raw.raw1394_reset_bus.argtypes = [ctypes.c_void_p]
    avc.avc1394_check_subunit_type.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_int]
    avc.avc1394_transaction.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint32, ctypes.c_int]
    avc.avc1394_transaction.restype = ctypes.c_uint32
    avc.avc1394_vcr_get_timecode2.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_char_p]
    avc.avc1394_vcr_get_timecode2.restype = ctypes.c_int
    rom.rom1394_get_guid.argtypes = [ctypes.c_void_p, ctypes.c_uint16]
    rom.rom1394_get_guid.restype = ctypes.c_uint64
    return raw, avc, rom


class Bus:
    """Opens a fresh handle per call: node IDs change after every bus reset."""

    def __init__(self, port=0):
        self.port = port
        self.raw, self.avc, self.rom = _load()

    def _handle(self):
        h = self.raw.raw1394_new_handle_on_port(self.port)
        if not h:
            raise FireWireError(f"cannot open FireWire port {self.port} (permissions on /dev/fw*?)")
        return h

    def find_camera(self, guid=""):
        """Return the node index of the first AV/C tape (VCR) unit, or None."""
        want = int(guid, 16) if guid else None
        h = self._handle()
        try:
            local = self.raw.raw1394_get_local_id(h) & 0x3F
            for node in range(self.raw.raw1394_get_nodecount(h)):
                if node == local:
                    continue
                if want is not None and self.rom.rom1394_get_guid(h, node) != want:
                    continue
                if self.avc.avc1394_check_subunit_type(h, node, _SUBUNIT_VCR):
                    return node
            return None
        finally:
            self.raw.raw1394_destroy_handle(h)

    def signal_mode(self, node):
        """Ask the camera what it is sending: HDV, DV, or None if unknown."""
        h = self._handle()
        try:
            q = _CTYPE_STATUS | _SUBUNIT_VCR | _SUBUNIT_ID_0 | _VCR_OUTPUT_SIGNAL_MODE | 0xFF
            resp = self.avc.avc1394_transaction(h, node, q, 2)
        finally:
            self.raw.raw1394_destroy_handle(h)
        if resp == _QUERY_FAILED:
            return None
        code = (resp >> 24) & 0x0F
        if code == _RESPONSE_NOT_IMPLEMENTED:
            return DV  # same fallback as ffmpeg: cameras without the query are DV-only
        if code != _RESPONSE_STABLE:
            return None
        return HDV if (resp & 0xFF) in _HDV_MODES else DV

    def transport_state(self, node):
        """Raw AV/C TRANSPORT STATE: returns (code, opcode, operand, text) or None.
        A hint only (see SPEC-0.3 finding B): camera mode often reports
        RECORD-pause or LOAD MEDIUM while live video is streaming."""
        h = self._handle()
        try:
            q = _CTYPE_STATUS | _SUBUNIT_VCR | _SUBUNIT_ID_0 | _VCR_TRANSPORT_STATE | 0x7F
            resp = self.avc.avc1394_transaction(h, node, q, 2)
        finally:
            self.raw.raw1394_destroy_handle(h)
        if resp == _QUERY_FAILED:
            return None
        code, opcode, operand = (resp >> 24) & 0x0F, (resp >> 8) & 0xFF, resp & 0xFF
        text = (f"{_TRANSPORT_OPCODES.get(opcode, hex(opcode))} "
                f"{_TRANSPORT_OPERANDS.get(operand, hex(operand))}")
        return code, opcode, operand, text

    def command(self, node, name):
        """Send a tape command (see COMMANDS). True if the camera accepted it."""
        opcode, operand = COMMANDS[name]
        h = self._handle()
        try:
            q = _CTYPE_CONTROL | _SUBUNIT_VCR | _SUBUNIT_ID_0 | opcode << 8 | operand
            resp = self.avc.avc1394_transaction(h, node, q, 2)
        finally:
            self.raw.raw1394_destroy_handle(h)
        if resp == _QUERY_FAILED:
            return False
        return (resp >> 24) & 0x0F in (_RESPONSE_ACCEPTED, _RESPONSE_INTERIM)

    def camera_name(self, node):
        """'Make Model' from the camera's config ROM, as the kernel reads it
        (sysfs), e.g. 'Panasonic AG-DVX100B'; else 'Camera <GUID>'."""
        h = self._handle()
        try:
            guid = self.rom.rom1394_get_guid(h, node)
        finally:
            self.raw.raw1394_destroy_handle(h)
        return device_name(guid) or f"Camera {guid:016x}"

    def timecode(self, node):
        """Tape timecode HH:MM:SS:FF via AV/C, or None."""
        h = self._handle()
        try:
            buf = ctypes.create_string_buffer(16)
            ok = self.avc.avc1394_vcr_get_timecode2(h, node, buf) == 0
        finally:
            self.raw.raw1394_destroy_handle(h)
        return buf.value.decode(errors="replace") if ok else None

    def reset(self):
        """Bus reset: drops stale isochronous connections, same as re-plugging."""
        h = self._handle()
        try:
            return self.raw.raw1394_reset_bus(h) == 0
        finally:
            self.raw.raw1394_destroy_handle(h)


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def device_name(guid, root=SYSFS_DEVICES):
    """'vendor_name model_name' of the device with this GUID, or None."""
    for d in glob.glob(os.path.join(root, "fw*")):
        g = _read(os.path.join(d, "guid"))
        try:
            if not g or int(g, 16) != guid:
                continue
        except ValueError:
            continue
        model = _read(os.path.join(d, "model_name"))
        if not model:      # some devices name the model on the unit (fwN.0) only
            for u in sorted(glob.glob(d + ".*")):
                model = _read(os.path.join(u, "model_name"))
                if model:
                    break
        name = " ".join(x for x in (_read(os.path.join(d, "vendor_name")), model) if x)
        return name or None
    return None


if __name__ == "__main__":
    bus = Bus()
    if sys.argv[1:] == ["reset"]:
        print("reset ok" if bus.reset() else "reset failed")
    elif sys.argv[1:2] == ["cmd"]:
        node = bus.find_camera()
        print(sys.argv[2], "accepted" if bus.command(node, sys.argv[2]) else "rejected")
    elif sys.argv[1:2] == ["status"]:
        import time
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 1
        node = bus.find_camera()
        if node is None:
            print("no camera found")
            sys.exit(1)
        for i in range(n):
            st = bus.transport_state(node)
            raw = (f"resp-code=0x{st[0]:X} opcode=0x{st[1]:02X} operand=0x{st[2]:02X}"
                   if st else "query failed")
            print(time.strftime("%H:%M:%S"), f"signal={bus.signal_mode(node)}",
                  f"transport={st[3] if st else None}", f"({raw})", f"timecode={bus.timecode(node)}",
                  flush=True)
            if i < n - 1:
                time.sleep(1)
    else:
        node = bus.find_camera(sys.argv[1] if len(sys.argv) > 1 else "")
        print("camera node:", node)
        if node is not None:
            print("name:", bus.camera_name(node))
            print("signal mode:", bus.signal_mode(node))
