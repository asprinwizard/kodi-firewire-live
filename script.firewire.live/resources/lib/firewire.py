"""Minimal FireWire / AV/C control via libraw1394 + libavc1394 (ctypes).

No Kodi imports, so this can be tested from a shell:
    python3 firewire.py          # list camera node and its signal mode
    python3 firewire.py reset    # issue a bus reset
"""
import ctypes
import sys

# AV/C constants (libavc1394/avc1394.h)
_CTYPE_STATUS = 0x01000000
_SUBUNIT_VCR = 4 << 19
_SUBUNIT_ID_0 = 0 << 16
_VCR_OUTPUT_SIGNAL_MODE = 0x00007800
_RESPONSE_STABLE = 0x0C
_RESPONSE_NOT_IMPLEMENTED = 0x08
_QUERY_FAILED = 0xFFFFFFFF
# Output signal modes that mean MPEG-2 TS (HDV), as used by ffmpeg's iec61883.c.
_HDV_MODES = {0x10, 0x90, 0x1A, 0x9A}

HDV, DV = "hdv", "dv"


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

    def reset(self):
        """Bus reset: drops stale isochronous connections, same as re-plugging."""
        h = self._handle()
        try:
            return self.raw.raw1394_reset_bus(h) == 0
        finally:
            self.raw.raw1394_destroy_handle(h)


if __name__ == "__main__":
    bus = Bus()
    if sys.argv[1:] == ["reset"]:
        print("reset ok" if bus.reset() else "reset failed")
    else:
        node = bus.find_camera(sys.argv[1] if len(sys.argv) > 1 else "")
        print("camera node:", node)
        if node is not None:
            print("signal mode:", bus.signal_mode(node))
