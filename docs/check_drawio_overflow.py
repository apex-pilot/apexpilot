# -*- coding: utf-8 -*-
"""用与生成脚本同一套系统字体度量，复核每一行是否真的放得下（宽/高）"""
import xml.etree.ElementTree as ET, re, sys
from PIL import ImageFont

try:
    F_CN = ImageFont.truetype("/System/Library/Fonts/PingFang.ttc", 100, index=2)
except Exception:
    F_CN = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 100)
F_EN = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 100)
EM = 100.0
NBSP = "\u00a0"


def tw(s, fs):
    w = 0.0
    for tok in re.findall(r"[A-Za-z0-9_\-./\[\]()+#@:=*'\"~<>,;!?]+|[ \t]+|.", s, re.S):
        f = F_CN if (tok and ord(tok[0]) >= 0x2E80) else F_EN
        w += f.getlength(tok) * fs / EM
    return w


def fs_of(st, d=12):
    m = re.search(r"fontSize=(\d+)", st or "")
    return int(m.group(1)) if m else d


root = ET.parse(sys.argv[1]).getroot()
bad = 0
for d in root:
    model = d[0]
    for c in model.iter("mxCell"):
        if c.get("vertex") != "1":
            continue
        st = c.get("style") or ""
        val = c.get("value") or ""
        if not val.strip():
            continue
        g = c.find("mxGeometry")
        x, y, w, h = (float(g.get(k) or 0) for k in ("x", "y", "width", "height"))
        if w <= 0 or w > 3000:
            continue
        f = fs_of(st)
        lines = val.replace("&lt;br&gt;", "\n").replace("<br>", "\n").split("\n")
        maxw = max((tw(ln, f) for ln in lines), default=0)
        need_h = len(lines) * f * 1.32 + 4
        prob = []
        if maxw > w - 8:
            prob.append("宽 %.0f > 可用 %.0f" % (maxw, w - 8))
        if need_h > h:
            prob.append("高 %.0f > %.0f (%d 行 × %dpx)" % (need_h, h, len(lines), f))
        if prob:
            bad += 1
            print("[超出] %-16s %s | %s" % (d.get("name")[:16], "; ".join(prob),
                                          val.replace("&lt;br&gt;", " / ").replace(NBSP, "·")[:64]))
print("\n=== 共 %d 处可能溢出 ===" % bad)
