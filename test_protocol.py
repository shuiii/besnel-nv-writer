"""Unit and integration tests for the clean-room DIAG NV writer."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest

from diag_protocol import (
    CMD_CONTROL_F,
    CMD_NV_READ_F,
    CMD_NV_WRITE_F,
    CMD_SUBSYS_CMD_F,
    DiagError,
    FrameDecoder,
    build_control,
    build_nv_read,
    build_nv_read_ext,
    build_nv_write,
    build_nv_write_ext,
    crc16_x25,
    decode_frame,
    encode_frame,
    escape,
    unescape,
)
from nv_codec import (
    convert_imei,
    convert_imei_rev,
    decode_ascii,
    decode_bt,
    decode_mac,
    encode_bt,
    encode_mac,
    encode_sn_ascii,
)
from simulator import DiagSimulator
from writer import Writer, WritePlan


class TestCrcAndFraming(unittest.TestCase):
    def test_crc16_x25_vector(self):
        self.assertEqual(crc16_x25(b"123456789"), 0x906E)

    def test_escape_roundtrip(self):
        raw = bytes([0x00, 0x7E, 0x7D, 0x11, 0x5E, 0x5D, 0x7E])
        self.assertEqual(unescape(escape(raw)), raw)
        self.assertIn(0x7D, escape(raw))

    def test_frame_roundtrip(self):
        payload = bytes([0x27, 0x26, 0x02, 0x7E, 0x7D, 0x08, 0x0A, 0x9A])
        frame = encode_frame(payload)
        # QMSL wire format: trailing 0x7E terminator only, no leading 0x7E.
        self.assertNotEqual(frame[0], 0x7E)
        self.assertEqual(frame[-1], 0x7E)
        self.assertEqual(decode_frame(frame), payload)
        self.assertEqual(decode_frame(encode_frame(payload, leading_flag=True)), payload)

    def test_streaming_decoder_with_garbage_and_async(self):
        decoder = FrameDecoder()
        f1 = encode_frame(bytes([0x1C, 0x00, 0x00]))
        f2 = encode_frame(bytes([0x26, 0x26, 0x02, 0x00, 0x00, 0x00, 0x00]))
        # Leading 0x7E terminates the noise segment; subsequent frames use terminator-only framing.
        # FrameDecoder emits candidate segments; decode_frame (CRC) filters non-frame noise.
        stream = b"\xff\x01garbage\x7e" + f1 + f2[:-1]
        decoded = []
        for raw in decoder.feed(stream):
            try:
                decoded.append(decode_frame(raw))
            except DiagError:
                pass
        self.assertEqual(decoded, [bytes([0x1C, 0x00, 0x00])])
        decoded2 = []
        for raw in decoder.feed(f2[-1:]):
            try:
                decoded2.append(decode_frame(raw))
            except DiagError:
                pass
        self.assertEqual(decoded2, [bytes([0x26, 0x26, 0x02, 0x00, 0x00, 0x00, 0x00])])

    def test_decoder_accepts_leading_flag_frames_too(self):
        decoder = FrameDecoder()
        a = encode_frame(bytes([0x26, 0x26, 0x02]), leading_flag=True)
        b = encode_frame(bytes([0x26, 0x27, 0x02]), leading_flag=True)
        # Stream of shared-flag HDLC: 7E body_a 7E body_b 7E
        frames = decoder.feed(a + b[1:])
        self.assertEqual([decode_frame(f) for f in frames], [bytes([0x26, 0x26, 0x02]), bytes([0x26, 0x27, 0x02])])

    def test_bad_crc_detected(self):
        frame = bytearray(encode_frame(bytes([0x26, 0x26, 0x02])))
        frame[3] ^= 0x01
        with self.assertRaises(DiagError):
            decode_frame(bytes(frame))

    def test_diagport_reads_frame_delivered_in_tiny_chunks(self):
        # Regression: multi-read frames must never re-feed previously read bytes.
        import queue
        from diag_protocol import DiagPort

        class ChunkedStream:
            timeout = 0.05

            def __init__(self, chunks):
                self._q = queue.Queue()
                for c in chunks:
                    self._q.put(c)

            def write(self, data):
                # Push fragmented response (1-2 byte chunks, includes escaped bytes if any)
                rsp = encode_frame(bytes.fromhex("26 2602") + b"\x7e\x7d\x01\x02" * 25 + b"\x00\x00")
                for i in range(0, len(rsp), 2):
                    self._q.put(rsp[i:i + 2])
                return len(data)

            def read(self, n):
                try:
                    return self._q.get(timeout=self.timeout)
                except queue.Empty:
                    return b""

            def reset_input_buffer(self):
                pass

            def close(self):
                pass

        port = DiagPort(ChunkedStream([]), timeout=0.3, retries=0)
        r = port.nv_read(0x0226)
        self.assertEqual(r.status, 0)
        self.assertEqual(r.data[:5], b"\x7e\x7d\x01\x02\x7e"[:5])


class TestPacketBuilders(unittest.TestCase):
    def test_legacy_nv_read(self):
        self.assertEqual(build_nv_read(0x0226), bytes([0x26, 0x26, 0x02]))

    def test_legacy_nv_write(self):
        pkt = build_nv_write(0x09C1, b"ABC")
        self.assertEqual(len(pkt), 3 + 128)
        self.assertEqual(pkt[:6], bytes([0x27, 0xC1, 0x09, 0x41, 0x42, 0x43]))
        self.assertEqual(pkt[6:], bytes(125))

    def test_ext_nv_read(self):
        # Official nvdiag.h: 4-byte subsys header + item u16 + context u16 = 8 bytes (no extra pad)
        self.assertEqual(build_nv_read_ext(0x0226, 0), bytes.fromhex("4B30010026020000"))
        self.assertEqual(build_nv_read_ext(0x0226, 1), bytes.fromhex("4B30010026020100"))

    def test_ext_nv_write(self):
        pkt = build_nv_write_ext(0x0226, b"\x08\x0A", 1)
        self.assertEqual(len(pkt), 8 + 128)
        self.assertEqual(pkt[:10], bytes.fromhex("4B30020026020100") + bytes.fromhex("080A"))
        self.assertEqual(pkt[10:], bytes(126))

    def test_control(self):
        self.assertEqual(build_control(2), bytes([0x29, 0x02]))


class TestCodecs(unittest.TestCase):
    def test_convert_imei_known_vector(self):
        # Qualcomm NV 550 IMEI sample from public NV_UE_IMEI_I documentation
        self.assertEqual(convert_imei("954091051099226"), bytes.fromhex("089A45900115902962"))

    def test_convert_imei_roundtrip(self):
        for imei in ("868396069553637", "123456789012345", "954091051099226"):
            self.assertEqual(convert_imei_rev(convert_imei(imei)), imei)

    def test_convert_imei_rejects_bad_length(self):
        with self.assertRaises(ValueError):
            convert_imei("12345")

    def test_bt_and_mac_codecs(self):
        bt = "DE1234567890"
        self.assertEqual(encode_bt(bt), bytes.fromhex("9078563412DE"))
        self.assertEqual(decode_bt(encode_bt(bt)), bt)
        mac = "1234567890AB"
        self.assertEqual(encode_mac(mac), bytes.fromhex("1234567890AB"))
        self.assertEqual(decode_mac(encode_mac(mac)), mac)

    def test_sn_ascii(self):
        data = encode_sn_ascii("12345678901234")
        self.assertEqual(len(data), 32)
        self.assertEqual(decode_ascii(data), "12345678901234")


class TestSimulatorWorkflow(unittest.TestCase):
    def test_full_workflow(self):
        sim = DiagSimulator(inject_async=True)
        port = sim.start()
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        try:
            plan = WritePlan(
                write_sn="12345678901234",
                read_sn=True,
                write_imei1="868396069553637",
                read_imei1=True,
                write_imei2="954091051099226",
                read_imei2=True,
                write_bt="DE1234567890",
                read_bt=True,
                write_mac="1234567890AB",
                read_mac=True,
                read_other=True,
                nv_reads=[(0x0226, True, 0)],
                nv_writes=[(0x1AAC, b"\x01\x00\x00\x00", False, 0)],
                commit=True,
                result_log=tmp.name,
            )
            results = Writer(port, result_log=tmp.name).execute(plan)
            self.assertTrue(all(r.ok for r in results), [r for r in results if not r.ok])
            by_key = {r.key: r.value for r in results}
            self.assertEqual(by_key["read_sn"], "12345678901234")
            self.assertEqual(by_key["read_imei1"], "868396069553637")
            self.assertEqual(by_key["read_imei2"], "954091051099226")
            self.assertEqual(by_key["read_bt"], "DE1234567890")
            self.assertEqual(by_key["read_mac"], "1234567890AB")
            self.assertEqual(sim.nv[(0x0226, True, 0)], convert_imei("868396069553637"))
            self.assertEqual(sim.nv[(0x0226, True, 1)], convert_imei("954091051099226"))
            self.assertEqual(sim.nv[(0x1AAC, False, 0)][:4], b"\x01\x00\x00\x00")
            self.assertEqual(sim.control_modes, [2])
            with open(tmp.name, encoding="utf-8") as fh:
                log = fh.read()
            self.assertIn("SupportsDiag = 1", log)
            self.assertIn("IMEI Write Status: PASS", log)
        finally:
            port.close()
            sim.stop()
            os.unlink(tmp.name)

    def test_read_only_status(self):
        sim = DiagSimulator(read_only={0x0226})
        port = sim.start()
        try:
            with self.assertRaises(DiagError) as ctx:
                port.nv_write(0x0226, b"\x00" * 9, ext=True)
            self.assertEqual(ctx.exception.nv_status, 7)
        finally:
            port.close()
            sim.stop()

    def test_bad_cmd_error_code_0x13(self):
        sim = DiagSimulator()
        port = sim.start()
        try:
            with self.assertRaises(DiagError) as ctx:
                port.transact(bytes([0x99]), expect_cmd=0x99)
            self.assertIn("0x13", str(ctx.exception))
        finally:
            port.close()
            sim.stop()

    def test_bt_decode_on_full_128_byte_response(self):
        # Firmware pads item_data to 128 bytes; BT codec must ignore trailing zeros.
        data = encode_bt("DE1234567890") + bytes(122)
        self.assertEqual(decode_bt(data), "DE1234567890")

    def test_unallocated_nv_status_5_has_clear_hint(self):
        sim = DiagSimulator(unallocated_status=5)
        port = sim.start()
        try:
            with self.assertRaises(DiagError) as ctx:
                port.nv_read(0x0226, ext=True, context=0)
            self.assertEqual(ctx.exception.nv_status, 5)
            self.assertIn("NV_NOTACTIVE_S", str(ctx.exception))
            # After writing, the item becomes active and read returns status 0.
            port.nv_write(0x0226, convert_imei("868396069553637"), ext=True, context=0)
            r = port.nv_read(0x0226, ext=True, context=0)
            self.assertEqual(r.status, 0)
            self.assertEqual(convert_imei_rev(r.data), "868396069553637")
        finally:
            port.close()
            sim.stop()

    def test_bsn_write_and_read_nv6860(self):
        sim = DiagSimulator()
        port = sim.start()
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        try:
            results = Writer(port, result_log=tmp.name).execute(
                WritePlan(write_bsn="BESNEL12345678", result_log=tmp.name)
            )
            self.assertTrue(results[0].ok, results[0].message)
            results = Writer(port, result_log=tmp.name).execute(WritePlan(read_bsn=True, result_log=tmp.name))
            self.assertTrue(results[0].ok, results[0].message)
            self.assertEqual(results[0].key, "read_bsn")
            self.assertEqual(results[0].value, "BESNEL12345678")
        finally:
            port.close()
            sim.stop()
            os.unlink(tmp.name)

    def test_cal_flag_other_reads_nv2499(self):
        sim = DiagSimulator()
        sim.nv[(2499, False, 0)] = b"CAL_OK\x00"
        port = sim.start()
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        try:
            results = Writer(port, result_log=tmp.name).execute(WritePlan(read_other=True, result_log=tmp.name))
            cal = [r for r in results if r.key == "read_cal_flag"][0]
            self.assertTrue(cal.ok, cal.message)
            self.assertEqual(cal.value, "CAL_OK")
        finally:
            port.close()
            sim.stop()
            os.unlink(tmp.name)

    def test_spc_unlock(self):
        sim = DiagSimulator()
        port = sim.start()
        try:
            port.spc_unlock("000000")
            with self.assertRaises(DiagError):
                port.spc_unlock("123456")
        finally:
            port.close()
            sim.stop()

    def test_commit_uses_legacy_nv453_and_tolerates_reset_silence(self):
        sim = DiagSimulator(silent_on_reset=True)
        port = sim.start()
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        try:
            results = Writer(port, result_log=tmp.name).execute(WritePlan(commit=True, result_log=tmp.name))
            self.assertTrue(results and all(r.ok for r in results), results)
            self.assertEqual(sim.nv[(0x01C5, False, 0)], b"\x00")
            self.assertEqual(sim.control_modes, [2])
        finally:
            port.close()
            sim.stop()
            os.unlink(tmp.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
