"""Qualcomm DIAG (QCDM) transport and NV command layer.

Clean-room implementation of the raw wire protocol used by QMSL's
QLIB_DIAG_NV_READ_F / WRITE_F / READ_EXT_F / WRITE_EXT_F / DIAG_CONTROL_F.
No QMSL DLL is required.

Wire framing (verified against QMSL WriteFile/ReadFile capture on Qualcomm 90DB USB DIAG):
    <escaped(payload || crc16_le)> 7E        (trailing 0x7E terminator; no leading 0x7E required)
    Some links send shared flags: 7E f1 7E f2 7E. Receiver accepts both.
    escape: 7E -> 7D 5E, 7D -> 7D 5D (mandatory: an unescaped 0x7E in data truncates the frame)
    CRC-16/X-25: poly 0x8408 reflected, init 0xFFFF, xorout 0xFFFF.

Command IDs (diagcmd.h):
    DIAG_NV_READ_F      = 0x26 (38)
    DIAG_NV_WRITE_F     = 0x27 (39)
    DIAG_CONTROL_F      = 0x29 (41), payload = 1 byte mode (mode 2 = MODE_RESET_F)
    DIAG_SUBSYS_CMD_F   = 0x4B (75), header = 4B <subsys u8> <subcmd u16 LE>
    DIAG_SUBSYS_NV      = 0x30 (48)
      subcmd 0x0001 = DIAG_SUBSYS_NV_READ_EXT_F
      subcmd 0x0002 = DIAG_SUBSYS_NV_WRITE_EXT_F
    EXT payload = <item u16 LE> <context u16 LE> <item_data[128]> <nv_stat u16 LE>
      (from official Qualcomm nvdiag.h DIAG_NV_*_EXT_F_req_type)

Error codes (diagcmd.h, decimal values in #define):
    DIAG_BAD_CMD_F = 19 (0x13), DIAG_BAD_PARM_F = 20 (0x14),
    DIAG_BAD_LEN_F = 21 (0x15), DIAG_BAD_SPC_MODE_F = 66 (0x42),
    DIAG_BAD_SEC_MODE_F = 71 (0x47), DIAG_SSM_DISALLOWED_CMD_F = 150 (0x96)
"""

from __future__ import annotations

import logging
import struct
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

LOG = logging.getLogger("diag")

FRAME_FLAG = 0x7E
FRAME_ESC = 0x7D
FRAME_XOR = 0x20

CMD_NV_READ_F = 0x26
CMD_NV_WRITE_F = 0x27
CMD_CONTROL_F = 0x29
CMD_SPC_F = 0x41
CMD_SUBSYS_CMD_F = 0x4B
SUBSYS_NV = 0x30
SUBCMD_NV_READ_EXT = 0x0001
SUBCMD_NV_WRITE_EXT = 0x0002
DIAG_NV_ITEM_SIZE = 128
MODE_RESET_F = 2

ERR_BAD_CMD = 0x13
ERR_BAD_PARM = 0x14
ERR_BAD_LEN = 0x15
ERR_BAD_DEV = 0x16
ERR_BAD_MODE = 0x18
ERR_BAD_SPC_MODE = 0x42
ERR_BAD_SEC_MODE = 0x47
ERR_SSM_DISALLOWED = 0x96

# Official nv_stat_enum_type values (verified against QMSL nvdiag.h and live modem)
NV_STATUS_NAMES = {
    0: "OK (NV_DONE_S)",
    1: "BUSY (NV_BUSY_S)",
    2: "BADCMD (NV_BADCMD_S)",
    3: "FULL (NV_FULL_S)",
    4: "FAIL (NV_FAIL_S)",
    5: "NOTACTIVE / NV not yet written (NV_NOTACTIVE_S)",
    6: "BAD_PARAMETER / item invalid for target (NV_BADPARM_S)",
    7: "READ_ONLY (NV_READONLY_S)",
    8: "BAD_TAG (NV_BADTG_S)",
    9: "NO_MEMORY (NV_NOMEM_S)",
    10: "NOT_ALLOCATED (NV_NOTALLOC_S)",
}

ASYNC_CMDS = {0x10, 0x1C, 0x63, 0x78, 0x80, 0x81, 0x98, 0x99, 0xC0, 0xD0, 0xD1, 0xD2}


class DiagError(Exception):
    """Error raised for DIAG transport or NV status failures."""

    def __init__(self, message: str, *, nv_status: Optional[int] = None, response: Optional[bytes] = None):
        super().__init__(message)
        self.nv_status = nv_status
        self.response = response


def crc16_x25(data: bytes) -> int:
    """CRC-16/X-25 (reflected 0x8408, init 0xFFFF, xorout 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
    return (~crc) & 0xFFFF


def escape(payload: bytes) -> bytes:
    out = bytearray()
    for b in payload:
        if b in (FRAME_FLAG, FRAME_ESC):
            out.append(FRAME_ESC)
            out.append(b ^ FRAME_XOR)
        else:
            out.append(b)
    return bytes(out)


def unescape(data: bytes) -> bytes:
    out = bytearray()
    escaped = False
    for b in data:
        if escaped:
            out.append(b ^ FRAME_XOR)
            escaped = False
        elif b == FRAME_ESC:
            escaped = True
        else:
            out.append(b)
    return bytes(out)


def encode_frame(payload: bytes, *, leading_flag: bool = False) -> bytes:
    """Build a DIAG frame: <escaped(payload+crc16_le)> 7E (trailing flag only by default).

    Matches QMSL's serial WriteFile format and avoids leaving an open 0x7E that could
    be concatenated with the next write on non-buffering links. Links using shared
    flags still parse fine because 0x7E acts as a boundary.
    """
    crc = crc16_x25(payload)
    body = escape(payload + struct.pack("<H", crc))
    prefix = bytes([FRAME_FLAG]) if leading_flag else b""
    return prefix + body + bytes([FRAME_FLAG])


def decode_frame(frame: bytes, *, verify_crc: bool = True) -> bytes:
    """Extract payload from a DIAG frame, tolerating optional leading/trailing 0x7E.

    Tries direct CRC match first, then HDLC unescaped CRC match, so both escaped
    (QMSL-style) and non-escaped streams decode cleanly.
    """
    buf = bytes(frame)
    if buf.startswith(bytes([FRAME_FLAG])):
        buf = buf[1:]
    if buf.endswith(bytes([FRAME_FLAG])):
        buf = buf[:-1]
    if len(buf) < 3:
        raise DiagError("HDLC frame too short")
    candidates = [buf, unescape(buf)]
    for cand in candidates:
        if len(cand) < 3:
            continue
        payload, crc_bytes = cand[:-2], cand[-2:]
        crc_recv = struct.unpack("<H", crc_bytes)[0]
        if not verify_crc or crc16_x25(payload) == crc_recv or crc16_x25(cand) == 0xF0B8:
            return payload
    crc_recv = struct.unpack("<H", candidates[-1][-2:])[0]
    raise DiagError(f"CRC mismatch: recv=0x{crc_recv:04x}")


class FrameDecoder:
    """Streaming DIAG frame decoder using 0x7E as a terminator (shared flags supported)."""

    def __init__(self, max_frame: int = 8192):
        self.max_frame = max_frame
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        frames: list[bytes] = []
        for b in chunk:
            if b == FRAME_FLAG:
                if self._buf:
                    # Minimum frame content is 1-byte payload + 2-byte CRC = 3 bytes
                    if len(self._buf) >= 3:
                        frames.append(bytes([FRAME_FLAG]) + bytes(self._buf) + bytes([FRAME_FLAG]))
                    self._buf.clear()
                # Empty buffer at 0x7E: shared/leading flag or back-to-back flags, ignore.
                continue
            self._buf.append(b)
            if len(self._buf) > self.max_frame:
                # Overflow without terminator: drop partial buffer to resync.
                self._buf.clear()
        return frames


def build_nv_read(nv_item: int) -> bytes:
    return bytes([CMD_NV_READ_F]) + struct.pack("<H", nv_item)


def _pad_item_data(data: bytes) -> bytes:
    # Firmware nvdiag.c copies DIAG_NV_ITEM_SIZE (128) bytes from req->item_data.
    # Zero-pad to 128 so trailing RX-buffer bytes can never pollute NV storage.
    return data if len(data) >= DIAG_NV_ITEM_SIZE else data + bytes(DIAG_NV_ITEM_SIZE - len(data))


def build_nv_write(nv_item: int, data: bytes) -> bytes:
    return bytes([CMD_NV_WRITE_F]) + struct.pack("<H", nv_item) + _pad_item_data(data)


def build_nv_read_ext(nv_item: int, context: int = 0) -> bytes:
    # 4B 30 <subcmd u16> <item u16> <context u16> -> 8 bytes (no trailing pad byte)
    return bytes([CMD_SUBSYS_CMD_F, SUBSYS_NV]) + struct.pack("<HHH", SUBCMD_NV_READ_EXT, nv_item, context)


def build_nv_write_ext(nv_item: int, data: bytes, context: int = 0) -> bytes:
    return (
        bytes([CMD_SUBSYS_CMD_F, SUBSYS_NV])
        + struct.pack("<HHH", SUBCMD_NV_WRITE_EXT, nv_item, context)
        + _pad_item_data(data)
    )


def build_control(mode: int = MODE_RESET_F) -> bytes:
    # DIAG_CONTROL_F mode is a single uint8 (mode_enum_type: 2 = MODE_RESET_F)
    return bytes([CMD_CONTROL_F, mode & 0xFF])


@dataclass
class NvResult:
    nv_item: int
    data: bytes
    status: int
    ext: bool
    context: int = 0
    raw_response: bytes = b""

    @property
    def ok(self) -> bool:
        return self.status == 0

    @property
    def status_name(self) -> str:
        return NV_STATUS_NAMES.get(self.status, f"UNKNOWN(0x{self.status:02x})")


def parse_nv_response(payload: bytes, nv_item: int, *, ext: bool, context: int = 0) -> NvResult:
    """Parse a synchronous NV read/write response into (data, status)."""
    if not payload:
        raise DiagError("empty NV response")
    if ext:
        if len(payload) < 5 or payload[0] != CMD_SUBSYS_CMD_F or payload[1] != SUBSYS_NV:
            raise DiagError(f"unexpected EXT NV response cmd: {payload[:4].hex()}")
        subcmd = struct.unpack_from("<H", payload, 2)[0]
        if subcmd not in (SUBCMD_NV_READ_EXT, SUBCMD_NV_WRITE_EXT):
            raise DiagError(f"unexpected EXT NV subcommand 0x{subcmd:04x}")
        # Response layout: 4B 30 <subcmd u16> <nv_item u16> <ctx u16> <data...> <status u16>
        # Some firmware omits the echoed item/context; fall back to tail status parsing.
        if len(payload) >= 10:
            echo_item = struct.unpack_from("<H", payload, 4)[0]
            if echo_item == nv_item:
                body = payload[8:-2]
                status = struct.unpack_from("<H", payload, len(payload) - 2)[0]
            else:
                body = payload[4:-2]
                status = struct.unpack_from("<H", payload, len(payload) - 2)[0]
        else:
            body = b""
            status = struct.unpack_from("<H", payload, len(payload) - 2)[0]
        return NvResult(nv_item, body, status, True, context, payload)
    if payload[0] not in (CMD_NV_READ_F, CMD_NV_WRITE_F):
        raise DiagError(f"unexpected NV response cmd 0x{payload[0]:02x}: {payload.hex()}")
    if len(payload) < 5:
        raise DiagError(f"short NV response: {payload.hex()}")
    echo_item = struct.unpack_from("<H", payload, 1)[0]
    if echo_item != nv_item:
        raise DiagError(f"unexpected NV item echo: want {nv_item}, got {echo_item}")
    status = struct.unpack_from("<H", payload, len(payload) - 2)[0]
    return NvResult(nv_item, payload[3:-2], status, False, 0, payload)


class DiagPort:
    """Synchronous DIAG port over any byte stream with read/write/close methods."""

    def __init__(
        self,
        stream,
        *,
        timeout: float = 2.0,
        retries: int = 2,
        trace: Optional[Callable[[str, bytes], None]] = None,
    ):
        self.stream = stream
        self.timeout = timeout
        self.retries = retries
        self.trace = trace
        self.decoder = FrameDecoder()
        self._ready: deque[bytes] = deque()

    def close(self) -> None:
        try:
            self.stream.close()
        except Exception:
            pass

    def _emit(self, direction: str, data: bytes) -> None:
        if self.trace:
            self.trace(direction, data)

    def flush_rx(self) -> None:
        self._ready.clear()
        self.decoder = FrameDecoder()
        if hasattr(self.stream, "reset_input_buffer"):
            try:
                self.stream.reset_input_buffer()
            except Exception:
                pass

    def _read_some(self) -> bytes:
        if hasattr(self.stream, "read"):
            # On pyserial, read(4096) blocks until the full timeout even if 136 bytes arrived.
            # Reading 1 byte first then draining in_waiting returns as soon as the frame lands.
            if hasattr(self.stream, "in_waiting"):
                first = self.stream.read(1)
                if not first:
                    return b""
                pending = self.stream.in_waiting
                return first + (self.stream.read(pending) if pending else b"")
            return self.stream.read(4096) or b""
        raise DiagError("stream does not support read()")

    def _read_frame(self, deadline: float) -> Optional[bytes]:
        while True:
            while self._ready:
                payload = self._ready.popleft()
                if not payload:
                    continue
                if payload[0] in ERR_CODES:
                    raise DiagError(f"DIAG error response 0x{payload[0]:02x}: {payload.hex()}", response=payload)
                if payload[0] in ASYNC_CMDS:
                    LOG.debug("skipping async packet 0x%02x", payload[0])
                    continue
                return payload
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if hasattr(self.stream, "timeout"):
                self.stream.timeout = min(0.2, remaining)
            chunk = self._read_some()
            # Feed each freshly read chunk to the stateful stream decoder exactly once.
            for frame in self.decoder.feed(chunk):
                try:
                    self._ready.append(decode_frame(frame))
                except DiagError as exc:
                    LOG.debug("ignoring bad frame: %s", exc)
            if not chunk:
                time.sleep(0.005)

    def transact(
        self,
        payload: bytes,
        *,
        expect_cmd: Optional[int] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
    ) -> bytes:
        """Send one raw DIAG payload and wait for the matching synchronous response."""
        want = expect_cmd if expect_cmd is not None else payload[0]
        frame = encode_frame(payload)
        last_err: Optional[Exception] = None
        max_retries = self.retries if retries is None else retries
        for attempt in range(max_retries + 1):
            self.flush_rx()
            self._emit("TX", frame)
            self.stream.write(frame)
            if hasattr(self.stream, "flush"):
                try:
                    self.stream.flush()
                except Exception:
                    pass
            deadline = time.monotonic() + (timeout or self.timeout)
            try:
                while True:
                    rsp = self._read_frame(deadline)
                    if rsp is None:
                        raise DiagError(f"timeout waiting for DIAG response 0x{want:02x}")
                    self._emit("RX", encode_frame(rsp))
                    if rsp[0] == want:
                        # For subsystem commands (0x4B), also match subsys ID and subcmd
                        # so unrelated async subsys traffic is not mistaken for NV replies.
                        if want == CMD_SUBSYS_CMD_F and len(payload) >= 4 and len(rsp) >= 4:
                            if rsp[1] != payload[1] or rsp[2:4] != payload[2:4]:
                                LOG.debug("ignoring mismatched subsys reply: %s", rsp[:6].hex())
                                continue
                        return rsp
                    LOG.debug("unexpected sync response 0x%02x (want 0x%02x)", rsp[0], want)
                    if deadline <= time.monotonic():
                        raise DiagError(f"timeout waiting for DIAG response 0x{want:02x}")
            except DiagError as exc:
                last_err = exc
                if "DIAG error response" in str(exc):
                    raise
                LOG.debug("attempt %d failed: %s", attempt + 1, exc)
        assert last_err is not None
        raise last_err

    def nv_read(self, nv_item: int, *, ext: bool = False, context: int = 0, timeout: Optional[float] = None) -> NvResult:
        payload = build_nv_read_ext(nv_item, context) if ext else build_nv_read(nv_item)
        return self._nv_transact(payload, nv_item, ext=ext, context=context, timeout=timeout)

    def nv_write(
        self, nv_item: int, data: bytes, *, ext: bool = False, context: int = 0, timeout: Optional[float] = None
    ) -> NvResult:
        payload = build_nv_write_ext(nv_item, data, context) if ext else build_nv_write(nv_item, data)
        return self._nv_transact(payload, nv_item, ext=ext, context=context, timeout=timeout)

    def _nv_transact(
        self, payload: bytes, nv_item: int, *, ext: bool, context: int, timeout: Optional[float]
    ) -> NvResult:
        want = CMD_SUBSYS_CMD_F if ext else payload[0]
        rsp = self.transact(payload, expect_cmd=want, timeout=timeout)
        result = parse_nv_response(rsp, nv_item, ext=ext, context=context)
        if not result.ok:
            hint = ""
            if result.status == 5:
                hint = " - 该 NV 项尚未写入/未分配(EFS 文件不存在)，写入后会自动激活"
            elif result.status == 7:
                hint = " - NV 只读保护，请先解锁 SPC(默认 000000)"
            raise DiagError(
                f"NV {nv_item} {'EXT ' if ext else ''}failed: status=0x{result.status:02x} "
                f"({result.status_name}){hint}",
                nv_status=result.status,
                response=rsp,
            )
        return result

    def control(
        self,
        mode: int = MODE_RESET_F,
        *,
        timeout: Optional[float] = None,
        allow_timeout: bool = False,
    ) -> bytes:
        try:
            return self.transact(
                build_control(mode),
                expect_cmd=CMD_CONTROL_F,
                timeout=timeout or 1.0,
                retries=0 if allow_timeout else None,
            )
        except DiagError as exc:
            # MODE_RESET_F reboots the modem immediately; COM port may drop before a reply arrives.
            if allow_timeout and "timeout waiting" in str(exc):
                LOG.info("control mode %d sent; device rebooted without response", mode)
                return b""
            raise

    def spc_unlock(self, code: str) -> None:
        """Unlock SPC-protected NV items via DIAG_SPC_F (0x41) + 6 ASCII digits."""
        digits = code.strip()
        if len(digits) != 6 or not digits.isdigit():
            raise DiagError(f"SPC must be 6 digits, got {code!r}")
        rsp = self.transact(bytes([CMD_SPC_F]) + digits.encode("ascii"), expect_cmd=CMD_SPC_F)
        if len(rsp) < 2 or rsp[1] != 1:
            raise DiagError("SPC unlock rejected (wrong service programming code)", response=rsp)


ERR_CODES = {
    ERR_BAD_CMD,
    ERR_BAD_PARM,
    ERR_BAD_LEN,
    ERR_BAD_DEV,
    ERR_BAD_MODE,
    ERR_BAD_SPC_MODE,
    ERR_BAD_SEC_MODE,
    ERR_SSM_DISALLOWED,
}


def open_serial(port: str, baudrate: int = 115200, timeout: float = 2.0) -> DiagPort:
    """Open a Windows/Linux serial COM port configured for Qualcomm DIAG."""
    import serial  # pyserial

    ser = serial.Serial(
        port=port,
        baudrate=baudrate,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=timeout,
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
        write_timeout=timeout,
    )
    ser.dtr = True
    ser.rts = True
    ser.reset_input_buffer()
    ser.reset_output_buffer()
    return DiagPort(ser, timeout=timeout)


def find_diag_ports() -> list[str]:
    """List candidate Qualcomm DIAG COM ports on this machine."""
    import serial.tools.list_ports

    hints = ("diag", "qualcomm", "qcdm", "hs-usb", "901d", "901f", "9096", "9006", "05c6")
    found = []
    for info in serial.tools.list_ports.comports():
        desc = f"{info.description or ''} {info.hwid or ''}".lower()
        if any(h in desc for h in hints):
            found.append(info.device)
    return found


def list_all_ports() -> list[str]:
    """All available COM ports, with Qualcomm DIAG candidates sorted first."""
    import serial.tools.list_ports

    diag = set(find_diag_ports())
    rest = sorted(p.device for p in serial.tools.list_ports.comports() if p.device not in diag)
    return sorted(diag) + rest
