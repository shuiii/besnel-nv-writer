"""High-level writer workflow replicating QMSL_IMEI&SN Writer V1.4."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Callable, Optional

from diag_protocol import DiagError, DiagPort
from nv_codec import (
    NV_BSN,
    NV_BT_ADDR,
    NV_CAL_FLAG,
    NV_FACTORY_DATA_1,
    NV_FACTORY_DATA_2,
    NV_FACTORY_DATA_3,
    NV_FACTORY_DATA_4,
    NV_SN_IMEI,
    NV_WIFI_MAC,
    CodecError,
    convert_imei,
    convert_imei_rev,
    decode_ascii,
    decode_bt,
    decode_mac,
    encode_bt,
    encode_mac,
    encode_sn_ascii,
)

LOG = logging.getLogger("writer")

StateCallback = Callable[[str, str], None]  # (operation_key, state)


@dataclass
class WritePlan:
    write_sn: Optional[str] = None
    read_sn: bool = False
    write_bsn: Optional[str] = None
    read_bsn: bool = False
    write_imei1: Optional[str] = None
    read_imei1: bool = False
    write_imei2: Optional[str] = None
    read_imei2: bool = False
    write_bt: Optional[str] = None
    read_bt: bool = False
    write_mac: Optional[str] = None
    read_mac: bool = False
    read_other: bool = False
    nv_reads: list[tuple[int, bool, int]] = field(default_factory=list)
    nv_writes: list[tuple[int, bytes, bool, int]] = field(default_factory=list)
    commit: bool = False
    cal_flag: bytes = b"\x00"
    result_log: Optional[str] = "result.log"


@dataclass
class OpResult:
    key: str
    ok: bool
    message: str
    value: Optional[str] = None


class Writer:
    def __init__(
        self,
        port: DiagPort,
        *,
        log_fn: Optional[Callable[[str], None]] = None,
        state_fn: Optional[StateCallback] = None,
        result_log: Optional[str] = "result.log",
    ):
        self.port = port
        self.log_fn = log_fn or (lambda msg: LOG.info(msg))
        self.state_fn = state_fn or (lambda key, state: None)
        self.result_log = result_log
        self.results: list[OpResult] = []

    def log(self, text: str) -> None:
        self.log_fn(text)
        if self.result_log:
            try:
                with open(self.result_log, "a", encoding="utf-8") as fh:
                    fh.write(text + "\n")
            except OSError as exc:
                LOG.warning("could not append result.log: %s", exc)

    def _run(self, key: str, fn: Callable[[], str]) -> OpResult:
        self.state_fn(key, "run")
        try:
            value = fn()
            res = OpResult(key, True, "PASS", value)
            self.state_fn(key, "pass")
        except (DiagError, CodecError, ValueError, OSError) as exc:
            res = OpResult(key, False, str(exc))
            self.state_fn(key, "fail")
        self.results.append(res)
        return res

    def _nv_write(self, item: int, data: bytes, *, ext: bool = False, context: int = 0) -> None:
        r = self.port.nv_write(item, data, ext=ext, context=context)
        self.log(f"NV Write Status: {r.status} (0x{item:04x})")
        self.log("NVRAM_DATA: " + "".join(f"{b:02x}" for b in data))

    def _nv_read(self, item: int, *, ext: bool = False, context: int = 0) -> bytes:
        r = self.port.nv_read(item, ext=ext, context=context)
        self.log(f"NV Read Status: {r.status} (0x{item:04x})")
        self.log("NVRAM_DATA: " + "".join(f"{b:02x}" for b in r.data))
        return r.data

    def execute(self, plan: WritePlan) -> list[OpResult]:
        self.results = []
        if self.result_log:
            with open(self.result_log, "w", encoding="utf-8") as fh:
                fh.write("SupportsDiag = 1\nSupportsEFS = 1\nSupportsSwDownload = 0\nUsingQPST = 0\n")

        if plan.write_sn is not None:
            def op():
                data = encode_sn_ascii(plan.write_sn)  # type: ignore[arg-type]
                self._nv_write(NV_FACTORY_DATA_1, data)
                self.log("WriteSN status: 0")
                self.log("SerialNumber: " + plan.write_sn)  # type: ignore[operator]
                return plan.write_sn
            self._run("write_sn", op)

        if plan.read_sn:
            def op():
                raw = self._nv_read(NV_FACTORY_DATA_1)
                val = decode_ascii(raw)
                self.log("ReadSN status: 0")
                self.log("SerialNumber: " + val)
                return val
            self._run("read_sn", op)

        if plan.write_bsn is not None:
            def op():
                data = encode_sn_ascii(plan.write_bsn, size=32)  # type: ignore[arg-type]
                self._nv_write(NV_BSN, data)
                self.log("WriteBSN status: 0")
                self.log("BSN: " + plan.write_bsn)  # type: ignore[operator]
                return plan.write_bsn
            self._run("write_bsn", op)

        if plan.read_bsn:
            def op():
                raw = self._nv_read(NV_BSN)
                val = decode_ascii(raw)
                self.log("ReadBSN status: 0")
                self.log("BSN: " + val)
                return val
            self._run("read_bsn", op)

        if plan.write_imei1 is not None:
            def op():
                data = convert_imei(plan.write_imei1)  # type: ignore[arg-type]
                self.log("Write IMEI")
                self._nv_write(NV_SN_IMEI, data, ext=True, context=0)
                self.log("IMEI Write Status: PASS ")
                return plan.write_imei1
            self._run("write_imei1", op)

        if plan.read_imei1:
            def op():
                raw = self._nv_read(NV_SN_IMEI, ext=True, context=0)
                val = convert_imei_rev(raw)
                self.log("Read IMEI")
                self.log("IMEI Read Status: PASS ")
                self.log("IMEI_1: " + val)
                return val
            self._run("read_imei1", op)

        if plan.write_imei2 is not None:
            def op():
                data = convert_imei(plan.write_imei2)  # type: ignore[arg-type]
                self.log("Write IMEI")
                self._nv_write(NV_SN_IMEI, data, ext=True, context=1)
                self.log("IMEI Write Status: PASS ")
                return plan.write_imei2
            self._run("write_imei2", op)

        if plan.read_imei2:
            def op():
                raw = self._nv_read(NV_SN_IMEI, ext=True, context=1)
                val = convert_imei_rev(raw)
                self.log("Read IMEI")
                self.log("IMEI Read Status: PASS ")
                self.log("IMEI_2: " + val)
                return val
            self._run("read_imei2", op)

        if plan.write_bt is not None:
            def op():
                data = encode_bt(plan.write_bt)  # type: ignore[arg-type]
                self._nv_write(NV_BT_ADDR, data)
                self.log("WriteBDA status: 0")
                self.log("BD Address: " + plan.write_bt)  # type: ignore[operator]
                return plan.write_bt
            self._run("write_bt", op)

        if plan.read_bt:
            def op():
                raw = self._nv_read(NV_BT_ADDR)
                val = decode_bt(raw)
                self.log("ReadBDA status: 0")
                self.log("BD Address: " + val)
                return val
            self._run("read_bt", op)

        if plan.write_mac is not None:
            def op():
                data = encode_mac(plan.write_mac)  # type: ignore[arg-type]
                self._nv_write(NV_WIFI_MAC, data)
                self.log("WriteMAC status: 0")
                self.log("MAC Address: " + plan.write_mac)  # type: ignore[operator]
                return plan.write_mac
            self._run("write_mac", op)

        if plan.read_mac:
            def op():
                raw = self._nv_read(NV_WIFI_MAC)
                val = decode_mac(raw)
                self.log("ReadMAC status: 0")
                self.log("MAC Address: " + val)
                return val
            self._run("read_mac", op)

        if plan.read_other:
            for key, item, label in (
                ("read_sw_ver", NV_FACTORY_DATA_2, "SW Ver"),
                ("read_ck_ver", NV_FACTORY_DATA_4, "CK Ver"),
                ("read_cal_flag", NV_FACTORY_DATA_3, "Cal Flag"),  # NV_FACTORY_DATA_3 = 0x09C3 = 2499
            ):
                def op(item=item, label=label):
                    raw = self._nv_read(item)
                    val = decode_ascii(raw)
                    self.log("ReadVer status: 0")
                    self.log(f"{label} (NV {item}): {val}")
                    return val
                self._run(key, op)

        for item, ext, context in plan.nv_reads:
            def op(item=item, ext=ext, context=context):
                raw = self._nv_read(item, ext=ext, context=context)
                if all(0x20 <= b < 0x7F or b == 0 for b in raw):
                    return decode_ascii(raw)
                return "".join(f"{b:02X}" for b in raw)
            self._run(f"nv_read_{item}_{context}", op)

        for item, data, ext, context in plan.nv_writes:
            def op(item=item, data=data, ext=ext, context=context):
                self._nv_write(item, data, ext=ext, context=context)
                return data.hex().upper()
            self._run(f"nv_write_{item}_{context}", op)

        if plan.commit:
            def op():
                # Original 0x4086f0: generic wrapper flag=1 -> QLIB_DIAG_NV_WRITE_F (legacy 0x27),
                # item 0x01C5 (453), 1 byte 0x00; then QLIB_DIAG_CONTROL_F(h, 2 = MODE_RESET_F)
                # and disconnect. Phone may reboot before responding to the reset command.
                self._nv_write(NV_CAL_FLAG, plan.cal_flag, ext=False)
                self.log("Commit NV 453 written; sending DIAG_CONTROL_F mode=2 (MODE_RESET_F)")
                self.port.control(2, timeout=1.0, allow_timeout=True)
                self.log("Device reset/mode switch issued")
                return "OK"
            self._run("commit", op)

        return self.results
