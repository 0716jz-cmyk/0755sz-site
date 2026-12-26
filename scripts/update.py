#!/usr/bin/env python3
"""每小时更新 0755sz 个人网站的 data.json（v2，仅 Python 标准库）。

- 科技：抓公开 RSS，经白名单/黑名单关键词过滤，只保留真正的互联网科技，
  每源限量，按内容分类（AI / 芯片硬件 / 互联网 / 手机数码）。
- 新闻：今日头条热榜、抖音热点榜、百度热搜榜三大热榜（公开接口）。
  单平台失败保留该平台上一版；全部失败保留旧数据。
- 羊毛线报：deals-manual.json 手动维护，自动剔除过期、标记临期。
- 油价：自动校验追加。抓汽油价格网省级价格表（或可选聚合数据 API，
  需在 GitHub Secrets 配置 JUHE_OIL_KEY），计算剔除高价地区后的均价，
  与校准基线对比，变化达阈值且通过合理性校验才追加新一轮。
  抖音热榜只有话题标题与热度，没有结构化油价，不能作油价数据源。
- 只在内容实质变化时写文件（忽略 updated_at），避免无意义提交。
"""
import copy
import html
import json
import os
import re
import statistics
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data.json"
DEALS_FILE = ROOT / "deals-manual.json"
TZ = ZoneInfo("Asia/Shanghai")
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = 20

TECH_SOURCES = [
    {"name": "IT之家", "url": "https://www.ithome.com/rss/", "fetch": 30, "cap": 4},
    {"name": "Solidot", "url": "https://www.solidot.org/index.rss", "fetch": 20, "cap": 4},
    {"name": "少数派", "url": "https://sspai.com/feed", "fetch": 20, "cap": 3},
]
TECH_LIMIT = 12

WHITELIST = [
    "AI", "人工智能", "大模型", "智能体", "机器人", "芯片", "半导体", "GPU", "CPU",
    "算力", "数据中心", "云计算", "云服务", "操作系统", "浏览器", "搜索引擎",
    "网络安全", "开源", "编程", "代码", "开发者", "互联网", "短视频", "电商",
    "社交平台", "手机", "智能手机", "电脑", "笔记本", "平板", "折叠屏", "5G", "6G",
    "卫星互联网", "自动驾驶", "新能源汽车", "电动车", "电池", "显示屏",
    "微信", "支付宝", "抖音", "快手", "小红书", "淘宝", "京东", "拼多多", "美团",
    "字节", "腾讯", "阿里", "百度", "华为", "小米", "苹果", "微软", "谷歌", "英伟达",
    "OpenAI", "ChatGPT", "鸿蒙", "安卓", "iOS", "Windows", "Linux", "服务器", "数据库",
    "量子", "航天", "火箭", "无人机", "智能家居", "可穿戴", "智能手表", "耳机",
]
BLACKLIST = [
    "盲盒", "城市漫步", "电影", "综艺", "明星", "拍立得", "退货", "联名", "旅行攻略",
    "旅游攻略", "美食", "探店", "穿搭", "美妆", "护肤", "演唱会", "电视剧",
    "手办", "潮玩", "壁纸", "表情包", "段子", "八卦",
]
CATEGORY_RULES = [
    ("AI", ["AI", "人工智能", "大模型", "智能体", "OpenAI", "ChatGPT", "机器人", "算力", "GPU"]),
    ("芯片硬件", ["芯片", "半导体", "CPU", "电池", "显示屏", "服务器", "数据中心"]),
    ("手机数码", ["手机", "智能手机", "折叠屏", "平板", "笔记本", "电脑", "智能手表", "耳机", "可穿戴", "鸿蒙", "安卓", "iOS"]),
    ("互联网", []),
]


def log(msg):
    print(f"[update] {msg}", flush=True)


def http_get(url, referer=None):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json,text/html,*/*"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def http_json(url, referer=None):
    return json.loads(http_get(url, referer).decode("utf-8", "ignore"))


def localname(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def child_text(elem, names):
    for child in elem:
        if localname(child.tag) in names and child.text and child.text.strip():
            return child.text.strip()
    return ""


def child_link(elem):
    fallback = ""
    for child in elem:
        if localname(child.tag) != "link":
            continue
        if child.text and child.text.strip():
            return child.text.strip()
        href = child.get("href", "").strip()
        if href and child.get("rel", "alternate") == "alternate":
            return href
        fallback = fallback or href
    return fallback


def clean_summary(raw):
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"(查看全文|阅读全文|点击查看)\s*$", "", text).strip()
    if len(text) > 140:
        text = text[:140].rstrip() + "…"
    return text


def parse_date(raw):
    raw = (raw or "").strip()
    if not raw:
        return ""
    dt = None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        pass
    if dt is None:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
    if dt is None:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ).isoformat(timespec="seconds")


def classify_tech(text):
    low = text.lower()
    for cat, kws in CATEGORY_RULES:
        if any(k.lower() in low for k in kws):
            return cat
    return "互联网"


def is_real_tech(title, summary):
    low = f"{title} {summary}".lower()
    if any(b.lower() in low for b in BLACKLIST):
        return False
    return any(w.lower() in low for w in WHITELIST)


def fetch_feed(source):
    root = ET.fromstring(http_get(source["url"]))
    items = [el for el in root.iter() if localname(el.tag) in ("item", "entry")]
    entries = []
    for item in items:
        title = html.unescape(child_text(item, ("title",))).strip()
        url = child_link(item)
        if not title or not url:
            continue
        summary = clean_summary(child_text(item, ("description", "summary", "content")))
        entries.append({
            "title": title, "summary": summary, "url": url, "source": source["name"],
            "published_at": parse_date(child_text(item, ("pubDate", "published", "updated", "date"))),
            "category": classify_tech(f"{title} {summary}"),
        })
        if len(entries) >= source["fetch"]:
            break
    return entries


def fetch_tech(old_items):
    merged, seen, any_ok = [], set(), False
    for source in TECH_SOURCES:
        try:
            entries = fetch_feed(source)
        except Exception as exc:
            log(f"科技源「{source['name']}」失败，跳过：{exc}")
            continue
        if not entries:
            continue
        any_ok = True
        kept = [e for e in entries if is_real_tech(e["title"], e["summary"])][:source["cap"]]
        log(f"科技源「{source['name']}」抓到 {len(entries)} 条，过滤后保留 {len(kept)} 条")
        for entry in kept:
            key = entry["url"].rstrip("/").lower() or entry["title"]  # 保留 query，Solidot 靠 sid 区分
            if key in seen:
                continue
            seen.add(key)
            merged.append(entry)
    if not any_ok:
        log(f"科技全部源失败，保留上一版 {len(old_items)} 条")
        return old_items, False
    merged.sort(key=lambda e: e["published_at"] or "", reverse=True)
    return merged[:TECH_LIMIT], True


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
    raw = http_get("http://www.qiyoujiage.com/").decode("utf-8", "ignore")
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
        forecast = (f"初步测算 92 号约{'涨' if fm.group(1) == '上调' else '降'} "
                    f"{fm.group(3)}–{fm.group(4)} 元/升")
    return m92, m95, n, window, forecast, "汽油价格网省级价格表"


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
    checks = [(d92 > 0) == (d95 > 0), abs(d92) <= 0.6 and abs(d95) <= 0.6,
              (now.date() - last_date).days >= 7,
              4.0 <= new92 <= 12.0 and 4.0 <= new95 <= 13.0,
              0.2 <= new95 - new92 <= 0.9]
    if not all(checks):
        log(f"油价变化未通过合理性校验（d92={d92:+.2f} d95={d95:+.2f}），保留旧数据")
        return oil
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
        log(f"data.json 读取失败，无法保留旧数据，退出：{exc}")
        return 2
    new = copy.deepcopy(old)
    tech, tech_ok = fetch_tech(old.get("tech", []))
    news, news_ok = fetch_hot(old.get("news", {}), now)
    new_oil = update_oil(old.get("oil", {}), now)
    if not tech_ok and not news_ok and \
            substantive({"oil": new_oil}) == substantive({"oil": old.get("oil", {})}):
        log("科技与三大热榜全部失败且油价无变化，本次不修改 data.json")
        return 2
    new["tech"], new["news"], new["oil"] = tech, news, new_oil
    deals = load_deals(now.date())
    if deals is not None:
        new["deals"] = deals
    new["timezone"] = "Asia/Shanghai"
    new["note"] = ("科技 RSS 关键词过滤、三大热榜（头条/抖音/百度）每小时更新；"
                   "油价自动校验追加；生活线报手动维护、过期自动下架。")
    if substantive(new) == substantive(old):
        log("内容无实质变化，不写文件")
        return 0
    new["updated_at"] = now.isoformat(timespec="seconds")
    tmp = DATA_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(DATA_FILE)
    hot_counts = "/".join(str(len(p.get("items", []))) for p in news["platforms"])
    log(f"data.json 已更新：科技 {len(new['tech'])} 条，热榜（头条/抖音/百度）{hot_counts} 条，"
        f"线报 {len(new.get('deals', []))} 条，更新于 {new['updated_at']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
