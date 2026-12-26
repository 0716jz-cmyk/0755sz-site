#!/usr/bin/env python3
"""每小时更新 0755sz 个人网站的 data.json（v3.5.4，仅 Python 标准库）。

- 今日生活：Open-Meteo 免费免 key 接口抓深圳天气 + 空气质量，
  推导穿衣/带伞/洗车/运动/防晒/空气等生活指数（仅供参考）。
  城市坐标在下方 CITY_NAME / LATITUDE / LONGITUDE，换城市改这三处。
- 新闻：今日头条热榜、抖音热点榜、百度热搜榜三大热榜（公开接口）。
  单平台失败保留该平台上一版；全部失败保留旧数据。
- 羊毛线报：deals-manual.json 手动维护，自动剔除过期、标记临期。
- 油价：自动校验追加。抓汽油价格网省级价格表（或可选聚合数据 API，
  需在 GitHub Secrets 配置 JUHE_OIL_KEY），计算剔除高价地区后的均价，
  与校准基线对比，变化达阈值且通过合理性校验才追加新一轮。
- 只在内容实质变化时写文件（忽略 updated_at），避免无意义提交。
"""
import copy
import html
import json
import os
import random
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data.json"
DEALS_FILE = ROOT / "deals-manual.json"
TZ = ZoneInfo("Asia/Shanghai")
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = 20


def log(msg):
    print(f"[update] {msg}", flush=True)


def http_get(url, referer=None, retries=2):
    """GET 请求，超时/连接错误/5xx 时短退避重试（默认共 3 次尝试，
    退避约 1s、3s 带抖动）；4xx 不重试直接抛。日志只打 host+path，
    不打完整 URL，避免聚合数据 key 等查询参数进 Actions 日志。"""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json,text/html,*/*"}
    if referer:
        headers["Referer"] = referer
    parts = urllib.parse.urlsplit(url)
    where = f"{parts.scheme}://{parts.netloc}{parts.path}"
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt >= retries:
                raise
            reason = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            if attempt >= retries:
                raise
            reason = f"{type(exc).__name__}: {exc}"
        delay = (1 if attempt == 0 else 3) + random.uniform(0, 0.5)
        log(f"请求 {where} 失败（{reason}），{delay:.1f}s 后第 {attempt + 2} 次尝试")
        time.sleep(delay)


def http_json(url, referer=None):
    return json.loads(http_get(url, referer).decode("utf-8", "ignore"))


# ---- 今日生活（天气）配置：换城市改这三处 ----
CITY_NAME = "深圳"
LATITUDE = 22.54
LONGITUDE = 114.06

WEATHER_CODES = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴", 45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 56: "冻毛毛雨", 57: "冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "阵雨", 82: "暴雨", 85: "阵雪", 86: "阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "雷阵雨伴冰雹",
}
WIND_DIRS = ["北风", "东北风", "东风", "东南风", "南风", "西南风", "西风", "西北风"]


def wind_dir(deg):
    if deg is None:
        return ""
    return WIND_DIRS[int((float(deg) + 22.5) // 45) % 8]


def aqi_label(aqi):
    if aqi is None:
        return ""
    aqi = float(aqi)
    if aqi <= 50:
        return "优"
    if aqi <= 100:
        return "良"
    if aqi <= 150:
        return "轻度污染"
    if aqi <= 200:
        return "中度污染"
    if aqi <= 300:
        return "重度污染"
    return "严重污染"


def life_indices(cur, today, air):
    feels = cur.get("feels") or 0
    rain = today.get("rain_prob") or 0
    uv = today.get("uv") or 0
    aqi = (air or {}).get("aqi") or 0
    wind = cur.get("wind_kmh") or 0
    if feels < 5:
        dress = ("寒冷", "羽绒服、围巾手套，注意保暖")
    elif feels < 12:
        dress = ("较冷", "厚外套或毛衣加外套，早晚加衣")
    elif feels < 18:
        dress = ("凉爽", "长袖加薄外套，方便穿脱")
    elif feels < 24:
        dress = ("舒适", "长袖或短袖加薄衫即可")
    elif feels < 30:
        dress = ("较热", "短袖短裤，注意补水")
    else:
        dress = ("炎热", "清凉透气衣物，避免正午暴晒")
    if rain >= 60 or (cur.get("precip_mm") or 0) > 0:
        umbrella = ("必带", f"降雨概率 {rain}%，出门带伞")
    elif rain >= 30:
        umbrella = ("建议带", f"降雨概率 {rain}%，包里放把折叠伞")
    else:
        umbrella = ("可不带", f"降雨概率 {rain}%，基本不用带伞")
    if rain >= 50:
        car = ("不宜", "今天大概率下雨，洗了也白洗")
    elif rain >= 30 or wind >= 30:
        car = ("一般", "可能有雨或风大，洗车效果打折")
    else:
        car = ("适宜", "天气稳定，适合洗车")
    if aqi > 150 or rain >= 60:
        sport = ("室内", "空气或降雨不佳，改室内运动")
    elif feels < 5 or feels > 33:
        sport = ("适量", "气温极端，缩短户外运动时间")
    else:
        sport = ("适宜", "适合户外跑步、散步")
    if uv >= 8:
        sun = ("强", "紫外线很强，防晒霜加遮阳帽")
    elif uv >= 5:
        sun = ("中等", "出门涂防晒，避免长时间暴晒")
    elif uv >= 3:
        sun = ("较弱", "简单防晒即可")
    else:
        sun = ("弱", "紫外线弱，基本不用防晒")
    air_ix = (aqi_label(aqi) or "未知",
              "空气清新，多开窗通风" if aqi <= 50 else
              "空气不错，正常活动" if aqi <= 100 else
              "敏感人群减少户外活动" if aqi <= 150 else
              "减少户外活动，出门戴口罩")
    return [
        {"name": "穿衣指数", "level": dress[0], "advice": dress[1]},
        {"name": "带伞指数", "level": umbrella[0], "advice": umbrella[1]},
        {"name": "洗车指数", "level": car[0], "advice": car[1]},
        {"name": "运动指数", "level": sport[0], "advice": sport[1]},
        {"name": "防晒指数", "level": sun[0], "advice": sun[1]},
        {"name": "空气指数", "level": air_ix[0], "advice": air_ix[1]},
    ]


def fetch_life(old_life, now):
    """抓 Open-Meteo 天气 + 空气质量。天气失败保留上一版；空气失败保留旧空气。"""
    qs = urllib.parse.urlencode({
        "latitude": LATITUDE, "longitude": LONGITUDE,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,"
                   "is_day,precipitation,weather_code,wind_speed_10m,wind_direction_10m",
        "hourly": "temperature_2m,precipitation_probability,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,"
                 "uv_index_max,precipitation_probability_max,wind_speed_10m_max",
        "timezone": "Asia/Shanghai", "forecast_days": 2,
    })
    try:
        data = http_json("https://api.open-meteo.com/v1/forecast?" + qs)
        cur, daily, hourly = data["current"], data["daily"], data["hourly"]
    except Exception as exc:
        log(f"今日生活天气抓取失败，保留上一版：{exc}")
        return old_life or {}, False
    code = cur.get("weather_code")
    current = {
        "temp": cur.get("temperature_2m"), "feels": cur.get("apparent_temperature"),
        "condition": WEATHER_CODES.get(code, "未知"), "code": code,
        "humidity": cur.get("relative_humidity_2m"),
        "wind_kmh": cur.get("wind_speed_10m"),
        "wind_dir": wind_dir(cur.get("wind_direction_10m")),
        "precip_mm": cur.get("precipitation"), "is_day": cur.get("is_day"),
    }
    def hhmm(iso):
        return (iso or "")[11:16]
    today = {
        "max": (daily.get("temperature_2m_max") or [None])[0],
        "min": (daily.get("temperature_2m_min") or [None])[0],
        "rain_prob": (daily.get("precipitation_probability_max") or [None])[0],
        "uv": (daily.get("uv_index_max") or [None])[0],
        "sunrise": hhmm((daily.get("sunrise") or [""])[0]),
        "sunset": hhmm((daily.get("sunset") or [""])[0]),
        "wind_max": (daily.get("wind_speed_10m_max") or [None])[0],
        "condition": WEATHER_CODES.get((daily.get("weather_code") or [None])[0], ""),
    }
    # 未来 8 小时起点：与前端 buildLife() 同一口径。cur.time 与
    # hourly.time 同为 Open-Meteo 按 timezone=Asia/Shanghai 返回的
    # 当地时间字符串，按 "YYYY-MM-DDTHH" 比较取第一个 >= 当前小时
    # 的下标（含当前小时）；找不到（数据已过期）则不展示，避免把
    # 过去的小时冒充未来。cur.time 缺失时用 now（同为上海时区）。
    hours = []
    times = hourly.get("time") or []
    hour_key = str(cur.get("time") or "")[:13] or now.strftime("%Y-%m-%dT%H")
    cur_date = hour_key[:10]
    start = next((i for i, t in enumerate(times)
                  if str(t or "")[:13] >= hour_key), -1)
    def hv(key, i):
        arr = hourly.get(key) or []
        return arr[i] if i < len(arr) else None
    if start >= 0:
        for i in range(start, min(start + 8, len(times))):
            tstr = str(times[i] or "")
            hours.append({
                "time": times[i],
                "label": ("明" if tstr[:10] != cur_date else "")
                         + tstr[11:13] + "时",
                "temp": hv("temperature_2m", i),
                "rain_prob": hv("precipitation_probability", i),
                "condition": WEATHER_CODES.get(hv("weather_code", i), ""),
            })
    air = (old_life or {}).get("air") or {}
    try:
        aqs = urllib.parse.urlencode({
            "latitude": LATITUDE, "longitude": LONGITUDE,
            "current": "pm2_5,pm10,us_aqi", "timezone": "Asia/Shanghai"})
        adata = http_json("https://air-quality-api.open-meteo.com/v1/air-quality?" + aqs)
        acur = adata.get("current") or {}
        air = {"aqi": acur.get("us_aqi"), "pm25": acur.get("pm2_5"),
               "pm10": acur.get("pm10"), "label": aqi_label(acur.get("us_aqi"))}
    except Exception as exc:
        log(f"空气质量抓取失败，保留上一版：{exc}")
    life = {
        "city": CITY_NAME, "source": "Open-Meteo",
        "updated_at": now.isoformat(timespec="seconds"),
        "current": current, "today": today, "air": air,
        "hourly": hours, "indices": life_indices(current, today, air),
    }
    log(f"今日生活（{CITY_NAME}）：{current['condition']} {current['temp']}°C，"
        f"体感 {current['feels']}°C，今日 {today['min']}~{today['max']}°C，"
        f"降雨概率 {today['rain_prob']}%，AQI {air.get('aqi')}")
    return life, True


def clean_summary(raw):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"(查看全文|阅读全文|点击查看)\s*$", "", text).strip()
    if len(text) > 140:
        text = text[:140].rstrip() + "…"
    return text


def hot_label(hot):
    try:
        v = int(float(hot))
    except (TypeError, ValueError):
        return ""
    if v >= 10000:
        return f"{v / 10000:.1f}万热度".replace(".0万", "万")
    return f"{v}热度" if v else ""


def fetch_toutiao():
    data = http_json("https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
                     "https://www.toutiao.com/")
    items = []
    for x in data.get("data", [])[:20]:
        title = (x.get("Title") or "").strip()
        if not title:
            continue
        url = (x.get("Url") or "").split("?")[0] or \
            "https://www.toutiao.com/search/?keyword=" + urllib.parse.quote(title)
        items.append({"rank": len(items) + 1, "title": title, "url": url,
                      "hot": int(float(x.get("HotValue") or 0)),
                      "hot_label": hot_label(x.get("HotValue")), "label": x.get("Label") or ""})
    return items


def fetch_douyin():
    data = http_json("https://www.douyin.com/aweme/v1/web/hot/search/list/"
                     "?device_platform=webapp&aid=6383&channel=channel_pc_web&detail_list=1",
                     "https://www.douyin.com/")
    items = []
    for x in ((data.get("data") or {}).get("word_list") or [])[:20]:
        title = (x.get("word") or "").strip()
        if not title:
            continue
        items.append({"rank": len(items) + 1, "title": title,
                      "url": "https://www.douyin.com/search/" + urllib.parse.quote(title),
                      "hot": int(x.get("hot_value") or 0),
                      "hot_label": hot_label(x.get("hot_value")), "label": ""})
    return items


def fetch_baidu():
    data = http_json("https://top.baidu.com/api/board?platform=pc&tab=realtime",
                     "https://top.baidu.com/board?tab=realtime")
    items = []
    for card in (data.get("data") or {}).get("cards", []):
        if card.get("component") != "rankList":
            continue
        for x in card.get("content", [])[:20]:
            title = (x.get("word") or x.get("query") or "").strip()
            if not title:
                continue
            items.append({"rank": len(items) + 1, "title": title,
                          "url": x.get("rawUrl") or x.get("url") or
                                 "https://www.baidu.com/s?wd=" + urllib.parse.quote(title),
                          "hot": int(float(x.get("hotScore") or 0)),
                          "hot_label": hot_label(x.get("hotScore")), "label": "",
                          "summary": clean_summary(x.get("desc") or "")})
        break
    return items


HOT_PLATFORMS = [("toutiao", "今日头条热榜", fetch_toutiao),
                 ("douyin", "抖音热点榜", fetch_douyin),
                 ("baidu", "百度热搜榜", fetch_baidu)]


def fetch_hot(old_news, now):
    old_platforms = {}
    if isinstance(old_news, dict):
        for p in old_news.get("platforms", []):
            old_platforms[p.get("id")] = p
    platforms, any_ok = [], False
    for pid, name, fn in HOT_PLATFORMS:
        try:
            items = fn()
        except Exception as exc:
            items = []
            log(f"热榜「{name}」失败，保留上一版：{exc}")
        if items:
            any_ok = True
            log(f"热榜「{name}」抓到 {len(items)} 条，榜首：{items[0]['title']}")
            platforms.append({"id": pid, "name": name,
                              "updated_at": now.isoformat(timespec="seconds"), "items": items})
        elif pid in old_platforms:
            log(f"热榜「{name}」无新数据，保留上一版 {len(old_platforms[pid].get('items', []))} 条")
            platforms.append(old_platforms[pid])
        else:
            platforms.append({"id": pid, "name": name, "updated_at": "", "items": []})
    return {"platforms": platforms}, any_ok


def load_deals(today):
    try:
        raw = json.loads(DEALS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"deals-manual.json 读取失败，保留上一版线报：{exc}")
        return None
    items = raw.get("deals", []) if isinstance(raw, dict) else raw
    deals = []
    for item in items:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        deal = dict(item)
        deal["urgent"] = False
        if deal.get("deadline"):
            try:
                end = date.fromisoformat(str(deal["deadline"])[:10])
            except ValueError:
                end = None
            if end is not None:
                if end < today:
                    log(f"线报已过期，下架：{deal['title']}")
                    continue
                deal["urgent"] = (end - today).days <= 3
        deals.append(deal)
    deals.sort(key=lambda d: (d.get("deadline") is None, d.get("deadline") or ""))
    log(f"线报：手动维护 {len(items)} 条，有效 {len(deals)} 条")
    return deals


PROVINCES = ["北京", "上海", "天津", "重庆", "福建", "甘肃", "广东", "广西", "贵州",
             "海南", "河北", "河南", "湖北", "湖南", "吉林", "江苏", "江西", "辽宁",
             "浙江", "内蒙古", "安徽", "宁夏", "青海", "山东", "陕西", "山西", "四川",
             "西藏", "黑龙江", "新疆", "云南"]


def trimmed_mean(values):
    med = statistics.median(values)
    kept = [v for v in values if v <= med + 0.5]
    return round(sum(kept) / len(kept), 3), len(kept)


def fetch_oil_provincial():
    """返回 (mean92, mean95, 省份数, 下次窗口, 预测, 来源名)。"""
    key = os.environ.get("JUHE_OIL_KEY", "").strip()
    if key:
        data = http_json("https://apis.juhe.cn/gnyj/query?key=" + urllib.parse.quote(key))
        rows = data.get("result") or []
        p92 = [float(r["92h"]) for r in rows if r.get("92h")]
        p95 = [float(r["95h"]) for r in rows if r.get("95h")]
        if len(p92) >= 20 and len(p95) >= 20:
            m92, n = trimmed_mean(p92)
            m95, _ = trimmed_mean(p95)
            return m92, m95, n, "", "", "聚合数据油价 API"
        log("聚合数据油价 API 返回省份不足，回退汽油价格网")
    # HTTPS 优先，失败（连接/证书/非 200/解析不足）回退 HTTP。
    # HTTPS 只试 1 次（不重试），避免站点不支持 HTTPS 时白等退避；
    # HTTP 走 http_get 默认重试。解析逻辑两条通路相同。
    text, scheme, last_exc = "", "", None
    for url, retries in (("https://www.qiyoujiage.com/", 0),
                         ("http://www.qiyoujiage.com/", 2)):
        try:
            raw = http_get(url, retries=retries).decode("utf-8", "ignore")
            cand = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw)))
            found = sum(1 for prov in PROVINCES
                        if re.search(re.escape(prov) + r"\s+\d\.\d{2}\s+\d\.\d{2}\s+\d", cand))
            if found < 20:
                raise ValueError(f"省级油价只解析到 {found} 个省份，数据不可信")
            text, scheme = cand, url.split(":", 1)[0].upper()
            break
        except Exception as exc:
            last_exc = exc
            if url.startswith("https"):
                log(f"油价 HTTPS 抓取失败，回退 HTTP：{exc}")
    if not text:
        raise last_exc
    log(f"油价汽油价格网实际使用 {scheme}")
    p92, p95 = [], []
    for prov in PROVINCES:
        m = re.search(re.escape(prov) + r"\s+(\d\.\d{2})\s+(\d\.\d{2})\s+\d", text)
        if m:
            p92.append(float(m.group(1)))
            p95.append(float(m.group(2)))
    m92, n = trimmed_mean(p92)
    m95, _ = trimmed_mean(p95)
    window = forecast = ""
    wm = re.search(r"下次油价\s*(\d{1,2})月(\d{1,2})日\s*24时调整", text)
    if wm:
        window = f"{int(wm.group(1))}月{int(wm.group(2))}日 24:00"
    fm = re.search(r"预计(上调|下调)\s*(\d+)\s*元/吨\s*\(\s*([\d.]+)元/升\s*-\s*([\d.]+)元/升\s*\)", text)
    if fm:
        forecast = (f"初步测算 92 号约{'涨' if fm.group(1) == '上调' else '降'} "
                    f"{fm.group(3)}–{fm.group(4)} 元/升")
    return m92, m95, n, window, forecast, f"汽油价格网省级价格表（{scheme}）"


def update_oil(old_oil, now):
    """自动校验追加。省级均价口径与现有序列有固定偏差，故先校准基线，
    之后只用均价变化量推算新一轮全国平均价。不可信则保留旧数据。"""
    oil = copy.deepcopy(old_oil or {})
    series = oil.get("series") or []
    if not series:
        return oil
    try:
        mean92, mean95, n, window, forecast, source = fetch_oil_provincial()
    except Exception as exc:
        log(f"油价自动抓取失败，保留上一版：{exc}")
        return oil
    log(f"油价抓取（{source}）：{n} 省剔除高价地区后均价 92号 {mean92}、95号 {mean95}")
    if window:
        oil["next_window"] = window
    if forecast:
        oil["next_forecast"] = forecast
    last = series[-1]
    baseline = oil.get("auto_check") or {}
    if baseline.get("series_date") != last.get("date"):
        oil["auto_check"] = {"mean92": mean92, "mean95": mean95,
                             "series_date": last.get("date"), "source": source}
        log(f"油价基线已校准（对应 {last.get('date')} 一轮），本轮不追加")
        return oil
    d92 = round(mean92 - baseline["mean92"], 2)
    d95 = round(mean95 - baseline["mean95"], 2)
    if abs(d92) < 0.05 or abs(d95) < 0.05:
        log(f"油价均价变化 92号 {d92:+.2f}、95号 {d95:+.2f}，未达调价阈值，不追加")
        return oil
    last_date = date.fromisoformat(last["date"])
    new92, new95 = round(last["p92"] + d92, 2), round(last["p95"] + d95, 2)
    gap_days = (now.date() - last_date).days
    checks = [
        ("同向", (d92 > 0) == (d95 > 0),
         f"d92={d92:+.2f} d95={d95:+.2f} 方向不一致"),
        ("幅度", abs(d92) <= 0.6 and abs(d95) <= 0.6,
         f"|d92|={abs(d92):.2f} |d95|={abs(d95):.2f} 单轮变化上限 0.60"),
        ("间隔", gap_days >= 7,
         f"距上轮 {last.get('date')} 仅 {gap_days} 天，需 ≥7 天"),
        ("区间", 4.0 <= new92 <= 12.0 and 4.0 <= new95 <= 13.0,
         f"新价 92号 {new92}（4.0~12.0）、95号 {new95}（4.0~13.0）超区间"),
        ("价差", 0.2 <= new95 - new92 <= 0.9,
         f"95-92 价差 {new95 - new92:.2f}，需在 0.20~0.90"),
    ]
    failed = [(name, detail) for name, ok, detail in checks if not ok]
    if failed:
        log("油价变化未通过合理性校验，保留旧数据。未通过项："
            + "；".join(f"[{name}] {detail}" for name, detail in failed))
        return oil
    log(f"油价合理性校验 5 项全过（同向/幅度/间隔 {gap_days} 天/区间/价差 "
        f"{new95 - new92:.2f}），准备追加")
    adj_date = now.date() - timedelta(days=1) if now.hour < 12 else now.date()
    if adj_date <= last_date:
        adj_date = now.date()
    series.append({"date": adj_date.isoformat(), "p92": new92, "p95": new95})
    oil["series"] = series
    oil["updated_at"] = now.date().isoformat()
    oil["auto_check"] = {"mean92": mean92, "mean95": mean95,
                         "series_date": adj_date.isoformat(), "source": source}
    log(f"油价自动追加新一轮 {adj_date}：92号 {new92}、95号 {new95}（来源 {source}）")
    return oil


def substantive(data):
    clone = copy.deepcopy(data)
    clone.pop("updated_at", None)
    life = clone.get("life")
    if isinstance(life, dict):
        life.pop("updated_at", None)
    news = clone.get("news")
    if isinstance(news, dict):
        for p in news.get("platforms", []):
            p.pop("updated_at", None)
    return clone


def summary_line(life_ok, news_ok, news, deals_count, old_oil, new_oil):
    """一行汇总：Actions 日志里一眼判断各源状态，是真没变还是没抓到。"""
    counts = "/".join(str(len(p.get("items", [])))
                       for p in (news or {}).get("platforms", [])) or "0/0/0"
    old_series = (old_oil or {}).get("series") or []
    new_series = (new_oil or {}).get("series") or []
    if len(new_series) > len(old_series):
        oil_state = "追加新一轮"
    elif substantive({"oil": new_oil}) != substantive({"oil": old_oil}):
        oil_state = "有更新（基线/窗口）"
    else:
        oil_state = "无变化"
    last = new_series[-1] if new_series else {}
    oil_desc = f"油价{oil_state}（最新 {last.get('date', '?')} 92号 {last.get('p92', '?')}）"
    return (f"汇总：life_ok={life_ok} news_ok={news_ok} "
            f"热榜（头条/抖音/百度）{counts} 条，线报 {deals_count} 条，{oil_desc}")


def main():
    now = datetime.now(TZ)
    try:
        old = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"data.json 读取失败，无法保留旧数据，退出：{exc}")
        return 2
    new = copy.deepcopy(old)
    life, life_ok = fetch_life(old.get("life", {}), now)
    news, news_ok = fetch_hot(old.get("news", {}), now)
    new_oil = update_oil(old.get("oil", {}), now)
    if not life_ok and not news_ok and \
            substantive({"oil": new_oil}) == substantive({"oil": old.get("oil", {})}):
        log("今日生活与三大热榜全部失败且油价无变化，本次不修改 data.json；"
            + summary_line(life_ok, news_ok, news,
                           len(old.get("deals", [])), old.get("oil", {}), new_oil))
        return 2
    new.pop("tech", None)
    new["life"], new["news"], new["oil"] = life, news, new_oil
    deals = load_deals(now.date())
    if deals is not None:
        new["deals"] = deals
    new["timezone"] = "Asia/Shanghai"
    new["note"] = ("今日生活（深圳天气与生活指数）、三大热榜（头条/抖音/百度）每小时更新；"
                   "油价自动校验追加；生活线报手动维护、过期自动下架。")
    if substantive(new) == substantive(old):
        log("内容无实质变化，不写文件；"
            + summary_line(life_ok, news_ok, news,
                           len(new.get("deals", [])), old.get("oil", {}), new_oil))
        return 0
    new["updated_at"] = now.isoformat(timespec="seconds")
    order = ["updated_at", "timezone", "note", "life", "news", "deals", "oil"]
    new = {k: new[k] for k in order if k in new} | \
          {k: v for k, v in new.items() if k not in order}
    tmp = DATA_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(DATA_FILE)
    log(f"data.json 已更新：今日生活 {new['life'].get('city', '')} "
        f"{(new['life'].get('current') or {}).get('temp')}°C，更新于 {new['updated_at']}；"
        + summary_line(life_ok, news_ok, news,
                       len(new.get("deals", [])), old.get("oil", {}), new_oil))
    return 0


if __name__ == "__main__":
    sys.exit(main())
