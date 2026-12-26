#!/usr/bin/env python3
"""每小时更新 0755sz 个人网站的 data.json（v3.1，仅 Python 标准库）。"""
import copy
import html
import json
import os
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
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TIMEOUT = 20
RETRIES = 2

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
PROVINCES = [
    "北京", "上海", "天津", "重庆", "福建", "甘肃", "广东", "广西", "贵州",
    "海南", "河北", "河南", "湖北", "湖南", "吉林", "江苏", "江西", "辽宁",
    "浙江", "内蒙古", "安徽", "宁夏", "青海", "山东", "陕西", "山西", "四川",
    "西藏", "黑龙江", "新疆", "云南",
]


def log(msg):
    print(f"[update] {msg}", flush=True)


def http_get(url, referer=None, retries=RETRIES):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json,text/html,*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    last_exc = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                status = getattr(resp, "status", 200)
                if status >= 400:
                    raise urllib.error.HTTPError(url, status, f"HTTP {status}", resp.headers, None)
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                sleep_s = 1.5 * (attempt + 1)
                log(f"请求重试 ({attempt + 1}/{retries}) {url}：{exc}")
                time.sleep(sleep_s)
    raise last_exc


def http_json(url, referer=None):
    raw = http_get(url, referer).decode("utf-8", "ignore").strip()
    return json.loads(raw)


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
    air_ix = (
        aqi_label(aqi) or "未知",
        "空气清新，多开窗通风" if aqi <= 50 else
        "空气不错，正常活动" if aqi <= 100 else
        "敏感人群减少户外活动" if aqi <= 150 else
        "减少户外活动，出门戴口罩",
    )
    return [
        {"name": "穿衣指数", "level": dress[0], "advice": dress[1]},
        {"name": "带伞指数", "level": umbrella[0], "advice": umbrella[1]},
        {"name": "洗车指数", "level": car[0], "advice": car[1]},
        {"name": "运动指数", "level": sport[0], "advice": sport[1]},
        {"name": "防晒指数", "level": sun[0], "advice": sun[1]},
        {"name": "空气指数", "level": air_ix[0], "advice": air_ix[1]},
    ]


def fetch_life(old_life, now):
    qs = urllib.parse.urlencode({
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,"
                   "is_day,precipitation,weather_code,wind_speed_10m,wind_direction_10m",
        "hourly": "temperature_2m,precipitation_probability,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,"
                 "uv_index_max,precipitation_probability_max,wind_speed_10m_max",
        "timezone": "Asia/Shanghai",
        "forecast_days": 2,
    })
    try:
        data = http_json("https://api.open-meteo.com/v1/forecast?" + qs)
        cur, daily, hourly = data["current"], data["daily"], data["hourly"]
    except Exception as exc:
        log(f"今日生活天气抓取失败，保留上一版：{exc}")
        return old_life or {}, False

    code = cur.get("weather_code")
    current = {
        "temp": cur.get("temperature_2m"),
        "feels": cur.get("apparent_temperature"),
        "condition": WEATHER_CODES.get(code, "未知"),
        "code": code,
        "humidity": cur.get("relative_humidity_2m"),
        "wind_kmh": cur.get("wind_speed_10m"),
        "wind_dir": wind_dir(cur.get("wind_direction_10m")),
        "precip_mm": cur.get("precipitation"),
        "is_day": cur.get("is_day"),
    }
    hhmm = lambda iso: (iso or "")[11:16]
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

    times = hourly.get("time") or []
    now_hour = now.strftime("%Y-%m-%dT%H")
    start = next((i for i, t in enumerate(times) if t[:13] >= now_hour), 0)
    hours = []
    for i in range(start, min(start + 8, len(times))):
        hcode = (hourly.get("weather_code") or [None] * len(times))[i]
        hours.append({
            "time": times[i],
            "label": times[i][11:13] + "时",
            "temp": (hourly.get("temperature_2m") or [None] * len(times))[i],
            "rain_prob": (hourly.get("precipitation_probability") or [None] * len(times))[i],
            "condition": WEATHER_CODES.get(hcode, ""),
        })

    air = (old_life or {}).get("air") or {}
    air_ok = False
    try:
        aqs = urllib.parse.urlencode({
            "latitude": LATITUDE,
            "longitude": LONGITUDE,
            "current": "pm2_5,pm10,us_aqi",
            "timezone": "Asia/Shanghai",
        })
        adata = http_json("https://air-quality-api.open-meteo.com/v1/air-quality?" + aqs)
        acur = adata.get("current") or {}
        if acur.get("us_aqi") is not None:
            air = {
                "aqi": acur.get("us_aqi"),
                "pm25": acur.get("pm2_5"),
                "pm10": acur.get("pm10"),
                "label": aqi_label(acur.get("us_aqi")),
            }
            air_ok = True
    except Exception as exc:
        log(f"空气质量抓取失败，保留上一版：{exc}")

    life = {
        "city": CITY_NAME,
        "source": "Open-Meteo",
        "updated_at": now.isoformat(timespec="seconds"),
        "current": current,
        "today": today,
        "air": air,
        "hourly": hours,
        "indices": life_indices(current, today, air),
    }
    log(
        f"今日生活（{CITY_NAME}）：{current['condition']} {current['temp']}°C，"
        f"AQI {air.get('aqi')}（{'实时' if air_ok else '沿用旧值'}），hours={len(hours)}"
    )
    return life, True


def clean_summary(raw):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"(查看全文|阅读全文|点击查看)\s*$", "", text).strip()
    return text[:140].rstrip() + "…" if len(text) > 140 else text


def hot_label(hot):
    try:
        v = int(float(hot))
    except (TypeError, ValueError):
        return ""
    if v >= 10000:
        return f"{v / 10000:.1f}万热度".replace(".0万", "万")
    return f"{v}热度" if v else ""


def fetch_toutiao():
    data = http_json(
        "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "https://www.toutiao.com/",
    )
    items = []
    for x in data.get("data", [])[:20]:
        title = (x.get("Title") or "").strip()
        if not title:
            continue
        url = (x.get("Url") or "").split("?")[0] or (
            "https://www.toutiao.com/search/?keyword=" + urllib.parse.quote(title)
        )
        items.append({
            "rank": len(items) + 1,
            "title": title,
            "url": url,
            "hot": int(float(x.get("HotValue") or 0)),
            "hot_label": hot_label(x.get("HotValue")),
            "label": x.get("Label") or "",
        })
    return items


def fetch_douyin():
    data = http_json(
        "https://www.douyin.com/aweme/v1/web/hot/search/list/"
        "?device_platform=webapp&aid=6383&channel=channel_pc_web&detail_list=1",
        "https://www.douyin.com/",
    )
    items = []
    for x in ((data.get("data") or {}).get("word_list") or [])[:20]:
        title = (x.get("word") or "").strip()
        if not title:
            continue
        items.append({
            "rank": len(items) + 1,
            "title": title,
            "url": "https://www.douyin.com/search/" + urllib.parse.quote(title),
            "hot": int(x.get("hot_value") or 0),
            "hot_label": hot_label(x.get("hot_value")),
            "label": "",
        })
    return items


def fetch_baidu():
    data = http_json(
        "https://top.baidu.com/api/board?platform=pc&tab=realtime",
        "https://top.baidu.com/board?tab=realtime",
    )
    items = []
    for card in (data.get("data") or {}).get("cards", []):
        if card.get("component") != "rankList":
            continue
        for x in card.get("content", [])[:20]:
            title = (x.get("word") or x.get("query") or "").strip()
            if not title:
                continue
            items.append({
                "rank": len(items) + 1,
                "title": title,
                "url": x.get("rawUrl") or x.get("url") or (
                    "https://www.baidu.com/s?wd=" + urllib.parse.quote(title)
                ),
                "hot": int(float(x.get("hotScore") or 0)),
                "hot_label": hot_label(x.get("hotScore")),
                "label": "",
                "summary": clean_summary(x.get("desc") or ""),
            })
        break
    return items


HOT_PLATFORMS = [
    ("toutiao", "今日头条热榜", fetch_toutiao),
    ("douyin", "抖音热点榜", fetch_douyin),
    ("baidu", "百度热搜榜", fetch_baidu),
]


def fetch_hot(old_news, now):
    old_platforms = {
        p.get("id"): p
        for p in (old_news.get("platforms", []) if isinstance(old_news, dict) else [])
    }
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
            platforms.append({
                "id": pid,
                "name": name,
                "updated_at": now.isoformat(timespec="seconds"),
                "items": items,
            })
        elif pid in old_platforms:
            old_p = old_platforms[pid]
            log(f"热榜「{name}」无新数据，保留上一版 {len(old_p.get('items', []))} 条")
            platforms.append(old_p)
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


def trimmed_mean(values):
    med = statistics.median(values)
    kept = [v for v in values if v <= med + 0.5]
    return round(sum(kept) / len(kept), 3), len(kept)


def fetch_oil_provincial():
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

    raw = None
    for url in ("https://www.qiyoujiage.com/", "http://www.qiyoujiage.com/"):
        try:
            raw = http_get(url, retries=1).decode("utf-8", "ignore")
            break
        except Exception as exc:
            log(f"油价源 {url} 失败：{exc}")
    if not raw:
        raise RuntimeError("所有油价网页源均不可达")

    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw)))
    p92, p95 = [], []
    for prov in PROVINCES:
        m = re.search(re.escape(prov) + r"\s+(\d\.\d{2})\s+(\d\.\d{2})\s+\d", text)
        if m:
            p92.append(float(m.group(1)))
            p95.append(float(m.group(2)))
    if len(p92) < 20:
        raise ValueError(f"省级油价只解析到 {len(p92)} 个省份，数据不可信")
    m92, n = trimmed_mean(p92)
    m95, _ = trimmed_mean(p95)
    window = forecast = ""
    wm = re.search(r"下次油价\s*(\d{1,2})月(\d{1,2})日\s*24时调整", text)
    if wm:
        window = f"{int(wm.group(1))}月{int(wm.group(2))}日 24:00"
    fm = re.search(r"预计(上调|下调)\s*(\d+)\s*元/吨\s*\(\s*([\d.]+)元/升\s*-\s*([\d.]+)元/升\s*\)", text)
    if fm:
        forecast = (
            f"初步测算 92 号约{'涨' if fm.group(1) == '上调' else '降'} "
            f"{fm.group(3)}–{fm.group(4)} 元/升"
        )
    return m92, m95, n, window, forecast, "汽油价格网省级价格表"


def update_oil(old_oil, now):
    oil = copy.deepcopy(old_oil or {})
    series = oil.get("series") or []
    if not series:
        return oil
    try:
        mean92, mean95, n, window, forecast, source = fetch_oil_provincial()
    except Exception as exc:
        log(f"油价自动抓取失败，保留上一版：{exc}")
        return oil
    log(f"油价抓取（{source}）：{n} 省均价 92号 {mean92}、95号 {mean95}")
    if window:
        oil["next_window"] = window
    if forecast:
        oil["next_forecast"] = forecast

    last = series[-1]
    baseline = oil.get("auto_check") or {}
    if baseline.get("series_date") != last.get("date"):
        oil["auto_check"] = {
            "mean92": mean92,
            "mean95": mean95,
            "series_date": last.get("date"),
            "source": source,
        }
        log(f"油价基线已校准（对应 {last.get('date')}），本轮不追加")
        return oil

    d92 = round(mean92 - baseline["mean92"], 2)
    d95 = round(mean95 - baseline["mean95"], 2)
    if abs(d92) < 0.05 or abs(d95) < 0.05:
        log(f"油价变化 92号 {d92:+.2f}、95号 {d95:+.2f}，未达阈值，不追加")
        return oil

    last_date = date.fromisoformat(last["date"])
    new92, new95 = round(last["p92"] + d92, 2), round(last["p95"] + d95, 2)
    checks = {
        "同向": (d92 > 0) == (d95 > 0),
        "幅度": abs(d92) <= 0.6 and abs(d95) <= 0.6,
        "间隔": (now.date() - last_date).days >= 7,
        "区间": 4.0 <= new92 <= 12.0 and 4.0 <= new95 <= 13.0,
        "价差": 0.2 <= new95 - new92 <= 0.9,
    }
    failed = [k for k, ok in checks.items() if not ok]
    if failed:
        log(f"油价未通过合理性校验（失败项: {','.join(failed)}，d92={d92:+.2f}，d95={d95:+.2f}）")
        return oil

    adj_date = now.date() - timedelta(days=1) if now.hour < 12 else now.date()
    if adj_date <= last_date:
        adj_date = now.date()
    series.append({"date": adj_date.isoformat(), "p92": new92, "p95": new95})
    oil["series"] = series
    oil["updated_at"] = now.date().isoformat()
    oil["auto_check"] = {
        "mean92": mean92,
        "mean95": mean95,
        "series_date": adj_date.isoformat(),
        "source": source,
    }
    log(f"油价自动追加新一轮 {adj_date}：92号 {new92}、95号 {new95}")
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


def main():
    now = datetime.now(TZ)
    try:
        old = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"data.json 读取失败，退出：{exc}")
        return 2

    new = copy.deepcopy(old)
    life, life_ok = fetch_life(old.get("life", {}), now)
    news, news_ok = fetch_hot(old.get("news", {}), now)
    new_oil = update_oil(old.get("oil", {}), now)

    if not life_ok and not news_ok and substantive({"oil": new_oil}) == substantive({"oil": old.get("oil", {})}):
        log("天气与三大热榜全部失败且油价无变化，跳过写入")
        return 2

    new.pop("tech", None)
    new["life"], new["news"], new["oil"] = life, news, new_oil
    deals = load_deals(now.date())
    if deals is not None:
        new["deals"] = deals
    new["timezone"] = "Asia/Shanghai"
    new["note"] = (
        "今日生活（深圳天气与生活指数）、三大热榜（头条/抖音/百度）每小时更新；"
        "油价自动校验追加；生活线报手动维护、过期自动下架。"
    )

    if substantive(new) == substantive(old):
        hot_counts = "/".join(str(len(p.get("items", []))) for p in news["platforms"])
        log(f"汇总：life_ok={life_ok} news_ok={news_ok} 热榜={hot_counts}；内容无实质变化，不写文件")
        return 0

    new["updated_at"] = now.isoformat(timespec="seconds")
    order = ["updated_at", "timezone", "note", "life", "news", "deals", "oil"]
    new = {k: new[k] for k in order if k in new} | {k: v for k, v in new.items() if k not in order}

    tmp = DATA_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(DATA_FILE)

    hot_counts = "/".join(str(len(p.get("items", []))) for p in news["platforms"])
    log(
        f"data.json 已更新：life_ok={life_ok} news_ok={news_ok} "
        f"热榜={hot_counts} 线报={len(new.get('deals', []))} 更新于 {new['updated_at']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
