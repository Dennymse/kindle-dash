#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kindle 信息屏渲染器（默认 758x1024，8bit 灰度 PNG，适配 Paperwhite 1/2）
================================================
内容：公历日期 / 星期 / 农历 / 干支 / 节气 / 节日 / 黄历宜忌 / 实时天气 / 未来三天

用法：
    python render.py                       # 生成 dash.png（758x1024）
    python render.py --w 600 --h 800       # 其他机型
    python render.py --city 上海 --lat 31.2304 --lon 121.4737
    python render.py --mock                # 离线假数据，调版面用
    python render.py --serve --port 8099   # 起 HTTP 服务：/dash.png /health

依赖：pip install pillow cnlunar
"""

import argparse
import io
import json
import math
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

HERE = Path(__file__).resolve().parent

# 设计基准：600x800。实际画布按 --w/--h 等比放大，所有坐标/字号都乘这个系数。
BASE_W, BASE_H = 600, 800
W, H = 758, 1024

FONT_CANDIDATES = {
    "regular": [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyh.ttf",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ],
    "bold": [
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    ],
}
_font_cache = {}


def font(size, bold=False):
    key = (size, bold)
    if key in _font_cache:
        return _font_cache[key]
    paths = FONT_CANDIDATES["bold" if bold else "regular"] + FONT_CANDIDATES["regular"]
    for p in paths:
        if Path(p).exists():
            try:
                f = ImageFont.truetype(p, size)
                _font_cache[key] = f
                return f
            except Exception:
                continue
    f = ImageFont.load_default()
    _font_cache[key] = f
    return f


# --------------------------------------------------------------------------
# 黄历（cnlunar）
# --------------------------------------------------------------------------
def _as_list(v):
    if v is None:
        return []
    if isinstance(v, str):
        return [x for x in v.replace("，", ",").replace("、", ",").split(",") if x.strip()]
    try:
        return [str(x) for x in v]
    except TypeError:
        return [str(v)]


def get_almanac(dt):
    # 同一公历日的宜忌必须一致：统一按当天 12:00 计算，避免不同时辰出不同结果
    dt = dt.replace(hour=12, minute=0, second=0, microsecond=0)
    out = {"lunar": "", "ganzhi": "", "zodiac": "", "term": "", "festival": "",
           "yi": [], "ji": [], "level": "", "ok": False}
    try:
        import cnlunar
    except Exception:
        return out
    try:
        a = cnlunar.Lunar(dt, godType="8char")
    except Exception:
        return out

    def g(*names, default=""):
        for n in names:
            v = getattr(a, n, None)
            if v:
                return v
        return default

    out["lunar"] = f"{g('lunarMonthCn')}{g('lunarDayCn')}"
    out["ganzhi"] = " ".join(x for x in [g("year8Char"), g("month8Char"), g("day8Char")] if x)
    out["zodiac"] = str(g("chineseYearZodiac"))
    term = str(g("todaySolarTerms"))
    out["term"] = "" if term in ("无", "None") else term
    out["level"] = str(g("todayLevelName"))
    out["yi"] = _as_list(getattr(a, "goodThing", []))
    out["ji"] = _as_list(getattr(a, "badThing", []))

    fest = []
    for meth in ("get_legalHolidays", "get_otherLunarHolidays", "get_otherHolidays"):
        try:
            v = getattr(a, meth)()
        except Exception:
            continue
        for item in _as_list(v):
            if item and item not in fest:
                fest.append(item)
    out["festival"] = " ".join(fest[:2])

    # 下一节气（cnlunar 不同版本字段形态不同，全部做防御式取值）
    try:
        nt = getattr(a, "nextSolarTerm", None)
        ntd = getattr(a, "nextSolarTermDate", None)
        if nt and str(nt) not in ("无", "None"):
            out["next_term"] = str(nt)
            if isinstance(ntd, (tuple, list)) and len(ntd) >= 3:
                out["next_term_date"] = f"{ntd[1]}月{ntd[2]}日"
            elif ntd:
                out["next_term_date"] = str(ntd)
    except Exception:
        pass

    out["ok"] = True
    return out


# --------------------------------------------------------------------------
# 天气（Open-Meteo）
# --------------------------------------------------------------------------
WMO = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴", 45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨", 56: "冻毛毛雨", 57: "冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "米雪",
    80: "阵雨", 81: "强阵雨", 82: "暴雨", 85: "阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷暴伴冰雹",
}
WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def get_weather(lat, lon, timeout=15):
    last = None
    for attempt in range(3):
        r = _get_weather_once(lat, lon, timeout)
        if r.get("ok"):
            return r
        last = r
        time.sleep(2 + attempt * 3)
    return last


def _get_weather_once(lat, lon, timeout=15):
    q = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,"
                   "weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min",
        "timezone": "Asia/Shanghai",
        "forecast_days": "6",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            raw = json.loads(r.read().decode("utf-8"))
        cur, daily = raw["current"], raw["daily"]
        days = []
        for i in range(len(daily["time"])):
            d = datetime.strptime(daily["time"][i], "%Y-%m-%d")
            days.append({
                "label": "今天" if i == 0 else ("明天" if i == 1 else ("后天" if i == 2 else WEEK[d.weekday()])),
                "md": f"{d.month}/{d.day}",
                "code": daily["weather_code"][i],
                "text": WMO.get(daily["weather_code"][i], "—"),
                "tmin": round(daily["temperature_2m_min"][i]),
                "tmax": round(daily["temperature_2m_max"][i]),
            })
        return {"ok": True, "temp": round(cur["temperature_2m"]),
                "feels": round(cur["apparent_temperature"]),
                "humidity": round(cur["relative_humidity_2m"]),
                "wind": round(cur["wind_speed_10m"]),
                "text": WMO.get(cur["weather_code"], "—"),
                "days": days, "ts": time.time()}
    except Exception as e:
        return {"ok": False, "error": str(e)[:60], "days": [], "ts": time.time()}


_W_CACHE = {"data": None, "ts": 0}


def weather_cached(lat, lon, ttl=900):
    now = time.time()
    if _W_CACHE["data"] and now - _W_CACHE["ts"] < ttl:
        return _W_CACHE["data"]
    w = get_weather(lat, lon)
    if w["ok"] or not _W_CACHE["data"]:
        _W_CACHE["data"] = w
        _W_CACHE["ts"] = now
    return _W_CACHE["data"]


# --------------------------------------------------------------------------
# 排版（所有尺寸都以 600x800 为基准，再按 S/SY 放大）
# --------------------------------------------------------------------------
def text_w(draw, s, f):
    box = draw.textbbox((0, 0), s, font=f)
    return box[2] - box[0], box[3] - box[1]


def wrap_items(draw, items, f, max_w, max_lines=3):
    lines, cur = [], ""
    for it in items:
        piece = it if not cur else "、" + it
        if text_w(draw, cur + piece, f)[0] <= max_w:
            cur += piece
        else:
            if cur:
                lines.append(cur)
            cur = it
            if len(lines) >= max_lines - 1:
                break
    if cur:
        lines.append(cur)
    return lines[:max_lines]


def draw_label(draw, x, y, ch, f, h_px):
    box = draw.textbbox((0, 0), ch, font=f)
    w, h = box[2] - box[0], box[3] - box[1]
    pad_x, pad_y = int(8 * h_px / 40), int(4 * h_px / 40)
    draw.rectangle([x, y, x + w + pad_x * 2, y + h_px + pad_y * 2], fill=0)
    draw.text((x + pad_x - box[0], y + pad_y - box[1]), ch, font=f, fill=255)
    return w + pad_x * 2


# --------------------------------------------------------------------------
# 简笔天气图标（灰度线稿，按 size 等比缩放）
# --------------------------------------------------------------------------
def draw_weather_icon(d, x, y, size, code, lw):
    """实心剪影风格，小尺寸也清楚。"""
    scale = size / 100.0

    def P(v):
        return max(1, int(v * scale))

    code = int(code or 0)
    cx, cy = x + size // 2, y + size // 2

    def sun(px, py, r):
        d.ellipse([px - r, py - r, px + r, py + r], outline=0, width=lw)
        for i in range(8):
            a = math.pi * 2 * i / 8
            d.line([px + int((r + P(4)) * math.cos(a)), py + int((r + P(4)) * math.sin(a)),
                    px + int((r + P(13)) * math.cos(a)), py + int((r + P(13)) * math.sin(a))],
                   fill=0, width=lw)

    def cloud(px, py, sc=1.0):
        r = int(P(18) * sc)
        d.ellipse([px - 2 * r, py - int(0.9 * r), px, py + r], fill=0)
        d.ellipse([px - int(1.05 * r), py - int(1.55 * r), px + int(1.05 * r), py + int(0.75 * r)], fill=0)
        d.ellipse([px, py - int(0.9 * r), px + 2 * r, py + r], fill=0)
        d.rectangle([px - 2 * r, py, px + 2 * r, py + r], fill=0)
        return r

    def rain(px, py, sc=1.0, slant=0):
        r = cloud(px, py, sc)
        for i in range(3):
            bx = px - r + i * r
            d.line([bx, py + r + P(4), bx - P(5) * slant, py + r + P(15)], fill=0, width=lw)

    def snow(px, py, sc=1.0):
        r = cloud(px, py, sc)
        for i in range(3):
            bx = px - r + i * r
            by = py + r + P(10)
            k = P(4)
            d.line([bx - k, by, bx + k, by], fill=0, width=lw)
            d.line([bx, by - k, bx, by + k], fill=0, width=lw)
            d.line([bx - k, by - k, bx + k, by + k], fill=0, width=lw)
            d.line([bx - k, by + k, bx + k, by - k], fill=0, width=lw)

    if code == 0:
        sun(cx, cy, P(21))
    elif code in (1, 2):
        sun(cx + P(11), cy - P(12), P(14))
        cloud(cx - P(3), cy + P(9), 0.95)
    elif code == 3:
        cloud(cx, cy - P(5), 1.0)
    elif code in (45, 48):
        cloud(cx, cy - P(10), 1.0)
        d.line([x + P(8), cy + P(22), x + size - P(8), cy + P(22)], fill=0, width=lw)
        d.line([x + P(18), cy + P(32), x + size - P(18), cy + P(32)], fill=0, width=lw)
    elif code in (71, 73, 75, 77, 85, 86):
        snow(cx, cy - P(8), 1.0)
    elif code in (95, 96, 99):
        r = cloud(cx, cy - P(10), 1.0)
        bx, by = cx, cy + P(12)
        d.line([bx, by, bx - P(7), by + P(10), bx + P(1), by + P(10), bx - P(6), by + P(22)],
               fill=0, width=lw, joint="curve")
    elif code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        rain(cx, cy - P(8), 1.0, 0 if code in (51, 53, 55, 61, 63, 65) else 1)
    else:
        cloud(cx, cy - P(5), 1.0)


QUOTES = [
    ("人生如逆旅，我亦是行人。", "苏轼"),
    ("Stay hungry, stay foolish.", "Steve Jobs"),
    ("且将新火试新茶，诗酒趁年华。", "苏轼"),
    ("Simplicity is the ultimate sophistication.", "Da Vinci"),
    ("一蓑烟雨任平生。", "苏轼"),
    ("Not all those who wander are lost.", "Tolkien"),
    ("采菊东篱下，悠然见南山。", "陶渊明"),
    ("The best way out is always through.", "Robert Frost"),
    ("知足知不足，有为有不为。", "冰心"),
    ("This too shall pass.", "Persian proverb"),
    ("不乱于心，不困于情。", "丰子恺"),
    ("What we think, we become.", "Buddha"),
    ("生活明朗，万物可爱。", "汪曾祺"),
    ("The unexamined life is not worth living.", "Socrates"),
    ("凡是过往，皆为序章。", "莎士比亚"),
    ("Little things make big days.", "Unknown"),
]


def _lcg(seed):
    x = (int(seed) * 1103515245 + 12345) & 0x7FFFFFFF
    while True:
        x = (x * 1103515245 + 12345) & 0x7FFFFFFF
        yield x / 0x7FFFFFFF


def draw_art(d, x0, y0, w, h, seed, lw):
    """按日期生成的高对比插画：6 个族，参数由日期决定，多年不重复。"""
    import math as _m
    rnd = _lcg(seed)
    fam = int(seed) % 6

    def rv(a, b):
        return a + next(rnd) * (b - a)

    if fam == 0:      # 日出山峦
        d.ellipse([x0 + int(w * 0.58), y0 + int(h * 0.10),
                   x0 + int(w * 0.86), y0 + int(h * 0.38)], fill=0)
        for k, shade in ((0, 0), (1, 120), (2, 210)):
            base = y0 + h - int(k * h * 0.06)
            pts = [(x0, base)]
            n = 3
            for i in range(n):
                px = x0 + int((i + 0.5) * w / n)
                py = base - int(h * (0.30 + next(rnd) * 0.25))
                pts.append((px, py))
            pts += [(x0 + w, base), (x0 + w, y0 + h), (x0, y0 + h)]
            d.polygon(pts, fill=shade)

    elif fam == 1:    # 城市天际线
        n = 6 + int(next(rnd) * 4)
        gap = max(3, w // (n * 4))
        bw = max(8, (w - gap * (n + 1)) // n)
        for i in range(n):
            bh = int(rv(0.25, 0.85) * h)
            px = x0 + gap + i * (bw + gap)
            top = y0 + h - bh
            d.rectangle([px, top, px + bw, y0 + h], fill=0)
            rows = max(1, bh // 18)
            for r in range(rows):
                for c in range(2):
                    wx = px + 3 + c * (bw // 2)
                    wy = top + 6 + r * 16
                    if wy + 6 < y0 + h and wx + 4 < px + bw:
                        d.rectangle([wx, wy, wx + 4, wy + 6], fill=255)

    elif fam == 2:    # 同心圆
        cx, cy = x0 + int(rv(0.35, 0.65) * w), y0 + int(rv(0.35, 0.65) * h)
        for i in range(6):
            r = int((6 - i) * min(w, h) / 13)
            shade = 0 if i % 2 == 0 else 255
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=shade, outline=0, width=lw)

    elif fam == 3:    # 波浪带
        bands = 4
        for k in range(bands):
            amp = h * rv(0.05, 0.12)
            base = y0 + int((k + 1) * h / (bands + 1))
            period = w / rv(1.2, 2.2)
            phase = rv(0, 6.28)
            pts = []
            for i in range(0, w + 1, 5):
                pts.append((x0 + i, base + int(amp * _m.sin(2 * _m.pi * i / period + phase))))
            shade = 0 if k % 2 == 0 else 150
            d.line(pts, fill=shade, width=max(2, lw + 1), joint="curve")

    elif fam == 4:    # 树林
        d.rectangle([x0, y0 + h - 6, x0 + w, y0 + h], fill=0)
        n = 4 + int(next(rnd) * 3)
        for i in range(n):
            cx = x0 + int((i + 0.5) * w / n)
            tw_ = int(rv(0.10, 0.16) * w)
            th = int(rv(0.35, 0.62) * h)
            base = y0 + h - 6
            for layer in range(2):
                dy = int(layer * th * 0.28)
                half = tw_ // 2 - int(layer * tw_ * 0.12)
                d.polygon([(cx - half, base - dy), (cx + half, base - dy),
                           (cx, base - th)], fill=0)
            d.rectangle([cx - 3, base - 10, cx + 3, base], fill=0)

    else:             # 点阵渐变
        cols, rows = 9, 7
        for i in range(cols):
            for j in range(rows):
                px = x0 + int((i + 0.5) * w / cols)
                py = y0 + int((j + 0.5) * h / rows)
                r = int((1 - j / (rows - 1.0)) * min(w / cols, h / rows) * 0.42)
                if r > 0:
                    d.ellipse([px - r, py - r, px + r, py + r], fill=0)


CACHE_DIR = HERE / "cache"
QUOTE_CACHE = CACHE_DIR / "quote.json"


def _http_get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "kindle-dash/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _read_quote_cache(day):
    try:
        j = json.loads(QUOTE_CACHE.read_text(encoding="utf-8"))
        if j.get("date") == day and j.get("t"):
            return j["t"], j.get("a", ""), True
    except Exception:
        pass
    return None


_QUOTES = None


def load_quotes():
    """优先读同目录 quotes.json（本地大句库），失败则用内置兜底。"""
    global _QUOTES
    if _QUOTES is not None:
        return _QUOTES
    try:
        data = json.loads((HERE / "quotes.json").read_text(encoding="utf-8"))
        out = [(d["t"], d.get("a", "")) for d in data if d.get("t")]
        if out:
            _QUOTES = out
            return _QUOTES
    except Exception:
        pass
    _QUOTES = QUOTES
    return _QUOTES


def daily_quote(dt):
    """一天一句：优先读当天缓存，没有就联网取一条并缓存；失败才用本地池。"""
    day = dt.strftime("%Y-%m-%d")

    hit = _read_quote_cache(day)
    if hit:
        return hit[0], hit[1]

    for attempt in range(2):
        try:
            raw = _http_get("https://v1.hitokoto.cn/?encode=json&c=i&c=k&c=d", timeout=10)
            j = json.loads(raw.decode("utf-8"))
            t = (j.get("hitokoto") or "").strip()
            a = (j.get("from_who") or j.get("from") or "").strip()
            if t and 4 <= len(t) <= 60:
                try:
                    CACHE_DIR.mkdir(exist_ok=True)
                    QUOTE_CACHE.write_text(
                        json.dumps({"date": day, "t": t, "a": a}, ensure_ascii=False),
                        encoding="utf-8")
                except Exception:
                    pass
                print("[quote] fetched:", t[:20])
                return t, a
        except Exception as e:
            print("[quote] fetch failed:", str(e)[:60])
            time.sleep(1 + attempt)

    pool = load_quotes()
    q, a = pool[dt.toordinal() % len(pool)]
    return q, a


def daily_art(dt):
    """按日期 seed 拉一张图（picsum），同一天固定、跨天不同。失败返回 None。"""
    seed = dt.strftime("%Y%m%d")
    url = f"https://picsum.photos/seed/{seed}/420/300?grayscale"
    try:
        data = _http_get(url, timeout=15)
        im = Image.open(io.BytesIO(data)).convert("L")
        im = ImageOps.autocontrast(im, cutoff=1)
        import statistics  # noqa
        from PIL import ImageStat
        st = ImageStat.Stat(im)
        mean, sd = st.mean[0], st.stddev[0]
        print(f"[art] fetched: {im.size} mean={mean:.0f} sd={sd:.0f}")
        # 质量闸门：太白/太黑/没对比度的图在墨水屏上只会变成噪点
        if not (40 <= mean <= 215) or sd < 32:
            print("[art] rejected (low contrast)")
            return None
        return im
    except Exception as e:
        print("[art] fetch failed:", str(e)[:60])
        return None


def render(dt, city, weather, alm, out_path, w=W, h=H):
    """D2 版式：758x1024 原生设计，其他尺寸按比例缩放。"""
    KX = w / 758.0
    KY = h / 1024.0
    img = Image.new("L", (w, h), 255)
    d = ImageDraw.Draw(img)
    M = int(42 * KX)

    def X(v):
        return int(v * KX)

    def Y(v):
        return int(v * KY)

    def F(size, bold=False):
        return font(max(9, int(size * KX)), bold)

    def tw(s, f):
        return text_w(d, s, f)[0]

    def wrap2(items, f, max_w, max_lines=2):
        """按事项折行，放不下的用省略号收尾。"""
        if not items:
            return ["—"]
        lines, cur, done = [], "", 0
        for idx, it in enumerate(items):
            piece = it if not cur else "、" + it
            if tw(cur + piece, f) <= max_w:
                cur += piece
                done = idx + 1
                continue
            if cur:
                lines.append(cur)
                cur = ""
            if len(lines) >= max_lines:
                lines[-1] += "…"
                return lines[:max_lines]
            cur = it
            done = idx + 1
        if cur:
            lines.append(cur)
        if done < len(items) and lines:
            lines[-1] += "…"
        return lines[:max_lines]

    def label_box(x, y, ch, size=23):
        f = F(size, True)
        bw = tw(ch, f)
        d.rectangle([x, y, x + bw + X(16), y + Y(size + 8)], fill=0)
        d.text((x + X(8), y + Y(4)), ch, font=f, fill=255)
        return bw + X(16)

    # ---------- 顶部 ----------
    d.text((M, Y(34)), city, font=F(21, True), fill=0)
    stamp = "更新 " + dt.strftime("%H:%M")
    d.text((w - M - tw(stamp, F(18)), Y(38)), stamp, font=F(18), fill=120)

    # ---------- 日期 ----------
    ds = f"{dt.month}月{dt.day}日"
    d.text((M - X(3), Y(70)), ds, font=F(60, True), fill=0)
    dw = tw(ds, F(60, True))
    d.text((M + dw + X(14), Y(96)), WEEK[dt.weekday()], font=F(28), fill=0)
    d.text((M, Y(150)), f"农历 {alm.get('lunar', '')} · {alm.get('zodiac', '')}年", font=F(22), fill=0)

    sub = alm.get("ganzhi", "")
    if alm.get("term"):
        sub += f" · 节气 {alm['term']}"
    elif alm.get("next_term"):
        sub += f" · 下一节气 {alm['next_term']} {alm.get('next_term_date', '')}"
    if alm.get("festival"):
        sub += f" · {alm['festival']}"
    d.text((M, Y(186)), sub, font=F(18), fill=105)

    # ---------- 天气（右上）----------
    bx = w - M - X(250)
    draw_weather_icon(d, bx, Y(66), X(80), weather.get("code", 0), max(2, int(3 * KX)))
    d.text((bx + X(96), Y(58)), f"{weather.get('temp', '--')}°", font=F(54, True), fill=0)
    d.text((bx + X(100), Y(118)), weather.get("text", ""), font=F(22), fill=0)
    d.text((bx, Y(156)),
           f"体感 {weather.get('feels', '--')}°  湿度 {weather.get('humidity', '--')}%  风 {weather.get('wind', '--')}km/h",
           font=F(16), fill=100)

    # ---------- 分栏线 ----------
    y = Y(232)
    d.line([M, y, w - M, y], fill=0, width=max(1, int(2 * KX)))
    y = Y(252)

    # ---------- 黄历：两栏，每栏最多 2 行 ----------
    colw = (w - 2 * M - X(30)) // 2
    f_item = F(19)
    line_h = Y(27)

    lw = label_box(M, y, "宜")
    left_lines = wrap2(alm.get("yi", []), f_item, colw - lw - X(12), 2)
    for i, ln in enumerate(left_lines):
        d.text((M + lw + X(10), y + Y(2) + i * line_h), ln, font=f_item, fill=0)

    x2 = M + colw + X(30)
    lw2 = label_box(x2, y, "忌")
    right_lines = wrap2(alm.get("ji", []), f_item, colw - lw2 - X(12), 2)
    for i, ln in enumerate(right_lines):
        d.text((x2 + lw2 + X(10), y + Y(2) + i * line_h), ln, font=f_item, fill=0)

    block_h = max(len(left_lines), len(right_lines), 2) * line_h + Y(10)
    y = y + block_h
    d.line([M, y, w - M, y], fill=0, width=1)
    y += Y(16)

    # ---------- 未来 5 天：五列 ----------
    d.text((M, y), "未来 5 天", font=F(17), fill=110)
    legend = "最高 / 最低"
    d.text((w - M - tw(legend, F(15)), y), legend, font=F(15), fill=150)
    y += Y(32)

    days = weather.get("days", [])[1:6]
    colw = (w - 2 * M) // 5
    centers = [M + i * colw + colw // 2 for i in range(len(days))]
    base_y = y
    d.line([M, y, w - M, y], fill=205, width=1)
    y += Y(14)
    for i, day in enumerate(days):
        cx = M + i * colw + colw // 2
        head = day["label"]
        if day.get("md"):
            head += " " + day["md"]
        d.text((cx - tw(head, F(18)) // 2, y), head, font=F(18), fill=100)
        draw_weather_icon(d, cx - X(22), y + Y(30), X(44), day.get("code", 0), max(1, int(2 * KX)))
        d.text((cx - tw(day["text"], F(18)) // 2, y + Y(84)), day["text"], font=F(18), fill=0)
        hi = f"{day['tmax']}°"
        lo = f"{day['tmin']}°"
        d.text((cx - tw(hi, F(27)) // 2, y + Y(114)), hi, font=F(27, True), fill=0)
        d.text((cx - tw(lo, F(24)) // 2, y + Y(152)), lo, font=F(24), fill=0)

    y += Y(186)

    # ---------- 温度趋势 ----------
    d.text((M, y), "温度趋势", font=F(17), fill=110)
    y += Y(24)
    chart_h = min(Y(200), h - Y(230) - y)
    if days and chart_h > Y(80):
        _trend_chart(d, days, centers, y, chart_h, X, Y, F, tw)
        y += chart_h + Y(46)

    # ---------- 每日一句 ----------
    qy = h - Y(150)
    d.line([M, qy - Y(22), w - M, qy - Y(22)], fill=205, width=1)
    d.text((M, qy - Y(14)), "每日一句", font=F(14), fill=150)

    q, author = daily_quote(dt)
    f_q = F(20)

    # 短句（<版面 60%）才配图
    short = text_w(d, q, f_q)[0] < int(w * 0.60)
    max_w = w - 2 * M - X(210) if short else w - 2 * M

    lines, cur = [], ""
    for ch in q:
        if text_w(d, cur + ch, f_q)[0] <= max_w or not cur:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)

    ly = qy + Y(4)
    for i, ln in enumerate(lines[:2]):
        d.text((M, ly + i * Y(30)), ln, font=f_q, fill=0)
    d.text((M + X(4), ly + len(lines[:2]) * Y(30) + Y(2)), f"—— {author}", font=F(15), fill=130)

    if short:
        draw_art(d, w - M - X(200), qy - Y(34), X(200), Y(150), dt.toordinal(),
                 max(2, int(2 * KX)))

    # ---------- 页脚 ----------
    foot = "每小时自动更新"
    d.text((w - M - tw(foot, F(14)), h - Y(26)), foot, font=F(14), fill=160)

    img.convert("L").save(out_path, "PNG", optimize=True)
    return out_path


def _trend_chart(d, days, centers, y, h, X, Y, F, tw):
    """5 天温度趋势：点的 x 直接取上方五列的列心，保证上下对齐。"""
    if not days:
        return
    lo = min(d_["tmin"] for d_ in days) - 2
    hi = max(d_["tmax"] for d_ in days) + 2
    if hi - lo < 6:
        hi = lo + 6

    def ty(t):
        return y + h - int((t - lo) / (hi - lo) * h)

    x0, x1 = centers[0], centers[-1]
    tt = lo
    while tt <= hi:
        yy = ty(tt)
        d.line([x0, yy, x1, yy], fill=228, width=1)
        tt += 5

    hi_pts, lo_pts = [], []
    for i, day in enumerate(days):
        px = centers[i]
        hi_pts.append((px, ty(day["tmax"])))
        lo_pts.append((px, ty(day["tmin"])))

    for i in range(len(lo_pts) - 1):
        d.line([lo_pts[i], lo_pts[i + 1]], fill=95, width=3)
    for i in range(len(hi_pts) - 1):
        d.line([hi_pts[i], hi_pts[i + 1]], fill=0, width=4)

    for i, day in enumerate(days):
        hx, hy = hi_pts[i]
        d.ellipse([hx - 5, hy - 5, hx + 5, hy + 5], fill=0)
        d.text((hx - tw(f"{day['tmax']}°", F(18)) // 2, hy - Y(28)), f"{day['tmax']}°", font=F(18), fill=0)
        lx, ly = lo_pts[i]
        d.ellipse([lx - 4, ly - 4, lx + 4, ly + 4], fill=255, outline=95, width=2)
        d.text((lx - tw(f"{day['tmin']}°", F(16)) // 2, ly + Y(10)), f"{day['tmin']}°", font=F(16), fill=0)


def mock_data(dt):
    alm = {"lunar": "十月十二", "ganzhi": "丙午 己亥 戊戌", "zodiac": "马",
           "term": "", "next_term": "大雪", "next_term_date": "12月7日",
           "festival": "", "level": "吉",
           "yi": ["祭祀", "祈福", "开市", "交易", "纳财", "出行", "订盟", "纳采"],
           "ji": ["嫁娶", "动土", "安葬", "开仓", "掘井", "造屋"], "ok": True}
    w = {"ok": True, "temp": 8, "feels": 5, "humidity": 46, "wind": 12, "text": "阴", "code": 3,
         "days": [{"label": "今天", "text": "阴", "code": 3, "tmin": 4, "tmax": 10},
                  {"label": "明天", "text": "多云", "code": 2, "tmin": 3, "tmax": 12, "md": "12/3"},
                  {"label": "后天", "text": "晴", "code": 0, "tmin": 2, "tmax": 13, "md": "12/4"},
                  {"label": "周四", "text": "小雨", "code": 61, "tmin": 5, "tmax": 9, "md": "12/5"},
                  {"label": "周五", "text": "小雪", "code": 71, "tmin": -1, "tmax": 3, "md": "12/6"},
                  {"label": "周六", "text": "雷阵雨", "code": 95, "tmin": 6, "tmax": 14, "md": "12/7"}],
         "ts": time.time()}
    return w, alm


# --------------------------------------------------------------------------
# HTTP 服务
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    cfg = {}

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/health", "/healthz"):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/dash.png", "/", "/dash"):
            try:
                png = self.cfg["get_png"]()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(png)
            except Exception as e:
                self.send_error(500, str(e)[:100])
            return
        self.send_error(404)


def serve(args):
    import threading
    lock = threading.Lock()
    state = {"ts": 0, "png": b""}

    def get_png():
        with lock:
            if time.time() - state["ts"] > args.refresh:
                dt = datetime.now()
                weather, alm = (mock_data(dt) if args.mock
                                else (weather_cached(args.lat, args.lon), get_almanac(dt)))
                tmp = HERE / ".dash.tmp.png"
                render(dt, args.city, weather, alm, tmp, args.w, args.h)
                state["png"] = tmp.read_bytes()
                state["ts"] = time.time()
            return state["png"]

    Handler.cfg = {"get_png": get_png}
    srv = HTTPServer(("0.0.0.0", args.port), Handler)
    print(f"serving http://0.0.0.0:{args.port}/dash.png  ({args.w}x{args.h})", flush=True)
    srv.serve_forever()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default="上海")
    ap.add_argument("--lat", type=float, default=31.2304)
    ap.add_argument("--lon", type=float, default=121.4737)
    ap.add_argument("--w", type=int, default=W)
    ap.add_argument("--h", type=int, default=H)
    ap.add_argument("--out", default=str(HERE / "dash.png"))
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--refresh", type=int, default=300)
    args = ap.parse_args()

    if args.serve:
        serve(args)
        return

    dt = datetime.now()
    if args.mock:
        weather, alm = mock_data(dt)
    else:
        weather, alm = weather_cached(args.lat, args.lon), get_almanac(dt)
    p = render(dt, args.city, weather, alm, args.out, args.w, args.h)
    print("wrote", p, f"{Path(p).stat().st_size} bytes", f"{args.w}x{args.h}")


if __name__ == "__main__":
    main()
