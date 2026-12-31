"""In-memory Qualcomm DIAG device simulator for protocol verification.

Simulates HDLC framing, CRC, legacy NV commands (0x26/0x27), NV EXT
subsystem commands (0x4B/0x30), DIAG_CONTROL_F (0x29) and async packets.
"""

from __future__ import annotations

import queue
import struct
import threading
import time
from typing import Optional

from diag_protocol import (
    CMD_CONTROL_F,
    CMD_NV_READ_F,
    CMD_NV_WRITE_F,
    CMD_SUBSYS_CMD_F,
    SUBCMD_NV_READ_EXT,
    SUBCMD_NV_WRITE_EXT,
    SUBSYS_NV,
    DiagPort,
    FrameDecoder,
    decode_frame,
    encode_frame,
)


class VirtualStream:
    """Half-duplex byte stream pair used by DiagPort and DiagSimulator."""

    def __init__(self):
        self.to_device: queue.Queue[bytes] = queue.Queue()
        self.to_host: queue.Queue[bytes] = queue.Queue()
        self.timeout: Optional[float] = 0.2
        self.closed = False

    def write(self, data: bytes) -> int:
        if self.closed:
            raise OSError("stream closed")
        self.to_device.put(bytes(data))
        return len(data)

    def read(self, size: int = 4096) -> bytes:
        if self.closed:
            return b""
        try:
            return self.to_host.get(timeout=self.timeout or 0.2)
        except queue.Empty:
            return b""

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        while True:
            try:
                self.to_host.get_nowait()
            except queue.Empty:
                break

    def reset_output_buffer(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class DiagSimulator:
    """Virtual modem with persistent NV storage keyed by (item, ext, context).

    Response framing mirrors Qualcomm's nvdiag.c: fixed DIAG_NV_ITEM_SIZE (128)
    byte item_data field followed by uint16 nv_stat.
    """

    # Known item sizes committed by nvim_op_get_size (others default to request length)
    ITEM_SIZES = {0x0226: 9, 0x01BF: 6, 0x1246: 6, 0x09C1: 32, 0x01C5: 1}

    def __init__(
        self,
        *,
        inject_async: bool = False,
        read_only: set[int] | None = None,
        silent_on_reset: bool = False,
        unallocated_status: Optional[int] = None,
    ):
        self.stream = VirtualStream()
        self.nv: dict[tuple[int, bool, int], bytes] = {}
        self.read_only = read_only or set()
        self.inject_async = inject_async
        self.silent_on_reset = silent_on_reset
        self.unallocated_status = unallocated_status
        self.control_modes: list[int] = []
        self.running = False
        self._thread: Optional[threading.Thread] = None

    def _size_of(self, item: int, written_len: int = 0) -> int:
        return self.ITEM_SIZES.get(item, min(max(written_len, 1), 128))

    def _rsp(self, item: int, ext: bool, context: int, subcmd: int, data: bytes, status: int) -> bytes:
        padded = (data + bytes(128 - len(data)))[:128]
        if ext:
            return (
                bytes([CMD_SUBSYS_CMD_F, SUBSYS_NV])
                + struct.pack("<HHH", subcmd, item, context)
                + padded
                + struct.pack("<H", status)
            )
        return bytes([CMD_NV_WRITE_F if subcmd else CMD_NV_READ_F]) + struct.pack("<H", item) + padded + struct.pack("<H", status)

    def start(self) -> DiagPort:
        self.running = True
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return DiagPort(self.stream, timeout=0.5, retries=1)

    def stop(self) -> None:
        self.running = False
        self.stream.close()
        if self._thread:
            self._thread.join(timeout=1.0)

    def _serve(self) -> None:
        decoder = FrameDecoder()
        while self.running:
            try:
                chunk = self.stream.to_device.get(timeout=0.1)
            except queue.Empty:
                continue
            for frame in decoder.feed(chunk):
                try:
                    payload = decode_frame(frame)
                    if self.silent_on_reset and payload[:2] == bytes([CMD_CONTROL_F, 2]):
                        self.control_modes.append(2)
                        continue  # device rebooted, link drops without reply
                    rsp = self.handle(payload)
                    if self.inject_async:
                        self.stream.to_host.put(encode_frame(bytes([0x1C, 0x00, 0x00])))
                    self.stream.to_host.put(encode_frame(rsp))
                except Exception as exc:  # noqa: BLE001 - simulator must not die
                    self.stream.to_host.put(encode_frame(bytes([0x13])) )
                    print(f"[sim] error: {exc}")

    def handle(self, payload: bytes) -> bytes:
        if not payload:
            return bytes([0x15])  # DIAG_BAD_LEN_F
        cmd = payload[0]
        if cmd == CMD_NV_READ_F and len(payload) >= 3:
            item = struct.unpack_from("<H", payload, 1)[0]
            key = (item, False, 0)
            if self.unallocated_status is not None and key not in self.nv:
                return self._rsp(item, False, 0, 0, bytes(128), self.unallocated_status)
            data = self.nv.get(key, bytes(64))
            return self._rsp(item, False, 0, 0, data, 0)
        if cmd == CMD_NV_WRITE_F and len(payload) >= 3:
            item = struct.unpack_from("<H", payload, 1)[0]
            raw = payload[3:]
            status = 7 if item in self.read_only else 0
            if not status:
                data = raw[: self._size_of(item, len(raw))]
                self.nv[(item, False, 0)] = data
            else:
                data = raw[:128]
            return self._rsp(item, False, 0, 1, data, status)
        if cmd == CMD_SUBSYS_CMD_F and len(payload) >= 8 and payload[1] == SUBSYS_NV:
            subcmd = struct.unpack_from("<H", payload, 2)[0]
            item = struct.unpack_from("<H", payload, 4)[0]
            context = struct.unpack_from("<H", payload, 6)[0]
            if subcmd == SUBCMD_NV_READ_EXT:
                key = (item, True, context)
                if self.unallocated_status is not None and key not in self.nv:
                    return self._rsp(item, True, context, subcmd, bytes(128), self.unallocated_status)
                data = self.nv.get(key, bytes(9 if item == 0x226 else 1))
                return self._rsp(item, True, context, subcmd, data, 0)
            if subcmd == SUBCMD_NV_WRITE_EXT:
                raw = payload[8:]
                status = 7 if item in self.read_only else 0
                if not status:
                    data = raw[: self._size_of(item, len(raw))]
                    self.nv[(item, True, context)] = data
                else:
                    data = raw[:128]
                return self._rsp(item, True, context, subcmd, data, status)
            return bytes([0x14])  # DIAG_BAD_PARM_F
        if cmd == 0x41 and len(payload) >= 7:  # DIAG_SPC_F
            return bytes([0x41, 1 if payload[1:7] == b"000000" else 0])
        if cmd == CMD_CONTROL_F and len(payload) >= 2:
            mode = payload[1]
            self.control_modes.append(mode)
            return bytes([CMD_CONTROL_F, mode])
        return bytes([0x13])  # DIAG_BAD_CMD_F
