#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kindle 信息屏渲染器（600x800，8bit 灰度 PNG）
================================================
内容：公历日期 / 星期 / 农历 / 干支 / 节气 / 节日 / 黄历宜忌 / 实时天气 / 未来三天

用法：
    python render.py                       # 生成 dash.png
    python render.py --city 杭州 --lat 30.27 --lon 120.15
    python render.py --mock                # 离线假数据，用来调版面
    python render.py --serve --port 8099   # 起 HTTP 服务：/dash.png /health

依赖：
    pip install pillow cnlunar
    cnlunar 只用于农历/黄历；没装也能跑（农历与宜忌留空）。

数据来源：
    天气  Open-Meteo（免费、无需 API Key）
    黄历  cnlunar（《钦定协纪辨方书》体系，离线计算）
"""

import argparse
import json
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 600, 800
HERE = Path(__file__).resolve().parent

# --------------------------------------------------------------------------
# 字体：Windows / macOS / Linux 常见中文字体，按顺序找第一个存在的
# --------------------------------------------------------------------------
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
    """返回农历/干支/节气/节日/宜忌。没装 cnlunar 时返回空字段。"""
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


def get_weather(lat, lon, timeout=8):
    q = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,"
                   "weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min",
        "timezone": "Asia/Shanghai",
        "forecast_days": "4",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            raw = json.loads(r.read().decode("utf-8"))
        cur = raw["current"]
        daily = raw["daily"]
        days = []
        for i in range(len(daily["time"])):
            d = datetime.strptime(daily["time"][i], "%Y-%m-%d")
            days.append({
                "label": "今天" if i == 0 else ("明天" if i == 1 else WEEK[d.weekday()]),
                "code": daily["weather_code"][i],
                "text": WMO.get(daily["weather_code"][i], "—"),
                "tmin": round(daily["temperature_2m_min"][i]),
                "tmax": round(daily["temperature_2m_max"][i]),
            })
        return {
            "ok": True,
            "temp": round(cur["temperature_2m"]),
            "feels": round(cur["apparent_temperature"]),
            "humidity": round(cur["relative_humidity_2m"]),
            "wind": round(cur["wind_speed_10m"]),
            "code": cur["weather_code"],
            "text": WMO.get(cur["weather_code"], "—"),
            "days": days,
            "ts": time.time(),
        }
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
# 排版
# --------------------------------------------------------------------------
def text_w(draw, s, f):
    box = draw.textbbox((0, 0), s, font=f)
    return box[2] - box[0], box[3] - box[1]


def wrap_cjk(draw, s, f, max_w):
    """按字符折行（中文没有空格）。"""
    lines, cur = [], ""
    for ch in s:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if text_w(draw, cur + ch, f)[0] <= max_w or not cur:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines


def wrap_items(draw, items, f, max_w, max_lines=3):
    """按“事项”折行，不会把「订盟」这种词拆到两行。"""
    lines, cur = [], ""
    for i, it in enumerate(items):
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
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    return lines


def draw_label(draw, x, y, ch, f, size=30):
    """黑底白字的方形标签（宜 / 忌）。"""
    box = draw.textbbox((0, 0), ch, font=f)
    w = box[2] - box[0]
    h = box[3] - box[1]
    pad_x, pad_y = 8, 4
    draw.rectangle([x, y, x + w + pad_x * 2, y + size + pad_y * 2], fill=0)
    draw.text((x + pad_x - box[0], y + pad_y - box[1]), ch, font=f, fill=255)
    return w + pad_x * 2


def render(dt, city, weather, alm, out_path):
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    M = 36  # 左右边距

    # ---------- 顶部 ----------
    f_small = font(20)
    d.text((M, 28), city, font=font(22, True), fill=0)
    stamp = dt.strftime("%H:%M")
    tw, _ = text_w(d, "更新 " + stamp, f_small)
    d.text((W - M - tw, 30), "更新 " + stamp, font=f_small, fill=110)

    # ---------- 日期 ----------
    big = dt.strftime("%m月%d日").lstrip("0") if sys.platform != "win32" else f"{dt.month}月{dt.day}日"
    f_big = font(66, True)
    d.text((M - 3, 66), big, font=f_big, fill=0)
    bw, bh = text_w(d, big, f_big)
    d.text((M + bw + 12, 66 + bh - 34), WEEK[dt.weekday()], font=font(30, True), fill=0)

    # ---------- 农历 / 干支 ----------
    y = 168
    if alm.get("lunar"):
        line = "农历 " + alm["lunar"]
        if alm.get("zodiac"):
            line += f" · {alm['zodiac']}年"
        d.text((M, y), line, font=font(26), fill=0)
        y += 38
    if alm.get("ganzhi"):
        d.text((M, y), alm["ganzhi"], font=font(22), fill=70)
        y += 34

    # 节气 / 节日
    tags = [t for t in (alm.get("term"), alm.get("festival")) if t]
    if tags:
        d.text((M, y), " · ".join(tags), font=font(22), fill=0)
        y += 34

    y = max(y + 10, 262)
    d.line([M, y, W - M, y], fill=0, width=2)
    y += 18

    # ---------- 宜 ----------
    f_lab = font(30, True)
    f_txt = font(24)
    lw = draw_label(d, M, y, "宜", f_lab)
    if alm["yi"]:
        lines = wrap_items(d, alm["yi"], f_txt, W - M * 2 - lw - 14, 3)
    else:
        lines = ["—"]
    ty = y + 2
    for ln in lines:
        d.text((M + lw + 14, ty), ln, font=f_txt, fill=0)
        ty += 32
    y = max(ty, y + 40) + 12

    # ---------- 忌 ----------
    lw = draw_label(d, M, y, "忌", f_lab)
    if alm["ji"]:
        lines = wrap_items(d, alm["ji"], f_txt, W - M * 2 - lw - 14, 2)
    else:
        lines = ["—"]
    ty = y + 2
    for ln in lines:
        d.text((M + lw + 14, ty), ln, font=f_txt, fill=0)
        ty += 32
    y = max(ty, y + 40) + 14

    d.line([M, y, W - M, y], fill=0, width=1)
    y += 22

    # ---------- 天气 ----------
    if weather.get("ok"):
        f_temp = font(74, True)
        t = f"{weather['temp']}°"
        d.text((M - 4, y - 10), t, font=f_temp, fill=0)
        tw, th = text_w(d, t, f_temp)
        d.text((M + tw + 10, y + 6), weather["text"], font=font(32, True), fill=0)
        d.text((M + tw + 12, y + 52),
               f"体感 {weather['feels']}°  湿度 {weather['humidity']}%  风 {weather['wind']}km/h",
               font=font(19), fill=70)
        y += 96

        # 未来三天
        for day in weather["days"][1:4]:
            d.line([M, y, W - M, y], fill=200, width=1)
            y += 10
            d.text((M, y), day["label"], font=font(24), fill=0)
            d.text((M + 96, y), day["text"], font=font(24), fill=0)
            rng = f"{day['tmin']}° / {day['tmax']}°"
            rw, _ = text_w(d, rng, font(24))
            d.text((W - M - rw, y), rng, font=font(24), fill=0)
            y += 38
    else:
        d.text((M, y), "天气暂不可用", font=font(26), fill=0)
        y += 40
        if weather.get("error"):
            d.text((M, y), weather["error"][:40], font=font(16), fill=120)
            y += 26

    # ---------- 页脚 ----------
    d.text((M, H - 54), "Kindle 信息屏", font=font(16), fill=120)
    foot = "黄历 " + ("cnlunar" if alm.get("ok") else "未安装")
    fw, _ = text_w(d, foot, font(16))
    d.text((W - M - fw, H - 54), foot, font=font(16), fill=120)

    img = img.convert("L")
    img.save(out_path, "PNG", optimize=True)
    return out_path


# --------------------------------------------------------------------------
# mock：离线调版面用
# --------------------------------------------------------------------------
def mock_data(dt):
    alm = {
        "lunar": "十月十二", "ganzhi": "丙午 己亥 戊戌", "zodiac": "马",
        "term": "", "festival": "", "level": "吉",
        "yi": ["祭祀", "祈福", "开市", "交易", "纳财", "出行", "订盟", "纳采"],
        "ji": ["嫁娶", "动土", "安葬", "开仓", "掘井", "造屋"],
        "ok": True,
    }
    w = {
        "ok": True, "temp": 8, "feels": 5, "humidity": 46, "wind": 12,
        "code": 3, "text": "阴",
        "days": [
            {"label": "今天", "text": "阴", "tmin": 4, "tmax": 10},
            {"label": "明天", "text": "多云", "tmin": 3, "tmax": 12},
            {"label": "周三", "text": "晴", "tmin": 2, "tmax": 13},
            {"label": "周四", "text": "小雨", "tmin": 5, "tmax": 9},
        ],
        "ts": time.time(),
    }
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

    def do_HEAD(self):
        self.do_GET()


def serve(args):
    lock = threading.Lock()
    state = {"ts": 0, "png": b""}

    def get_png():
        with lock:
            if time.time() - state["ts"] > args.refresh:
                dt = datetime.now()
                weather = mock_data(dt)[0] if args.mock else weather_cached(args.lat, args.lon)
                alm = mock_data(dt)[1] if args.mock else get_almanac(dt)
                tmp = HERE / ".dash.tmp.png"
                render(dt, args.city, weather, alm, tmp)
                state["png"] = tmp.read_bytes()
                state["ts"] = time.time()
            return state["png"]

    Handler.cfg = {"get_png": get_png}
    srv = HTTPServer(("0.0.0.0", args.port), Handler)
    print(f"serving http://0.0.0.0:{args.port}/dash.png  (Ctrl+C 结束)", flush=True)
    srv.serve_forever()


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default="北京")
    ap.add_argument("--lat", type=float, default=39.9042)
    ap.add_argument("--lon", type=float, default=116.4074)
    ap.add_argument("--out", default=str(HERE / "dash.png"))
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--refresh", type=int, default=300, help="服务端图片缓存秒数")
    args = ap.parse_args()

    if args.serve:
        serve(args)
        return

    dt = datetime.now()
    if args.mock:
        weather, alm = mock_data(dt)
    else:
        weather, alm = weather_cached(args.lat, args.lon), get_almanac(dt)
    p = render(dt, args.city, weather, alm, args.out)
    print("wrote", p, f"{Path(p).stat().st_size} bytes")
    if not alm.get("ok"):
        print("提示：未安装 cnlunar，农历/黄历为空。pip install cnlunar")


if __name__ == "__main__":
    main()
