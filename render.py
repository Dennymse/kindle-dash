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
import os
import math
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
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
    0: "晴", 1: "多云", 2: "多云", 3: "阴", 45: "雾", 48: "雾",
    51: "小雨", 53: "小雨", 55: "小雨", 56: "冻雨", 57: "冻雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "小雪",
    80: "阵雨", 81: "阵雨", 82: "暴雨", 85: "阵雪", 86: "阵雪",
    95: "雷阵雨", 96: "雷阵雨", 99: "雷暴",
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
                "code": cur["weather_code"],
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
    """小幅细线插画：6 款，参数由日期决定；只做点缀，不抢文字。"""
    import math as _m
    rnd = _lcg(seed)
    fam = [0, 4, 2][int(seed) % 3]   # 只用三款读得清的：山、纸飞机、水波
    thin = max(1, lw - 1)
    mid = 110

    def rv(a, b):
        return a + next(rnd) * (b - a)

    if fam == 0:      # 远山与日
        d.ellipse([x0 + w * 0.62, y0 + h * 0.12, x0 + w * 0.84, y0 + h * 0.40], outline=0, width=thin)
        for k, off in ((0, 0.0), (1, 0.10), (2, 0.20)):
            base = y0 + h - int(h * off)
            pts = [(x0, base)]
            k2 = 3
            for i in range(k2):
                pts.append((x0 + int((i + 0.5) * w / k2),
                            base - int(h * (0.22 + next(rnd) * 0.18))))
            pts.append((x0 + w, base))
            d.line(pts, fill=0 if k == 0 else mid, width=thin, joint="curve")

    elif fam == 1:    # 小树
        base = y0 + h - 4
        d.line([(x0 + w // 2, base), (x0 + w // 2, base - int(h * 0.22))], fill=0, width=thin)
        cx, cy = x0 + w // 2, base - int(h * 0.48)
        r = int(h * 0.20)
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=0, width=thin)
        d.ellipse([cx - int(r * 0.6), cy - int(r * 1.4), cx + int(r * 0.6), cy - int(r * 0.2)],
                  outline=mid, width=thin)

    elif fam == 2:    # 三道水波
        for k in range(3):
            base = y0 + int((k + 1) * h / 4)
            amp = h * 0.05
            phase = rv(0, 6.28)
            period = w / rv(1.2, 2.0)
            pts = [(x0 + i, base + int(amp * _m.sin(2 * _m.pi * i / period + phase)))
                   for i in range(0, w + 1, 4)]
            d.line(pts, fill=0 if k != 1 else mid, width=thin, joint="curve")

    elif fam == 3:    # 月与云
        d.ellipse([x0 + w * 0.10, y0 + h * 0.10, x0 + w * 0.40, y0 + h * 0.40], outline=0, width=thin)
        d.ellipse([x0 + w * 0.24, y0 + h * 0.04, x0 + w * 0.54, y0 + h * 0.34], fill=255)
        d.arc([x0 + w * 0.30, y0 + h * 0.55, x0 + w * 0.80, y0 + h * 0.85], 200, 340, fill=0, width=thin)
        d.arc([x0 + w * 0.55, y0 + h * 0.60, x0 + w * 0.95, y0 + h * 0.88], 200, 340, fill=mid, width=thin)

    elif fam == 4:    # 纸飞机
        a1 = (x0 + 8, y0 + int(h * 0.62))
        b1 = (x0 + w - 8, y0 + int(h * 0.18))
        c1 = (x0 + int(w * 0.42), y0 + int(h * 0.88))
        d.line([a1, b1], fill=0, width=thin)
        d.line([b1, c1], fill=0, width=thin)
        d.line([c1, a1], fill=0, width=thin)
        d.line([b1, (x0 + int(w * 0.28), y0 + int(h * 0.60))], fill=mid, width=thin)

    else:             # 星座
        pts = [(x0 + int(rv(0.08, 0.92) * w), y0 + int(rv(0.10, 0.90) * h)) for _ in range(6)]
        pts.sort()
        for i in range(len(pts) - 1):
            d.line([pts[i], pts[i + 1]], fill=mid, width=thin)
        for (px, py) in pts:
            d.ellipse([px - 2, py - 2, px + 2, py + 2], fill=0)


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


HOLIDAYS = [
    ("元旦", (2026, 1, 1)), ("春节", (2026, 2, 17)), ("清明节", (2026, 4, 5)),
    ("劳动节", (2026, 5, 1)), ("端午节", (2026, 6, 19)), ("中秋节", (2026, 9, 25)),
    ("国庆节", (2026, 10, 1)),
    ("元旦", (2027, 1, 1)), ("春节", (2027, 2, 6)), ("清明节", (2027, 4, 5)),
    ("劳动节", (2027, 5, 1)), ("端午节", (2027, 6, 9)), ("中秋节", (2027, 9, 15)),
    ("国庆节", (2027, 10, 1)),
    ("元旦", (2028, 1, 1)), ("春节", (2028, 1, 26)), ("清明节", (2028, 4, 4)),
    ("劳动节", (2028, 5, 1)), ("端午节", (2028, 5, 28)), ("中秋节", (2028, 10, 3)),
    ("国庆节", (2028, 10, 1)),
]


def next_holiday(dt):
    """返回 (节日名, 日期, 还有多少天)。表里没有更晚的日期就返回 None。"""
    today = dt.date()
    for name, (y, m, d2) in sorted(HOLIDAYS, key=lambda x: x[1]):
        try:
            hd = datetime(y, m, d2).date()
        except ValueError:
            continue
        if hd >= today:
            return name, hd, (hd - today).days
    return None


def weather_alerts(w):
    """从天气数据推导提醒（非官方预警）。"""
    out = []
    code = int(w.get("code", 0) or 0)
    wind = float(w.get("wind", 0) or 0)
    days = w.get("days") or []
    tmax = days[0]["tmax"] if days else None
    tmin = days[0]["tmin"] if days else None

    if code in (95, 96, 99):
        out.append("雷暴")
    if code in (65, 82):
        out.append("暴雨")
    if code in (75, 86):
        out.append("大雪")
    if wind >= 40:
        out.append("大风")
    if tmax is not None and tmax >= 35:
        out.append("高温")
    if tmin is not None and tmin <= -10:
        out.append("严寒")
    return out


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

    def label_box(x, y, ch, size=26):
        f = F(size, False)
        bb = d.textbbox((0, 0), ch, font=f)
        tw_, th_ = bb[2] - bb[0], bb[3] - bb[1]
        side = max(tw_, th_) + X(14)      # 正方形徽章
        d.rectangle([x, y, x + side, y + side], fill=0)
        d.text((x + (side - tw_) / 2 - bb[0], y + (side - th_) / 2 - bb[1]),
               ch, font=f, fill=255)
        return side

    # ---------- 顶部 ----------
    d.text((M, Y(28)), city, font=F(22, True), fill=0)
    stamp = "更新 " + dt.strftime("%H:%M")
    d.text((w - M - tw(stamp, F(18)), Y(32)), stamp, font=F(18), fill=120)

    # 四条基线，左右共用
    b1, b2, b3, b4 = Y(152), Y(198), Y(232), Y(268)

    # 左：日期（独占一行，放到最大）
    d.text((M - X(4), b1), f"{dt.month}月{dt.day}日", font=F(78, True), fill=0, anchor="ls")

    # 左：星期 + 农历
    d.text((M, b2), f"{WEEK[dt.weekday()]} · 农历 {alm.get('lunar', '')} · {alm.get('zodiac', '')}年",
           font=F(25), fill=0, anchor="ls")

    sub = alm.get("ganzhi", "")
    if alm.get("term"):
        sub += f" · 节气 {alm['term']}"
    elif alm.get("next_term"):
        sub += f" · 下一节气 {alm['next_term']} {alm.get('next_term_date', '')}"
    d.text((M, b3), sub, font=F(19), fill=90, anchor="ls")

    nh = next_holiday(dt)
    if nh:
        name, hd, days_left = nh
        txt = f"距{name} {days_left} 天" if days_left > 0 else f"今天是{name}"
        d.text((M, b4), txt, font=F(22, True), fill=0, anchor="ls")

    # 右：天气（图标 + 温度与天气同一行 + 明细一行）
    bx = w - M - X(272)
    draw_weather_icon(d, bx, b1 - Y(74), X(96), weather.get("code", 0), max(2, int(3 * KX)))
    t_txt = f"{weather.get('temp', '--')}°"
    d.text((bx + X(112), b1), t_txt, font=F(66, True), fill=0, anchor="ls")

    # 天气文案独占一行；空间够，长文案只降字号
    wtext = weather.get("text", "")
    avail = w - M - bx
    for fs in (26, 23, 20, 18):
        if tw(wtext, F(fs)) <= avail:
            break
    else:
        fs = 18
        while wtext and tw(wtext + "…", F(fs)) > avail:
            wtext = wtext[:-1]
        wtext += "…"
    d.text((bx, b2), wtext, font=F(fs), fill=0, anchor="ls")

    d.text((bx, b3),
           f"体感 {weather.get('feels', '--')}°  湿度 {weather.get('humidity', '--')}%  风 {weather.get('wind', '--')}km/h",
           font=F(17), fill=90, anchor="ls")

    if weather.get("days"):
        t0 = weather["days"][0]
        d.text((bx, b4), f"今日 {t0['tmin']}° ~ {t0['tmax']}°", font=F(20, True), fill=0, anchor="ls")

    alerts = weather_alerts(weather)
    if alerts:
        label = " · ".join(alerts)
        fw_ = F(15, True)
        lw_ = tw(label, fw_)
        rx = w - M - lw_ - X(22)
        tri = X(9)
        d.polygon([(rx, b4 - Y(12)), (rx + tri, b4 - Y(12)), (rx + tri // 2, b4 - Y(1))], fill=0)
        d.text((rx + tri + X(4), b4), label, font=fw_, fill=0, anchor="ls")

    # ---------- 分栏线 ----------
    y = Y(300)
    d.line([M, y, w - M, y], fill=0, width=max(1, int(2 * KX)))
    y = Y(320)

    # ---------- 黄历 ----------
    colw = (w - 2 * M - X(30)) // 2
    f_item = F(19)
    line_h = Y(27)
    f_badge = F(26, False)
    bb = d.textbbox((0, 0), "宜", font=f_badge)
    side = max(bb[2] - bb[0], bb[3] - bb[1]) + X(14)

    def rotate(items):
        if not items:
            return items
        k = (dt.toordinal() * 5) % len(items)     # 相邻两天错开 5 条
        return items[k:] + items[:k]

    left_lines = wrap2(rotate(alm.get("yi", [])), f_item, colw - side - X(12), 2)
    right_lines = wrap2(rotate(alm.get("ji", [])), f_item, colw - side - X(12), 2)
    rows = max(len(left_lines), len(right_lines), 1)
    block_h = rows * line_h
    by = y + (block_h - side) // 2
    ly = y + (block_h - len(left_lines) * line_h) // 2
    ry = y + (block_h - len(right_lines) * line_h) // 2

    def draw_badge(bx0, ch, by0):
        bb2 = d.textbbox((0, 0), ch, font=f_badge)
        tw2, th2 = bb2[2] - bb2[0], bb2[3] - bb2[1]
        d.rectangle([bx0, by0, bx0 + side, by0 + side], fill=0)
        d.text((bx0 + (side - tw2) / 2 - bb2[0], by0 + (side - th2) / 2 - bb2[1]),
               ch, font=f_badge, fill=255)

    draw_badge(M, "宜", by)
    for i, ln in enumerate(left_lines):
        d.text((M + side + X(10), ly + i * line_h), ln, font=f_item, fill=0)

    x2 = M + colw + X(30)
    draw_badge(x2, "忌", by)
    for i, ln in enumerate(right_lines):
        d.text((x2 + side + X(10), ry + i * line_h), ln, font=f_item, fill=0)

    y = y + block_h + Y(8)
    d.line([M, y, w - M, y], fill=0, width=1)
    y += Y(16)

    # ---------- 未来 5 天：五列 ----------
    d.text((M, y), "未来 5 天", font=F(18, True), fill=0)
    legend = "最高 / 最低"
    d.text((w - M - tw(legend, F(15)), y), legend, font=F(15), fill=60)
    y += Y(32)

    days = weather.get("days", [])[1:6]
    # 两端对齐：首列内容左边缘 = 页边距，末列右边缘 = 页边距
    # 两端对齐：先量每列内容宽度，再把剩余空间均分成列间距
    col_w = []
    for day in days:
        head = day["label"] + (" " + day["md"] if day.get("md") else "")
        col_w.append(max(tw(head, F(18)),
                         tw(f"{day['tmax']}°", F(27, True)),
                         tw(f"{day['tmin']}°", F(24)),
                         X(44)))
    total_w = sum(col_w)
    gap_ = (w - 2 * M - total_w) / (len(days) - 1) if len(days) > 1 else 0
    col_left = []
    acc = M
    for cw in col_w:
        col_left.append(int(acc))
        acc += cw + gap_
    centers = [int(col_left[i] + col_w[i] / 2) for i in range(len(days))]
    base_y = y
    d.line([M, y, w - M, y], fill=205, width=1)
    y += Y(14)
    for i, day in enumerate(days):
        cx = centers[i]
        head = day["label"]
        if day.get("md"):
            head += " " + day["md"]
        lx0 = col_left[i]
        # 列内统一以列心为中心：星期、图标、天气、温度、折线点共用一条竖轴
        d.text((cx - tw(head, F(18)) // 2, y), head, font=F(18), fill=0)
        draw_weather_icon(d, cx - X(22), y + Y(30), X(44), day.get("code", 0), max(1, int(2 * KX)))
        d.text((cx - tw(day["text"], F(18)) // 2, y + Y(84)), day["text"], font=F(18), fill=0)
        hi = f"{day['tmax']}°"
        lo = f"{day['tmin']}°"
        d.text((cx - tw(hi, F(27)) // 2, y + Y(114)), hi, font=F(27, True), fill=0)
        d.text((cx - tw(lo, F(24)) // 2, y + Y(152)), lo, font=F(24), fill=0)

    y += Y(186)
    d.line([M, y, w - M, y], fill=205, width=1)   # 收口线，让五列与上下同宽
    y += Y(20)

    # ---------- 温度趋势 ----------
    d.text((M, y), "温度趋势", font=F(17), fill=110)
    y += Y(24)
    chart_h = min(Y(228), h - Y(230) - y)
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

    if short and os.environ.get("DASH_ART", "0") == "1":
        draw_art(d, w - M - X(150), qy - Y(6), X(150), Y(104), dt.toordinal(),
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

    top = y + Y(26)          # 顶部留白，保证数值标签不会越过图表上边界
    bot = y + h

    def ty(t):
        return bot - int((t - lo) / (hi - lo) * (bot - top))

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
        d.text((hx - tw(f"{day['tmax']}°", F(18)) // 2, max(y + Y(2), hy - Y(28))), f"{day['tmax']}°", font=F(18), fill=0)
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
