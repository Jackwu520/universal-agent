#!/usr/bin/env python3
"""零依赖 PNG 像素差工具（纯 stdlib）。

用途：M1.5 真机测试中为「操作是否产生可见后果」提供旁证。
纪律：pixel_diff == 0 且 UI 内容无变化 ⇒ 必须判 FAIL（见 C2）。

用法：
    python pngdiff.py a.png b.png [--json out.json]
"""

import json
import sys
import zlib

MAGIC = b"\x89PNG\r\n\x1a\n"
CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def read_png(path):
    data = open(path, "rb").read()
    if data[:8] != MAGIC:
        raise ValueError("不是 PNG: %s" % path)
    pos, idat = 8, []
    w = h = bd = ct = None
    interlace = 0
    while pos < len(data):
        ln = int.from_bytes(data[pos:pos + 4], "big")
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w = int.from_bytes(chunk[0:4], "big")
            h = int.from_bytes(chunk[4:8], "big")
            bd, ct = chunk[8], chunk[9]
            interlace = chunk[12]
        elif typ == b"IDAT":
            idat.append(chunk)
        elif typ == b"IEND":
            break
    if bd != 8:
        raise ValueError("仅支持 8bit，实际 %s" % bd)
    if interlace:
        raise ValueError("不支持隔行扫描")
    raw = zlib.decompress(b"".join(idat))
    ch = CHANNELS[ct]
    bpp = ch
    stride = w * bpp
    out = bytearray(h * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        f = raw[p]
        p += 1
        cur = bytearray(raw[p:p + stride])
        p += stride
        if f == 1:                      # Sub
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 255
        elif f == 2:                    # Up
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 255
        elif f == 3:                    # Average
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((a + prev[i]) >> 1)) & 255
        elif f == 4:                    # Paeth
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[i] = (cur[i] + pr) & 255
        elif f != 0:
            raise ValueError("未知 filter %s @row %s" % (f, y))
        out[y * stride:(y + 1) * stride] = cur
        prev = cur
    return w, h, ch, bytes(out)


def diff(a, b):
    wa, ha, ca, da = read_png(a)
    wb, hb, cb, db = read_png(b)
    if (wa, ha, ca) != (wb, hb, cb):
        raise ValueError("尺寸/通道不一致: %s vs %s" % ((wa, ha, ca), (wb, hb, cb)))
    stride = wa * ca
    total = wa * ha
    changed = 0
    minx, miny, maxx, maxy = wa, ha, -1, -1
    for y in range(ha):
        ra = da[y * stride:(y + 1) * stride]
        rb = db[y * stride:(y + 1) * stride]
        if ra == rb:
            continue
        for x in range(wa):
            o = x * ca
            if ra[o:o + ca] != rb[o:o + ca]:
                changed += 1
                if x < minx:
                    minx = x
                if x > maxx:
                    maxx = x
                if y < miny:
                    miny = y
                if y > maxy:
                    maxy = y
    pct = (changed / total * 100.0) if total else 0.0
    return {
        "size": [wa, ha],
        "channels": ca,
        "total_pixels": total,
        "changed_pixels": changed,
        "pixel_diff_percent": round(pct, 4),
        "changed_bbox": [minx, miny, maxx, maxy] if changed else None,
        "identical": changed == 0,
    }


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    r = diff(sys.argv[1], sys.argv[2])
    r["a"], r["b"] = sys.argv[1], sys.argv[2]
    print(json.dumps(r, ensure_ascii=False, indent=2))
    if "--json" in sys.argv:
        out = sys.argv[sys.argv.index("--json") + 1]
        with open(out, "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
