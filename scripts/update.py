#!/usr/bin/env python3
"""每小时更新 0755sz 个人网站的 data.json（仅 Python 标准库）。

- 科技 / 重点新闻：抓取公开 RSS，只保留标题、截断摘要、原文链接、来源、时间。
- 羊毛线报：读取 deals-manual.json（手动维护），自动剔除过期、标记临期（<=3 天）。
- 油价：不自动抓取（见 update_oil 注释），原样保留 data.json 里的油价数据。
- 任一 RSS 源失败只跳过该源；某板块全部源失败时保留该板块上一版数据；
  全部源都失败时不改 data.json，并以非零状态码退出。
- 只在内容实质变化时写文件（忽略 updated_at 本身），避免无意义的 Git 提交。
"""
import copy
import html
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data.json"
DEALS_FILE = ROOT / "deals-manual.json"
TZ = ZoneInfo("Asia/Shanghai")
USER_AGENT = "Mozilla/5.0 (compatible; 0755sz-site/1.0; +https://www.0755sz.loc.cc)"
TIMEOUT = 20

# RSS 源（2026-12-26 实测可用）。换源时改这里即可：name 显示名、url 地址、
# category 分类标签、limit 该源最多取几条（防止单一源刷屏）。
SOURCES = {
    "tech": [
        {"name": "IT之家", "url": "https://www.ithome.com/rss/", "category": "科技", "limit": 6},
        {"name": "Solidot", "url": "https://www.solidot.org/index.rss", "category": "科技", "limit": 4},
        {"name": "少数派", "url": "https://sspai.com/feed", "category": "效率生活", "limit": 3},
    ],
    "news": [
        {"name": "中新网要闻", "url": "https://www.chinanews.com.cn/rss/importnews.xml", "category": "国内", "limit": 5},
        {"name": "界面新闻", "url": "https://a.jiemian.com/index.php?m=article&a=rss", "category": "财经", "limit": 5},
        {"name": "BBC中文", "url": "https://feeds.bbci.co.uk/zhongwen/simp/rss.xml", "category": "国际", "limit": 4},
    ],
}
SECTION_LIMIT = {"tech": 12, "news": 12}
SUMMARY_MAX = 140


def log(msg):
    print(f"[update] {msg}", flush=True)


def localname(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def child_text(elem, names):
    for child in elem:
        if localname(child.tag) in names and child.text and child.text.strip():
            return child.text.strip()
    return ""


def child_link(elem):
    # RSS: <link>url</link>；Atom: <link href="url"/>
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
    if len(text) > SUMMARY_MAX:
        text = text[:SUMMARY_MAX].rstrip() + "…"
    return text


def parse_date(raw):
    """把 RSS 的各种日期格式统一成 Asia/Shanghai 的 ISO 字符串；解析不了返回空串。"""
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


def fetch_feed(source):
    req = urllib.request.Request(source["url"], headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        payload = resp.read()
    root = ET.fromstring(payload)
    items = [el for el in root.iter() if localname(el.tag) in ("item", "entry")]
    entries = []
    for item in items:
        title = html.unescape(child_text(item, ("title",))).strip()
        url = child_link(item)
        if not title or not url:
            continue
        entries.append({
            "title": title,
            "summary": clean_summary(child_text(item, ("description", "summary", "content"))),
            "url": url,
            "source": source["name"],
            "published_at": parse_date(child_text(
                item, ("pubDate", "published", "updated", "date"))),
            "category": source["category"],
        })
        if len(entries) >= source["limit"]:
            break
    return entries


def fetch_section(section, old_items):
    """抓一个板块。返回 (条目列表, 是否有任一源成功)。全部失败时保留旧数据。"""
    merged, seen, any_ok = [], set(), False
    for source in SOURCES[section]:
        try:
            entries = fetch_feed(source)
        except Exception as exc:  # 网络/解析失败只跳过该源，绝不写空
            log(f"{section} 源「{source['name']}」失败，跳过：{exc}")
            continue
        if not entries:
            log(f"{section} 源「{source['name']}」返回 0 条，跳过")
            continue
        any_ok = True
        log(f"{section} 源「{source['name']}」抓到 {len(entries)} 条")
        for entry in entries:
            key = entry["url"].split("?")[0].rstrip("/").lower() or entry["title"]
            if key in seen:
                continue
            seen.add(key)
            merged.append(entry)
    if not any_ok:
        log(f"{section} 全部源失败，保留上一版 {len(old_items)} 条")
        return old_items, False
    merged.sort(key=lambda e: e["published_at"] or "", reverse=True)
    return merged[:SECTION_LIMIT[section]], True


def load_deals(today):
    """读手动线报，剔除过期、标记临期。文件缺失/损坏时返回 None（保留旧数据）。"""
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
        deadline = deal.get("deadline")
        deal["urgent"] = False
        if deadline:
            try:
                end = date.fromisoformat(str(deadline)[:10])
            except ValueError:
                log(f"线报「{deal['title']}」截止日期格式不对（应为 YYYY-MM-DD），按无期限处理")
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


def update_oil(old_oil):
    """油价占位：原样保留，不自动抓取。

    国内成品油价约每 10 个工作日调整一次（发改委发布），没有稳定、公开、
    允许直接调用的官方接口，第三方油价站的页面结构也常变，硬爬容易抓错价。
    所以油价采用手动追加：每轮调价后，打开 data.json，在 oil.series 数组
    末尾加一条 {"date": "YYYY-MM-DD", "p92": 7.84, "p95": 8.34}
    （全国平均价，单位元/升），同时改 oil.updated_at、next_window、
    next_forecast 和 note。页面曲线、现价、涨跌都会自动按 series 计算。
    以后若找到可靠数据源，只需改这个函数返回新的 oil 字典即可。
    """
    return old_oil


def substantive(data):
    """去掉 updated_at 后的内容，用于判断是否有实质变化。"""
    clone = copy.deepcopy(data)
    clone.pop("updated_at", None)
    return clone


def main():
    now = datetime.now(TZ)
    try:
        old = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"data.json 读取失败，无法保留旧数据，退出：{exc}")
        return 2

    new = copy.deepcopy(old)
    tech, tech_ok = fetch_section("tech", old.get("tech", []))
    news, news_ok = fetch_section("news", old.get("news", []))
    if not tech_ok and not news_ok:
        log("全部 RSS 源失败，本次不修改 data.json")
        return 2
    new["tech"] = tech
    new["news"] = news

    deals = load_deals(now.date())
    if deals is not None:
        new["deals"] = deals
    new["oil"] = update_oil(old.get("oil", {}))
    new["timezone"] = "Asia/Shanghai"

    if substantive(new) == substantive(old):
        log("内容无实质变化，不写文件")
        return 0
    new["updated_at"] = now.isoformat(timespec="seconds")
    tmp = DATA_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(DATA_FILE)
    log(f"data.json 已更新：科技 {len(new['tech'])} 条，新闻 {len(new['news'])} 条，"
        f"线报 {len(new.get('deals', []))} 条，更新于 {new['updated_at']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
