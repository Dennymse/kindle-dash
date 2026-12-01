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
import json
import math
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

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


def render(dt, city, weather, alm, out_path, w=W, h=H):
    S = w / BASE_W
    SY = h / BASE_H
    img = Image.new("L", (w, h), 255)
    d = ImageDraw.Draw(img)
    M = int(36 * S)

    def F(size, bold=False):
        return font(max(9, int(size * S)), bold)

    def X(v):
        return int(v * S)

    def Y(v):
        return int(v * SY)

    # ---------- 顶部 ----------
    d.text((M, Y(28)), city, font=F(22, True), fill=0)
    stamp = "更新 " + dt.strftime("%H:%M")
    tw, _ = text_w(d, stamp, F(20))
    d.text((w - M - tw, Y(30)), stamp, font=F(20), fill=110)

    # ---------- 日期 ----------
    big = f"{dt.month}月{dt.day}日"
    f_big = F(66, True)
    d.text((M - X(3), Y(66)), big, font=f_big, fill=0)
    bw, bh = text_w(d, big, f_big)
    d.text((M + bw + X(12), Y(66) + bh - int(34 * SY)), WEEK[dt.weekday()], font=F(30, True), fill=0)

    # ---------- 农历 / 干支 ----------
    y = Y(168)
    if alm.get("lunar"):
        line = "农历 " + alm["lunar"]
        if alm.get("zodiac"):
            line += f" · {alm['zodiac']}年"
        d.text((M, y), line, font=F(26), fill=0)
        y += Y(38)
    if alm.get("ganzhi"):
        d.text((M, y), alm["ganzhi"], font=F(22), fill=70)
        y += Y(34)

    tags = [t for t in (alm.get("term"), alm.get("festival")) if t]
    if tags:
        d.text((M, y), " · ".join(tags), font=F(22), fill=0)
        y += Y(34)

    y = max(y + Y(8), Y(246))
    d.line([M, y, w - M, y], fill=0, width=max(1, int(2 * S)))
    y += Y(18)

    # ---------- 宜 ----------
    f_lab, f_txt = F(28, True), F(22)
    lab_h = int(30 * S)
    lw = draw_label(d, M, y, "宜", f_lab, lab_h)
    lines = wrap_items(d, alm["yi"], f_txt, w - M * 2 - lw - X(14), 2) if alm["yi"] else ["—"]
    ty = y + Y(2)
    for ln in lines:
        d.text((M + lw + X(14), ty), ln, font=f_txt, fill=0)
        ty += Y(32)
    y = max(ty, y + Y(40)) + Y(12)

    # ---------- 忌 ----------
    lw = draw_label(d, M, y, "忌", f_lab, lab_h)
    lines = wrap_items(d, alm["ji"], f_txt, w - M * 2 - lw - X(14), 2) if alm["ji"] else ["—"]
    ty = y + Y(2)
    for ln in lines:
        d.text((M + lw + X(14), ty), ln, font=f_txt, fill=0)
        ty += Y(32)
    y = max(ty, y + Y(40)) + Y(14)

    d.line([M, y, w - M, y], fill=0, width=1)
    y += Y(22)

    # ---------- 天气 ----------
    if weather.get("ok"):
        f_temp = F(70, True)
        t = f"{weather['temp']}°"
        d.text((M - X(4), y - Y(12)), t, font=f_temp, fill=0)
        tw, _ = text_w(d, t, f_temp)
        d.text((M + tw + X(8), y), weather["text"], font=F(30, True), fill=0)
        d.text((M + tw + X(10), y + Y(44)),
               f"体感 {weather['feels']}°  湿度 {weather['humidity']}%  风 {weather['wind']}km/h",
               font=F(19), fill=70)
        draw_weather_icon(d, w - M - X(108), y - Y(22), X(108), weather.get("code", 0),
                          max(2, int(3 * S)))
        y += Y(84)

        for day in weather["days"][1:6]:
            d.line([M, y, w - M, y], fill=205, width=1)
            y += Y(7)
            d.text((M, y), day["label"], font=F(21), fill=0)
            d.text((M + X(96), y), day["text"], font=F(21), fill=0)
            rng = f"{day['tmin']}° / {day['tmax']}°"
            rw, _ = text_w(d, rng, F(21))
            d.text((w - M - rw, y), rng, font=F(21), fill=0)
            y += Y(29)
    else:
        d.text((M, y), "天气暂不可用", font=F(26), fill=0)
        d.text((M, y + Y(40)), "下次刷新会重试", font=F(18), fill=120)

    # ---------- 页脚 ----------
    d.text((M, h - Y(54)), "Kindle 信息屏", font=F(16), fill=120)
    foot = "黄历 " + ("cnlunar" if alm.get("ok") else "未安装")
    fw, _ = text_w(d, foot, F(16))
    d.text((w - M - fw, h - Y(54)), foot, font=F(16), fill=120)

    img.convert("L").save(out_path, "PNG", optimize=True)
    return out_path


def mock_data(dt):
    alm = {"lunar": "十月十二", "ganzhi": "丙午 己亥 戊戌", "zodiac": "马",
           "term": "", "festival": "", "level": "吉",
           "yi": ["祭祀", "祈福", "开市", "交易", "纳财", "出行", "订盟", "纳采"],
           "ji": ["嫁娶", "动土", "安葬", "开仓", "掘井", "造屋"], "ok": True}
    w = {"ok": True, "temp": 8, "feels": 5, "humidity": 46, "wind": 12, "text": "阴", "code": 3,
         "days": [{"label": "今天", "text": "阴", "code": 3, "tmin": 4, "tmax": 10},
                  {"label": "明天", "text": "多云", "code": 2, "tmin": 3, "tmax": 12},
                  {"label": "后天", "text": "晴", "code": 0, "tmin": 2, "tmax": 13},
                  {"label": "周四", "text": "小雨", "code": 61, "tmin": 5, "tmax": 9},
                  {"label": "周五", "text": "小雪", "code": 71, "tmin": -1, "tmax": 3},
                  {"label": "周六", "text": "雷阵雨", "code": 95, "tmin": 6, "tmax": 14}],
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
