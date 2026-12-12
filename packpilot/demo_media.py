"""Timestamped, full-frame GIF test source, usable without a media installation."""

from datetime import datetime, timezone
import hashlib
import struct

WIDTH, HEIGHT = 164, 38
DIGITS = (
    "111101101101111",
    "010110010010111",
    "111001111100111",
    "111001011001111",
    "101101111001001",
    "111100111001111",
    "111100111101111",
    "111001010010010",
    "111101111101111",
    "111101111001111",
)
# A small fixed-width LZW stream. A clear code every two pixels keeps each
# code three bits wide, independent of earlier frames (important for crops).
_CLEAR, _END = 4, 5


def _compressed_pixels(pixels):
    data = bytearray()
    bits = count = 0
    for i in range(0, len(pixels), 2):
        group = _CLEAR | (pixels[i] << 3) | (pixels[i + 1] << 6)
        bits |= group << count
        count += 9
        while count >= 8:
            data.append(bits & 255)
            bits >>= 8
            count -= 8
    bits |= _END << count
    data.extend(bits.to_bytes((count + 3 + 7) // 8, "little"))
    return (
        b"".join(
            bytes([len(data[i : i + 255])]) + data[i : i + 255]
            for i in range(0, len(data), 255)
        )
        + b"\0"
    )


def header(source_id):
    color = hashlib.sha256(source_id.encode()).digest()
    palette = bytes(
        [
            12,
            23,
            38,
            235,
            244,
            248,
            60 + color[0] // 2,
            70 + color[1] // 2,
            60 + color[2] // 2,
            255,
            195,
            59,
        ]
    )
    return b"GIF89a" + struct.pack("<HHBBB", WIDTH, HEIGHT, 0x91, 0, 0) + palette


def frame(timestamp_ms):
    utc = datetime.fromtimestamp(timestamp_ms / 1000, timezone.utc)
    stamp = utc.strftime("%H:%M:%S.") + f"{timestamp_ms % 1000:03d}"
    pixels = bytearray(WIDTH * HEIGHT)
    for i, char in enumerate(stamp):
        shape = (
            DIGITS[int(char)]
            if char.isdigit()
            else ("000010000010000" if char == ":" else "000000000000010")
        )
        for idx, value in enumerate(shape):
            if value == "1":
                x = 8 + i * 12 + idx % 3 * 3
                y = 6 + idx // 3 * 3
                for dy in range(3):
                    offset = (y + dy) * WIDTH + x
                    pixels[offset : offset + 3] = b"\1\1\1"
    pos = (timestamp_ms // 50) % (WIDTH - 12)
    for y in range(27, 34):
        offset = y * WIDTH
        pixels[offset : offset + WIDTH] = b"\2" * WIDTH
        pixels[offset + pos : offset + pos + 12] = b"\3" * 12
    desc = b"," + struct.pack("<HHHHB", 0, 0, WIDTH, HEIGHT, 0)
    return desc + b"\2" + _compressed_pixels(pixels)


def timed_frame(delay_cs, image):
    return b"!\xf9\x04\x04" + struct.pack("<H", delay_cs) + b"\0\0" + image


def clip_gif(data, start_offset_ms, end_offset_ms):
    """Include full opaque frames captured inside the authorized half-open interval."""
    header_len = 25
    if (
        len(data) <= header_len
        or data[:6] != b"GIF89a"
        or data[6:13] != struct.pack("<HHBBB", WIDTH, HEIGHT, 0x91, 0, 0)
    ):
        raise ValueError("不支持此 GIF 格式的区间裁剪")
    result = bytearray(data[:header_len])
    offset = header_len
    clock_ms = 0
    descriptor = b"," + struct.pack("<HHHHB", 0, 0, WIDTH, HEIGHT, 0) + b"\x02"
    while offset < len(data) and data[offset] != 0x3B:
        if (
            data[offset : offset + 4] != b"!\xf9\x04\x04"
            or data[offset + 6 : offset + 8] != b"\x00\x00"
            or data[offset + 8 : offset + 8 + len(descriptor)] != descriptor
        ):
            raise ValueError("GIF 帧结构无效")
        delay_cs = int.from_bytes(data[offset + 4 : offset + 6], "little")
        image_at = offset + 8
        offset = image_at + len(descriptor)
        while offset < len(data) and data[offset]:
            offset += 1 + data[offset]
        if offset >= len(data) or not delay_cs:
            raise ValueError("GIF 帧不完整")
        offset += 1
        if start_offset_ms <= clock_ms < end_offset_ms:
            result.extend(
                timed_frame(
                    min(delay_cs, max(1, (end_offset_ms - clock_ms) // 10)),
                    data[image_at:offset],
                )
            )
        clock_ms += delay_cs * 10
    if offset != len(data) - 1 or data[offset : offset + 1] != b";":
        raise ValueError("GIF 文件不完整")
    if len(result) == header_len:
        raise ValueError("授权区间内没有可读画帧")
    result.append(0x3B)
    return bytes(result)
