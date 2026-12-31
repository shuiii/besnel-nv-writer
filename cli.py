"""Command-line interface for the clean-room Qualcomm DIAG NV writer."""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Optional

from diag_protocol import DiagPort, encode_frame, find_diag_ports, open_serial
from writer import OpResult, Writer, WritePlan


def parse_nv_item(value: str) -> int:
    return int(value, 0)


def parse_hex(value: str) -> bytes:
    return bytes.fromhex(value.replace(" ", "").replace(":", ""))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="diag_writer",
        description="Raw Qualcomm DIAG NV writer (replica of QMSL_IMEI&SN Writer V1.4)",
    )
    p.add_argument("--port", "-p", help="DIAG COM port (auto-detect if omitted)")
    p.add_argument("--baud", type=int, default=115200, help="Serial baud rate (default 115200)")
    p.add_argument("--timeout", type=float, default=2.0, help="Response timeout in seconds")
    p.add_argument("--simulate", action="store_true", help="Run against in-memory DIAG device simulator")
    p.add_argument("--gui", action="store_true", help="Launch the GUI")
    p.add_argument("--trace", action="store_true", help="Print raw HDLC frames")
    p.add_argument("--log", dest="result_log", default="result.log", help="Result log path (default result.log)")
    p.add_argument("--no-commit", action="store_true", help="Skip final NV 453 + DIAG_CONTROL_F(2 reset)")
    p.add_argument("--spc", help="Optional 6-digit SPC code to unlock protected NV items before writing (e.g. 000000)")

    g = p.add_argument_group("writer operations")
    g.add_argument("--write-sn", help="Write 14-char ASCII SN to NV 2497")
    g.add_argument("--read-sn", action="store_true", help="Read SN from NV 2497")
    g.add_argument("--write-bsn", help="Write ASCII BSN to NV 6860 (0x1ACC)")
    g.add_argument("--read-bsn", action="store_true", help="Read BSN from NV 6860")
    g.add_argument("--write-imei1", help="Write 15-digit IMEI_1 to EXT NV 550 ctx=0")
    g.add_argument("--read-imei1", action="store_true", help="Read IMEI_1")
    g.add_argument("--write-imei2", help="Write 15-digit IMEI_2 to EXT NV 550 ctx=1")
    g.add_argument("--read-imei2", action="store_true", help="Read IMEI_2")
    g.add_argument("--write-bt", help="Write 12-hex BT address to NV 447 (reversed BCD)")
    g.add_argument("--read-bt", action="store_true", help="Read BT address")
    g.add_argument("--write-mac", help="Write 12-hex WiFi MAC to NV 4678 (straight BCD)")
    g.add_argument("--read-mac", action="store_true", help="Read WiFi MAC")
    g.add_argument("--read-other", action="store_true", help="Read SW/CK version and Cal Flag (NV 2498/2500/2499)")

    g = p.add_argument_group("raw NV / DIAG access")
    g.add_argument("--nv-read", action="append", default=[], metavar="ID", help="Read arbitrary NV item (repeatable)")
    g.add_argument("--nv-write", action="append", default=[], metavar="ID:HEX", help="Write arbitrary NV item")
    g.add_argument("--ext", action="store_true", help="Use NV EXT subsystem (0x4B/0x30) for --nv-*")
    g.add_argument("--context", type=int, default=0, help="NV EXT context (0=slot1, 1=slot2)")
    g.add_argument("--raw", action="append", default=[], metavar="HEX", help="Send raw DIAG payload and print response")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.trace else logging.INFO, format="%(levelname)s %(message)s")

    if args.gui:
        from gui import main as gui_main
        gui_main(simulate=args.simulate)
        return 0

    port: Optional[DiagPort] = None
    sim = None
    try:
        if args.simulate:
            from simulator import DiagSimulator
            sim = DiagSimulator(inject_async=True)
            port = sim.start()
            print("[simulate] in-memory DIAG device active")
        else:
            com = args.port
            if not com:
                candidates = find_diag_ports()
                if not candidates:
                    print("ERROR: no DIAG COM port found; specify --port COMx", file=sys.stderr)
                    return 2
                com = candidates[0]
                print(f"[auto] DIAG port: {com}")
            port = open_serial(com, baudrate=args.baud, timeout=args.timeout)
        if args.trace:
            port.trace = lambda direction, frame: print(f"[{direction}] {frame.hex(' ').upper()}")
        if args.spc:
            port.spc_unlock(args.spc)
            print(f"[spc] SPC unlock OK")

        for raw_hex in args.raw:
            payload = parse_hex(raw_hex)
            rsp = port.transact(payload)
            print(f"RAW TX: {payload.hex().upper()} -> RX: {rsp.hex().upper()}")

        plan = WritePlan(
            write_sn=args.write_sn,
            read_sn=args.read_sn,
            write_bsn=args.write_bsn,
            read_bsn=args.read_bsn,
            write_imei1=args.write_imei1,
            read_imei1=args.read_imei1,
            write_imei2=args.write_imei2,
            read_imei2=args.read_imei2,
            write_bt=args.write_bt,
            read_bt=args.read_bt,
            write_mac=args.write_mac,
            read_mac=args.read_mac,
            read_other=args.read_other,
            commit=not args.no_commit and any(
                [args.write_sn, args.write_bsn, args.write_imei1, args.write_imei2, args.write_bt, args.write_mac]
            ),
            result_log=args.result_log,
        )
        for item in args.nv_read:
            plan.nv_reads.append((parse_nv_item(item), args.ext, args.context))
        for spec in args.nv_write:
            item_s, _, hex_s = spec.partition(":")
            if not hex_s:
                raise ValueError(f"--nv-write expects ID:HEX, got {spec!r}")
            plan.nv_writes.append((parse_nv_item(item_s), parse_hex(hex_s), args.ext, args.context))

        def log_out(msg: str) -> None:
            print(msg)

        writer = Writer(port, log_fn=log_out, result_log=args.result_log)
        results: list[OpResult] = writer.execute(plan)
        for r in results:
            if not r.ok:
                print(f"FAIL {r.key}: {r.message}", file=sys.stderr)
        return 0 if all(r.ok for r in results) else 1
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if port is not None:
            port.close()
        if sim is not None:
            sim.stop()


if __name__ == "__main__":
    raise SystemExit(main())
