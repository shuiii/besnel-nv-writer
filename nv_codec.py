"""Value codecs reconstructed from QMSL_IMEI&SN Writer V1.4 (20141026).

All functions operate on plain bytes/strings; no QMSL runtime needed.
"""

from __future__ import annotations

import re

HEX_DIGITS = "0123456789ABCDEF"
IMEI_RE = re.compile(r"^[0-9]{15}$")
HEX12_RE = re.compile(r"^[0-9a-fA-F]{12}$")

# NV item IDs used by the original tool (decoded from the QMSL call sites)
NV_SN_IMEI = 0x0226        # 550  - EXT NV, 9 bytes, context 0/1 (IMEI_1/IMEI_2)
NV_BT_ADDR = 0x01BF        # 447  - 6 bytes, reversed BCD
NV_WIFI_MAC = 0x1246       # 4678 - 6 bytes, straight BCD
NV_FACTORY_DATA_1 = 0x09C1 # 2497 - 32 bytes ASCII serial number
NV_FACTORY_DATA_2 = 0x09C2 # 2498 - 64 bytes SW version
NV_FACTORY_DATA_3 = 0x09C3 # 2499 - 64 bytes calibration flag (tool label)
NV_FACTORY_DATA_4 = 0x09C4 # 2500 - 64 bytes CK version (tool label)
NV_CAL_FLAG = 0x01C5       # 453  - 1 byte committed on finish
NV_BSN = 6860              # 0x1ACC - BSN, ASCII zero-padded (32 bytes)


class CodecError(ValueError):
    pass


def convert_imei(imei: str) -> bytes:
    """Encode a 15-digit IMEI/SN into the 9-byte Qualcomm NV 550 layout.

    Original ConvertIMEI (0x407238):
        out[0] = 0x08
        out[1] = (d[0] << 4) | 0x0A
        out[2 + k] = (d[2k+2] << 4) | d[2k+1], k = 0..6
    """
    s = imei.strip()
    if not IMEI_RE.match(s):
        raise CodecError(f"IMEI/SN must be exactly 15 digits, got {s!r}")
    d = [int(c) for c in s]
    out = bytearray(9)
    out[0] = 0x08
    out[1] = (d[0] << 4) | 0x0A
    for k in range(7):
        out[2 + k] = (d[2 * k + 2] << 4) | d[2 * k + 1]
    return bytes(out)


def convert_imei_rev(buf: bytes) -> str:
    """Decode 9-byte NV 550 payload back into a 15-digit IMEI/SN (0x4072b8)."""
    if len(buf) < 8:
        raise CodecError(f"NV 550 payload too short: {len(buf)} bytes")
    digits = [str((buf[1] >> 4) & 0x0F)]
    for k in range(2, 9):
        digits.append(str(buf[k] & 0x0F))
        digits.append(str(buf[k] >> 4))
    return "".join(digits)


def hex12_to_bcd6(hexstr: str, *, reverse: bool = False) -> bytes:
    """Encode 12 hex chars into 6 BCD bytes; reverse pairs for BT NV 447."""
    s = hexstr.strip().upper()
    if not HEX12_RE.match(s):
        raise CodecError(f"address must be 12 hex digits, got {hexstr!r}")
    out = bytearray(int(s[i:i + 2], 16) for i in range(0, 12, 2))
    if reverse:
        out[0:6] = out[5::-1]
    return bytes(out)


def bcd6_to_hex12(data: bytes) -> str:
    """Decode 6 BCD bytes into 12 uppercase hex chars (0x40781c / 0x4079d0)."""
    if len(data) < 6:
        raise CodecError(f"BCD payload too short: {len(data)} bytes")
    return "".join(f"{b:02X}" for b in data[:6])


def encode_bt(hexstr: str) -> bytes:
    """BT address -> NV 447 (reversed BCD pairs)."""
    return hex12_to_bcd6(hexstr, reverse=True)


def decode_bt(data: bytes) -> str:
    """NV 447 -> BT address (reversed BCD pairs).

    Always slice the leading 6 bytes first: real modems return a full 128-byte
    item_data field padded with zeros.
    """
    return bcd6_to_hex12(data[:6][::-1])


def encode_mac(hexstr: str) -> bytes:
    """WiFi MAC -> NV 4678 (straight BCD pairs)."""
    return hex12_to_bcd6(hexstr, reverse=False)


def decode_mac(data: bytes) -> str:
    """NV 4678 -> WiFi MAC."""
    return bcd6_to_hex12(data)


def encode_sn_ascii(sn: str, size: int = 32) -> bytes:
    """SN -> NV 2497 zero-padded ASCII field."""
    raw = sn.strip().encode("ascii")
    if len(raw) > size:
        raise CodecError(f"SN too long ({len(raw)} > {size})")
    return raw + bytes(size - len(raw))


def decode_ascii(data: bytes) -> str:
    """Decode a fixed-size NV ASCII/NUL field."""
    return data.split(b"\x00", 1)[0].decode("ascii", errors="replace")
