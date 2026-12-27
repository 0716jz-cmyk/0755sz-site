#!/usr/bin/env python3
"""每小时更新 0755sz 个人网站的 data.json（v3.9 配置驱动版，仅 Python 标准库）。

v3.9（借 site_kit 爬虫流水线的四件套，适配轻量站）：
- 源配置化：热榜主/备源的 URL、条目路径、字段路径、线报过滤词、
  城市坐标都在 scripts/sources.json，源改版先改配置不用改代码；
  配置缺失/写坏自动回退代码内置默认，绝不因配置断更。
- 探针：scripts/probe.py 给 URL 或源名，列候选数组路径/正文容器，
  写新源配置前先探结构（尊重 robots，单次请求）。
- 清洗升级：标题/摘要去脚本块、零宽字符、导语图注、跟踪参数，
  摘要在句号处截断。
- 增量与去重：热榜按内容哈希判变，没变不推进时间戳不产生提交；
  线报按标题指纹+规范化链接去重，自动条目保留首次抓取时间。

防断更原则（v3.7）：
- 永不空覆盖：每个数据源（头条/抖音/百度/天气/空气/油价/线报）
  独立隔离，抓取结果先过校验门槛（热榜每平台 >=5 条且标题/链接
  达标、天气关键字段齐全等）才允许替换旧数据；反爬/风控/结构
  变更/网络抖动一律保留旧数据并标记 stale，绝不写空数组。
- 状态可观测：data.json 带 source_status（每源 ok/stale、
  last_success_at、consecutive_failures、last_error），跨运行从
  旧文件读入累加，恢复成功自动清零（自愈）；前端在对应板块
  时间戳旁标注暂未更新，全部正常时不显示警告。
- 拒绝静默：部分源失败打 GitHub Actions ::warning:: 注解；
  全部源失败或任一源连续失败 >=3 次时健康度为 fail，由
  workflow 在数据提交之后才让任务红叉（先落盘、后告警）。
- 提交前校验门 + 原子写（临时文件 fsync 后 rename）。

- 今日生活：Open-Meteo 免费免 key 接口抓深圳天气 + 空气质量，
  推导穿衣/带伞/洗车/运动/防晒/空气等生活指数（仅供参考）。
  城市坐标在下方 CITY_NAME / LATITUDE / LONGITUDE，换城市改这三处。
- 新闻：今日头条热榜、抖音热点榜、百度热搜榜三大热榜（公开接口）。
  单平台失败保留该平台上一版；全部失败保留旧数据。
- 羊毛线报：deals-manual.json 手动维护（优先置顶）+ 线报酷
  sitemap-news 自动补充源（过滤词只收生活优惠，最多 8 条，
  保留 72 小时）；自动剔除过期、标记临期。
- 热榜备源：主源（各平台公开接口）本轮失败时立即切第二组公开
  聚合源（uapis.cn 三平台；抖音/百度另有 xxapi.cn），同样过
  校验门才替换；主备都失败才算该平台失败并保留旧数据。
- 油价：自动校验追加。抓汽油价格网省级价格表（或可选聚合数据 API，
  需在 GitHub Secrets 配置 JUHE_OIL_KEY），计算剔除高价地区后的均价，
  与校准基线对比，变化达阈值且通过合理性校验才追加新一轮。
- 只在内容实质变化时写文件（忽略 updated_at），避免无意义提交。
"""
import copy
import hashlib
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
from datetime import date, datetime, timedelta, timezone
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


def log(msg):
    print(f"[update] {msg}", flush=True)


def warn(msg):
    """部分源失败时打 GitHub Actions 黄标注解，本地运行也可见。"""
    print(f"::warning::{msg}", flush=True)
    log(msg)


class SourceError(Exception):
    """单数据源失败（结构变更/校验未过/风控等），只隔离该源。"""


def _retry_after_seconds(exc):
    raw = (exc.headers.get("Retry-After") or "").strip() if exc.headers else ""
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, int((when - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        return None


def http_get(url, referer=None, retries=2, timeout=TIMEOUT):
    """GET 请求（合规边界内的抖动/风控应对，不做任何绕过手段）。

    - 超时/连接错误/5xx：短退避重试（默认共 3 次，约 1s、3s 带抖动）。
    - 429/403 视为风控：尊重 Retry-After（上限 20s，超了不硬等、
      直接放弃本轮等下一小时自愈），最多再试 1 次、退避拉长；
      不刷请求、不伪造签名、不走代理池。
    - 其他 4xx 不重试直接抛。
    - timeout 为单源预算，慢源不拖垮整轮。
    日志只打 host+path，不打完整 URL，避免 key 等参数进日志。"""
    headers = {"User-Agent": USER_AGENT,
               "Accept": "application/json,text/html,*/*",
               "Accept-Language": "zh-CN,zh;q=0.9"}
    if referer:
        headers["Referer"] = referer
    parts = urllib.parse.urlsplit(url)
    where = f"{parts.scheme}://{parts.netloc}{parts.path}"
    risk_retried = False
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 403):
                wait = _retry_after_seconds(exc)
                if risk_retried or attempt >= retries or (wait is not None and wait > 20):
                    raise SourceError(
                        f"疑似风控 HTTP {exc.code}"
                        + (f"，Retry-After {wait}s" if wait is not None else "")
                        + "，本轮放弃该源、保留旧数据，等下一小时自愈") from exc
                risk_retried = True
                delay = max(wait or 0, 5) + random.uniform(0, 1)
                reason = f"疑似风控 HTTP {exc.code}"
            elif exc.code < 500 or attempt >= retries:
                raise
            else:
                delay = (1 if attempt == 0 else 3) + random.uniform(0, 0.5)
                reason = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            if attempt >= retries:
                raise
            delay = (1 if attempt == 0 else 3) + random.uniform(0, 0.5)
            reason = f"{type(exc).__name__}: {exc}"
        log(f"请求 {where} 失败（{reason}），{delay:.1f}s 后第 {attempt + 2} 次尝试")
        time.sleep(delay)


def describe_payload(data):
    """结构变更排查线索：顶层 keys/类型/长度，不含具体敏感值。"""
    if isinstance(data, dict):
        keys = ", ".join(list(data.keys())[:12])
        return f"dict keys=[{keys}]"
    if isinstance(data, list):
        return f"list len={len(data)}"
    return f"{type(data).__name__}: {str(data)[:80]!r}"


def http_json(url, referer=None, timeout=TIMEOUT):
    raw = http_get(url, referer, timeout=timeout)
    try:
        return json.loads(raw.decode("utf-8", "ignore"))
    except json.JSONDecodeError as exc:
        snippet = re.sub(r"\s+", " ", raw.decode("utf-8", "ignore"))[:200]
        snippet = re.sub(r"(key|token|secret)=[^&\s]+", r"\1=***", snippet, flags=re.I)
        raise SourceError(f"响应不是 JSON（疑似结构变更/反爬页）：{exc}；"
                          f"前200字：{snippet}") from exc



# ---- 源配置（v3.9 配置驱动）：scripts/sources.json ----
# 默认值与 sources.json 同款，配置文件缺失/写坏时回退到这里，
# 保证「改配置」永远不会把站改断更。合并规则：按顶层板块浅合并，
# 板块内以配置文件为准（整板块替换），避免半新半旧拼出怪结构。
SOURCES_FILE = ROOT / "scripts" / "sources.json"
# 内置默认与 sources.json 同款（生成时同步，改源请改 sources.json）
DEFAULT_CONFIG = {'hot': {'max_items': 20,
         'min_items': 5,
         'platforms': [{'fallbacks': [{'fields': {'hot': ['hot_value',
                                                          'extra.info.0',
                                                          'hot'],
                                                  'label': [],
                                                  'summary': [],
                                                  'title': ['title'],
                                                  'url': ['url']},
                                       'name': 'uapis',
                                       'rows': ['list', 'data'],
                                       'url': 'https://uapis.cn/api/v1/misc/hotboard?type=toutiao'}],
                        'id': 'toutiao',
                        'link_rule': 'strip_query_or_search',
                        'name': '今日头条热榜',
                        'primary': {'fields': {'hot': ['HotValue', 'hot_value', 'hot'],
                                               'label': ['Label', 'label'],
                                               'summary': [],
                                               'title': ['Title', 'title'],
                                               'url': ['Url', 'url']},
                                    'name': 'primary',
                                    'referer': 'https://www.toutiao.com/',
                                    'rows': ['data'],
                                    'url': 'https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc'},
                        'search_url': 'https://www.toutiao.com/search/?keyword={q}'},
                       {'fallbacks': [{'fields': {'hot': ['hot_value',
                                                          'extra.info.0',
                                                          'hot'],
                                                  'label': [],
                                                  'summary': [],
                                                  'title': ['title'],
                                                  'url': []},
                                       'name': 'uapis',
                                       'rows': ['list', 'data'],
                                       'url': 'https://uapis.cn/api/v1/misc/hotboard?type=douyin'},
                                      {'fields': {'hot': ['hot_value', 'hot'],
                                                  'label': [],
                                                  'summary': [],
                                                  'title': ['word', 'title'],
                                                  'url': []},
                                       'name': 'xxapi',
                                       'rows': ['data'],
                                       'url': 'https://v2.xxapi.cn/api/douyinhot'}],
                        'id': 'douyin',
                        'link_rule': 'search_only',
                        'name': '抖音热点榜',
                        'primary': {'fields': {'hot': ['hot_value', 'hot'],
                                               'label': [],
                                               'summary': [],
                                               'title': ['word', 'title'],
                                               'url': []},
                                    'name': 'primary',
                                    'referer': 'https://www.douyin.com/',
                                    'rows': ['data.word_list',
                                             'data.list',
                                             'word_list'],
                                    'url': 'https://www.douyin.com/aweme/v1/web/hot/search/list/?device_platform=webapp&aid=6383&channel=channel_pc_web&detail_list=1'},
                        'search_url': 'https://www.douyin.com/search/{q}'},
                       {'fallbacks': [{'fields': {'hot': ['hot_value',
                                                          'extra.info.0',
                                                          'hot'],
                                                  'label': [],
                                                  'summary': ['extra.info.1',
                                                              'desc',
                                                              'summary'],
                                                  'title': ['title'],
                                                  'url': ['url']},
                                       'name': 'uapis',
                                       'rows': ['list', 'data'],
                                       'url': 'https://uapis.cn/api/v1/misc/hotboard?type=baidu'},
                                      {'fields': {'hot': ['hot_value', 'hot'],
                                                  'label': [],
                                                  'summary': ['desc', 'summary'],
                                                  'title': ['word', 'title'],
                                                  'url': ['url']},
                                       'name': 'xxapi',
                                       'rows': ['data'],
                                       'url': 'https://v2.xxapi.cn/api/baiduhot'}],
                        'id': 'baidu',
                        'link_rule': 'raw_or_search',
                        'name': '百度热搜榜',
                        'primary': {'fields': {'hot': ['hotScore', 'hot_score', 'hot'],
                                               'label': [],
                                               'summary': ['desc', 'summary'],
                                               'title': ['word', 'query', 'title'],
                                               'url': ['rawUrl', 'url']},
                                    'name': 'primary',
                                    'referer': 'https://top.baidu.com/board?tab=realtime',
                                    'rows': ['data.cards[component=rankList].content',
                                             'data.cards.0.content'],
                                    'url': 'https://top.baidu.com/api/board?platform=pc&tab=realtime'},
                        'search_url': 'https://www.baidu.com/s?wd={q}'}]},
 'life': {'city': '深圳', 'latitude': 22.54, 'longitude': 114.06},
 'oil': {'urls': ['https://www.qiyoujiage.com/', 'http://www.qiyoujiage.com/']},
 'xianbao': {'blacklist': ['刷单',
                           '套现',
                           '博彩',
                           '菠菜',
                           '贷款',
                           '办卡',
                           '信用卡办理',
                           '灰产',
                           '代充',
                           '赌',
                           '兼职',
                           '代理',
                           '加盟',
                           '炒股',
                           '期货',
                           '虚拟币',
                           'usdt',
                           '挖矿',
                           '破解',
                           '外挂',
                           '卖号',
                           '股票开户',
                           '广告',
                           'bug水'],
             'disallow_segments': ['/smzdm/',
                                   '/link',
                                   '/zb_system/',
                                   '/search',
                                   '/category-smzdm/'],
             'haodan_strong': ['立减金',
                               '云闪付',
                               '消费券',
                               '补贴',
                               '话费',
                               '加油',
                               '油卡',
                               '银行',
                               '工行',
                               '建行',
                               '农行',
                               '中行',
                               '招行',
                               '交行',
                               '邮储'],
             'keep_hours': 72,
             'max_items': 8,
             'min_sitemap_rows': 50,
             'sitemap_url': 'https://new.xianbao.fun/sitemap-news.xml',
             'whitelist': ['立减金',
                           '立减',
                           '优惠券',
                           '领券',
                           '红包',
                           '补贴',
                           '消费券',
                           '满减',
                           '返现',
                           '支付有礼',
                           '云闪付',
                           '加油',
                           '油卡',
                           '话费',
                           '流量',
                           '外卖',
                           '打车',
                           '免费领',
                           '抽奖',
                           '签到',
                           '充值',
                           '停车',
                           '代金券',
                           '银行',
                           '工行',
                           '建行',
                           '农行',
                           '中行',
                           '招行',
                           '交行',
                           '邮储',
                           '广电卡',
                           '电信',
                           '移动',
                           '联通']}}


def load_config():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    try:
        raw = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warn(f"sources.json 读取失败（{exc}），使用代码内置默认配置")
        return cfg, False
    if not isinstance(raw, dict):
        warn("sources.json 顶层不是对象，使用代码内置默认配置")
        return cfg, False
    for section in ("life", "hot", "xianbao", "oil"):
        if isinstance(raw.get(section), dict) and raw[section]:
            cfg[section] = raw[section]
    # 热榜平台列表是配置的核心，空/坏就整段回退（由下方内置平台表兜底）
    plats = (cfg.get("hot") or {}).get("platforms")
    if not isinstance(plats, list) or not plats:
        cfg["hot"] = copy.deepcopy(DEFAULT_CONFIG["hot"])
        return cfg, False
    return cfg, True


CFG, CFG_FROM_FILE = load_config()

# ---- 今日生活（天气）配置：改 scripts/sources.json 的 life 板块 ----
CITY_NAME = str((CFG.get("life") or {}).get("city") or "深圳")
LATITUDE = float((CFG.get("life") or {}).get("latitude") or 22.54)
LONGITUDE = float((CFG.get("life") or {}).get("longitude") or 114.06)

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


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def fetch_life(old_life, now):
    """抓 Open-Meteo 天气 + 空气质量（两源独立隔离）。

    返回 (life, life_ok, air_ok, life_error, air_error)。
    天气关键字段不齐（结构变更）按失败处理、保留上一版整份；
    空气失败只保留旧空气，天气照常更新。"""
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
        data = http_json("https://api.open-meteo.com/v1/forecast?" + qs, timeout=15)
        cur = data.get("current") if isinstance(data, dict) else None
        daily = data.get("daily") if isinstance(data, dict) else None
        hourly = data.get("hourly") if isinstance(data, dict) else None
        if not all(isinstance(x, dict) for x in (cur, daily, hourly)):
            raise SourceError(f"天气响应结构变更：{describe_payload(data)}")
        missing = [k for k in ("temperature_2m", "apparent_temperature",
                               "weather_code") if not _is_num(cur.get(k))]
        if missing or not _is_num((daily.get("temperature_2m_max") or [None])[0]) \
                or not _is_num((daily.get("temperature_2m_min") or [None])[0]) \
                or len(hourly.get("time") or []) < 8:
            raise SourceError(
                f"天气关键字段不齐（缺 {missing or 'daily/hourly'}），"
                f"current keys={list(cur.keys())[:12]}，不覆盖旧数据")
    except Exception as exc:
        warn(f"今日生活天气抓取失败，保留上一版：{exc}")
        return old_life or {}, False, False, str(exc), ""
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
    air_ok, air_error = True, ""
    try:
        aqs = urllib.parse.urlencode({
            "latitude": LATITUDE, "longitude": LONGITUDE,
            "current": "pm2_5,pm10,us_aqi", "timezone": "Asia/Shanghai"})
        adata = http_json("https://air-quality-api.open-meteo.com/v1/air-quality?" + aqs,
                          timeout=10)
        acur = adata.get("current") if isinstance(adata, dict) else None
        if not isinstance(acur, dict) or not _is_num(acur.get("us_aqi")):
            raise SourceError(f"空气响应结构变更：{describe_payload(adata)}")
        air = {"aqi": acur.get("us_aqi"), "pm25": acur.get("pm2_5"),
               "pm10": acur.get("pm10"), "label": aqi_label(acur.get("us_aqi"))}
    except Exception as exc:
        air_ok, air_error = False, str(exc)
        warn(f"空气质量抓取失败，保留上一版空气数据：{exc}")
    life = {
        "city": CITY_NAME, "source": "Open-Meteo",
        "updated_at": now.isoformat(timespec="seconds"),
        "current": current, "today": today, "air": air,
        "hourly": hours, "indices": life_indices(current, today, air),
    }
    log(f"今日生活（{CITY_NAME}）：{current['condition']} {current['temp']}°C，"
        f"体感 {current['feels']}°C，今日 {today['min']}~{today['max']}°C，"
        f"降雨概率 {today['rain_prob']}%，AQI {air.get('aqi')}")
    return life, True, air_ok, "", air_error


def safe_int(value):
    """热度等数值容错：接口偶尔返回字符串/空值时不让整平台失败。"""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def safe_url(url, fallback):
    """只放行 http/https 链接，其余（javascript: 等）用兜底搜索链接。"""
    url = str(url or "").strip()
    if url.startswith(("https://", "http://")):
        return canonical_url(url)
    return fallback


# 跟踪参数：分享/统计用的尾巴，去掉不影响打开，还能让去重更准。
# 只删已知跟踪键，不动签名类参数（sign/token 等一律保留）。
TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term",
                   "utm_content", "spm", "from", "referer", "ref",
                   "share_token", "share_source", "timestamp"}


def canonical_url(url):
    """规范化链接：去跟踪参数、去 fragment、host 小写。解析失败原样返回。"""
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return str(url or "").strip()
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query)
                 if k.lower() not in TRACKING_PARAMS]
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc.lower(), parts.path,
             urllib.parse.urlencode(query), ""))
    except ValueError:
        return str(url or "").strip()


_ZERO_WIDTH = re.compile("[\u200b-\u200f\ufeff\u00ad]")
_JUNK_PHRASES = re.compile(
    r"(查看全文|阅读全文|点击查看|展开全文|收起全文|责任编辑[:：]?\S*|"
    r"封面图[:：]?|图片来源[:：]?\S*|（\s*via\s*）|\(\s*via\s*\))",
    re.I)


def clean_text(raw, limit=0):
    """清洗升级（借 site_kit clean_content 的思路，纯文本版）：
    去脚本/样式块与注释、标签转空格、实体双重解码、零宽字符、
    导语图注类套话、多余空白；limit>0 时在句号/分号处截断。"""
    text = str(raw or "")
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"<(script|style|noscript|iframe)\b[^>]*>.*?</\1>",
                  " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(html.unescape(text))
    text = _ZERO_WIDTH.sub("", text)
    text = _JUNK_PHRASES.sub(" ", text)
    text = re.sub(r"[ \t\u3000\xa0]+", " ", text)
    text = re.sub(r"\s*([，。；：！？、])\s*", r"\1", text)
    text = re.sub(r"([，。；：！？])\1+", r"\1", text).strip(" \t\r\n|·-—")
    if limit and len(text) > limit:
        cut = text[:limit]
        # 在最后一个句读处断句，避免半句话；断点太靠前就硬截
        m = list(re.finditer(r"[。；！？]", cut))
        if m and m[-1].start() >= limit * 0.55:
            text = cut[:m[-1].start() + 1]
        else:
            text = cut.rstrip("，。；：、 ") + "…"
    return text


def clean_title(raw, limit=120):
    """标题清洗：同 clean_text，但不砍标点结构，只去套话与空白。"""
    text = clean_text(raw)
    text = re.sub(r"^(【[^】]{1,12}】)\s*", r"\1", text)
    return text[:limit].strip()


def clean_summary(raw):
    return clean_text(raw, limit=140)


def title_fingerprint(title):
    """去重指纹：只留中英文数字，大小写/标点/空白差异不算两条。"""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "",
                  str(title or "").lower())


def dedupe_items(items, key_title="title", key_url="url", use_url=True):
    """按标题指纹（及可选规范化链接）去重，保留先出现的一条。
    手动线报多条共用同一个专题页链接，只按标题指纹去重，
    use_url=False，避免把不同活动误杀。返回 (kept, dropped)。"""
    seen_t, seen_u, kept, dropped = set(), set(), [], 0
    for it in items or []:
        fp = title_fingerprint(it.get(key_title))
        url = canonical_url(it.get(key_url) or "")
        if (fp and fp in seen_t) or (use_url and url and url in seen_u):
            dropped += 1
            continue
        if fp:
            seen_t.add(fp)
        if url:
            seen_u.add(url)
        kept.append(it)
    return kept, dropped


def items_content_hash(items):
    """热榜内容哈希：标题+链接序列的指纹，判变用（增量借鉴）。"""
    raw = "\n".join(f"{it.get('title', '')}\t{it.get('url', '')}"
                    for it in items or [])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def hot_label(hot):
    try:
        v = int(float(hot))
    except (TypeError, ValueError):
        return ""
    if v >= 10000:
        return f"{v / 10000:.1f}万热度".replace(".0万", "万")
    return f"{v}热度" if v else ""


# ---- 热榜：配置驱动抓取（v3.9）----
# 平台/主备源/字段路径全在 scripts/sources.json 的 hot.platforms，
# 这里只剩通用引擎：按候选路径依次取条目数组与字段（site_kit
# 选择器数组的 JSON 版），源改版改配置即可，先用 probe.py 探结构。
# 主源失败立即切备源、同样过校验门、主源恢复自动切回的策略不变。
HOT_MIN_ITEMS = int((CFG.get("hot") or {}).get("min_items") or 5)
HOT_MAX_ITEMS = int((CFG.get("hot") or {}).get("max_items") or 20)


def pick_path(obj, path):
    """按点路径取值：data.word_list / extra.info.0（数字段取下标）/
    data.cards[component=rankList].content（在数组里按字段值找元素）。
    任一步对不上返回 None，不抛异常，交给候选路径兜底。"""
    cur = obj
    for seg in str(path or "").split("."):
        if not seg:
            continue
        m = re.match(r"^([^\[]+)\[([^=\]]+)=([^\]]*)\]$", seg)
        if m:
            key, fkey, fval = m.groups()
            cur = cur.get(key) if isinstance(cur, dict) else None
            if not isinstance(cur, list):
                return None
            cur = next((x for x in cur
                        if isinstance(x, dict)
                        and str(x.get(fkey)) == fval), None)
            if cur is None:
                return None
            continue
        if seg.isdigit():
            idx = int(seg)
            cur = cur[idx] if isinstance(cur, list) and idx < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(seg)
        else:
            return None
        if cur is None:
            return None
    return cur


def pick_first(obj, paths):
    """候选路径依次尝试，第一个非空命中胜出。"""
    for path in paths or []:
        got = pick_path(obj, path)
        if got not in (None, "", []):
            return got
    return None


def _parse_hot_value(raw):
    """热度容错：数字、'790万'、'热度: 123' 都能解析。"""
    if _is_num(raw):
        return safe_int(raw)
    m = re.search(r"([\d.]+)\s*(万)?", str(raw or ""))
    if not m:
        return 0
    return int(float(m.group(1)) * (10000 if m.group(2) else 1))


def fetch_hot_source(platform, source_cfg):
    """按配置抓一个热榜源（主源或备源），返回标准化 items。"""
    data = http_json(source_cfg["url"], source_cfg.get("referer"),
                     timeout=15)
    # xxapi 类接口用 code 字段报状态，非 200 视为失败切下一源
    if isinstance(data, dict) and "code" in data \
            and str(data.get("code")) not in ("200", "0"):
        raise SourceError(
            f"{platform['id']}/{source_cfg.get('name')} 返回 code="
            f"{data.get('code')} msg={str(data.get('msg') or '')[:80]}")
    rows = pick_first(data, source_cfg.get("rows"))
    if not isinstance(rows, list):
        raise SourceError(
            f"{platform['name']}（{source_cfg.get('name')}）条目路径未命中"
            f" {source_cfg.get('rows')}，响应结构：{describe_payload(data)}；"
            f"可用 probe.py --source {platform['id']} 探新结构")
    fields = source_cfg.get("fields") or {}
    search_url = platform.get("search_url") or ""
    items = []
    for x in rows:
        if not isinstance(x, dict):
            continue
        title = clean_title(pick_first(x, fields.get("title")))
        if not title:
            continue
        fallback = search_url.replace("{q}", urllib.parse.quote(title)) \
            if search_url else ""
        rule = platform.get("link_rule") or "raw_or_search"
        if rule == "search_only":
            # 抖音：存搜索页链接，手机端免登录可开（用户实测），
            # 桌面端前端改写为头条搜索。标题/热度不变。
            url = fallback
        elif rule == "strip_query_or_search":
            raw_url = str(pick_first(x, fields.get("url")) or "").split("?")[0]
            url = safe_url(raw_url, fallback)
        else:
            url = safe_url(pick_first(x, fields.get("url")), fallback)
        hot = _parse_hot_value(pick_first(x, fields.get("hot")))
        item = {"rank": len(items) + 1, "title": title, "url": url,
                "hot": hot, "hot_label": hot_label(hot),
                "label": clean_text(pick_first(x, fields.get("label")),
                                    limit=12)}
        summary = clean_summary(pick_first(x, fields.get("summary")))
        if summary:
            item["summary"] = summary
        items.append(item)
    items, dropped = dedupe_items(items)
    if dropped:
        log(f"热榜「{platform['name']}」去重 {dropped} 条"
            f"（标题指纹/链接重复）")
    items = items[:HOT_MAX_ITEMS]
    for i, it in enumerate(items, 1):
        it["rank"] = i
    return items


def validate_hot_items(name, items):
    """校验门：条数/标题非空率/链接合法率达标才允许替换旧数据。"""
    if not isinstance(items, list) or len(items) < HOT_MIN_ITEMS:
        raise SourceError(f"「{name}」只抓到 {len(items) if isinstance(items, list) else 0} 条"
                          f"（门槛 {HOT_MIN_ITEMS}），疑似风控/结构变更，不覆盖旧数据")
    titled = sum(1 for x in items if str(x.get("title") or "").strip())
    linked = sum(1 for x in items
                 if str(x.get("url") or "").startswith(("https://", "http://")))
    if titled / len(items) < 0.9 or linked / len(items) < 0.9:
        raise SourceError(f"「{name}」标题非空 {titled}/{len(items)}、"
                          f"链接合法 {linked}/{len(items)}，未达 90%，不覆盖旧数据")
    if len(items) < 15:
        log(f"热榜「{name}」只有 {len(items)} 条（正常 20），已过门槛但偏少，留意风控")


def fetch_hot(old_news, now):
    """三平台独立隔离 + 备源切换 + 内容哈希判变。返回
    (news, any_ok, results)，results: {pid: (ok, error, source,
    primary_error)}，source 为 primary/fallback/''（主备都失败）。
    主源失败立即试备源，备源同样过校验门；主备都失败才保留旧数据。
    新抓内容与上一版哈希相同（榜单没变）时复用旧条目与旧时间戳，
    不制造无意义提交，但本轮成功照常计入 source_status。"""
    old_platforms = {}
    if isinstance(old_news, dict):
        for pl in old_news.get("platforms", []):
            if isinstance(pl, dict):
                old_platforms[pl.get("id")] = pl
    platforms, any_ok, results = [], False, {}
    for platform in (CFG.get("hot") or {}).get("platforms") or []:
        pid, name = platform["id"], platform["name"]
        items, source, primary_error = None, "", ""
        try:
            cand = fetch_hot_source(platform, platform["primary"])
            validate_hot_items(name, cand)
            items, source = cand, "primary"
        except Exception as exc:
            primary_error = str(exc)
            warn(f"热榜「{name}」主源失败，尝试备源：{exc}")
            for fb_cfg in platform.get("fallbacks") or []:
                try:
                    cand = fetch_hot_source(platform, fb_cfg)
                    validate_hot_items(name, cand)
                    items, source = cand, "fallback"
                    warn(f"热榜「{name}」已切换备源 {fb_cfg.get('name')}，"
                         f"抓到 {len(cand)} 条"
                         f"（主源错误：{primary_error[:120]}）")
                    break
                except Exception as fb_exc:
                    warn(f"热榜「{name}」备源 {fb_cfg.get('name')} "
                         f"也失败：{fb_exc}")
        if items is None:
            results[pid] = (False, primary_error, "", primary_error)
            if pid in old_platforms:
                old_items = old_platforms[pid].get("items") or []
                log(f"热榜「{name}」主备都失败，继续展示上一版 {len(old_items)} 条"
                    f"（{old_platforms[pid].get('updated_at') or '时间未知'}）")
                platforms.append(old_platforms[pid])
            else:
                platforms.append({"id": pid, "name": name, "updated_at": "",
                                  "items": [], "content_hash": ""})
            continue
        any_ok = True
        results[pid] = (True, "", source, primary_error)
        digest = items_content_hash(items)
        old_pl = old_platforms.get(pid) or {}
        old_digest = old_pl.get("content_hash") or \
            items_content_hash(old_pl.get("items") or [])
        if digest == old_digest and old_pl.get("items"):
            log(f"热榜「{name}」内容未变（哈希 {digest}，{source}），"
                f"复用上一版时间戳 {old_pl.get('updated_at')}")
            kept = copy.deepcopy(old_pl)
            kept["content_hash"] = digest
            platforms.append(kept)
            continue
        log(f"热榜「{name}」抓到 {len(items)} 条（{source}），"
            f"榜首：{items[0]['title']}")
        platforms.append({"id": pid, "name": name,
                          "updated_at": now.isoformat(timespec="seconds"),
                          "items": items, "content_hash": digest})
    return {"platforms": platforms}, any_ok, results


def load_deals(today):
    """返回 (deals 或 None, ok, error)。文件坏/结构错保留上一版；
    全部过期导致空列表是正常状态，不算失败。"""
    try:
        raw = json.loads(DEALS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warn(f"deals-manual.json 读取失败，保留上一版线报：{exc}")
        return None, False, str(exc)
    items = raw.get("deals") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        warn(f"deals-manual.json 结构异常（{describe_payload(raw)}），保留上一版线报")
        return None, False, "deals-manual.json 结构异常"
    deals = []
    for item in items:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        deal = dict(item)
        deal["title"] = clean_title(deal.get("title"), limit=80)
        if deal.get("summary"):
            deal["summary"] = clean_summary(deal["summary"])
        deal["urgent"] = False
        if deal.get("deadline"):
            try:
                end = date.fromisoformat(str(deal["deadline"])[:10])
            except ValueError:
                end = None
                log(f"线报 deadline 格式无法解析（{deal['deadline']!r}），"
                    f"不会自动下架，请检查 deals-manual.json：{deal['title']}")
            if end is not None:
                if end < today:
                    log(f"线报已过期，下架：{deal['title']}")
                    continue
                deal["urgent"] = (end - today).days <= 3
        if deal.get("url"):
            deal["url"] = safe_url(deal["url"], "")
            if not deal["url"]:
                log(f"线报 url 不是 http/https，已去掉链接：{deal['title']}")
        deals.append(deal)
    deals, dropped = dedupe_items(deals, use_url=False)
    if dropped:
        log(f"手动线报指纹去重 {dropped} 条（同题/同链接重复维护）")
    deals.sort(key=lambda d: (d.get("deadline") is None, d.get("deadline") or ""))
    log(f"线报：手动维护 {len(items)} 条，有效 {len(deals)} 条")
    return deals, True, ""


# ---- 羊毛线报自动补充源：线报酷（new.xianbao.fun）----
# 合规：robots.txt 对 User-agent:* 允许抓取正文，仅 Disallow
# /smzdm/、/link、/zb_system/、/search、/category-smzdm/，本脚本
# 只抓 robots 里声明的 sitemap-news.xml（标题/链接/发布时间），
# 每小时 1 次，不碰 Disallow 路径，不抓详情页。首页有 WAF
# 「访问确认」页，不绕过——sitemap 是站方公开声明的入口。
# 过滤词可调：白名单命中才收，黑名单命中排除。
_XB = CFG.get("xianbao") or {}
XIANBAO_SITEMAP = _XB.get("sitemap_url") or "https://new.xianbao.fun/sitemap-news.xml"
XIANBAO_MAX_ITEMS = int(_XB.get("max_items") or 8)
XIANBAO_KEEP_HOURS = int(_XB.get("keep_hours") or 72)
XIANBAO_MIN_ROWS = int(_XB.get("min_sitemap_rows") or 50)
XIANBAO_DISALLOW = _XB.get("disallow_segments") or [
    "/smzdm/", "/link", "/zb_system/", "/search", "/category-smzdm/"]
# 强优惠词：命中任一才收（生活优惠导向）。词表在 sources.json 可调。
DEAL_WHITELIST = _XB.get("whitelist") or []
# 风险/无关词：命中即排除
DEAL_BLACKLIST = _XB.get("blacklist") or []
# 好单（/haodan/）多为商品好价，只收银行/支付/通信类强信号，
# 避免商品帖刷屏线报库
DEAL_HAODAN_STRONG = _XB.get("haodan_strong") or []


def _deal_category(title):
    if any(w in title for w in ("加油", "油卡", "停车", "打车", "etc", "ETC")):
        return "fuel", "加油出行"
    if any(w in title for w in ("银行", "工行", "建行", "农行", "中行",
                                "招行", "交行", "邮储", "立减", "云闪付",
                                "支付", "红包", "返现")):
        return "bank", "银行立减"
    return "life", "生活消费"


def _deal_title_ok(title, url):
    t = title.lower()
    if any(w.lower() in t for w in DEAL_BLACKLIST):
        return False
    # 「0元」要防 90元/290元 误命中
    if re.search(r"(?<!\d)0元", title):
        return True
    if "/haodan/" in url:
        return any(w in title for w in DEAL_HAODAN_STRONG)
    return any(w.lower() in t for w in DEAL_WHITELIST)


def fetch_xianbao(old_auto, now):
    """抓线报酷 sitemap-news 过滤生活优惠。返回 (auto_items, ok, error)。
    失败保留上一轮自动条目（仍受 72 小时时效约束），不影响手动源。"""
    def fresh(items):
        kept = []
        for it in items or []:
            pub = it.get("published_at") or it.get("fetched_at") or ""
            try:
                when = datetime.fromisoformat(str(pub).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=TZ)
            except ValueError:
                continue
            if now - when.astimezone(TZ) <= timedelta(hours=XIANBAO_KEEP_HOURS):
                kept.append(it)
        return kept
    try:
        raw = http_get(XIANBAO_SITEMAP, retries=1, timeout=15).decode("utf-8", "ignore")
        rows = re.findall(
            r"<loc>(.*?)</loc>.*?<news:publication_date>(.*?)</news:publication_date>"
            r"<news:title>(.*?)</news:title>", raw, re.S)
        if len(rows) < XIANBAO_MIN_ROWS:
            raise SourceError(f"线报酷 sitemap 只解析到 {len(rows)} 条"
                              f"（疑似 WAF/结构变更），不覆盖旧自动条目")
    except Exception as exc:
        warn(f"线报酷自动源抓取失败，保留上一轮自动条目：{exc}")
        return fresh(old_auto)[:XIANBAO_MAX_ITEMS], False, str(exc)
    hits, seen = [], set()
    for url, pub, title in rows:
        url = safe_url(html.unescape(url.strip()), "")
        title = clean_title(html.unescape(title), limit=80)
        if not url or not title or url in seen:
            continue
        # 遵守 robots：Disallow 路径一律不收
        if any(seg in url for seg in XIANBAO_DISALLOW):
            continue
        if not _deal_title_ok(title, url):
            continue
        seen.add(url)
        cat, cat_label = _deal_category(title)
        hits.append({
            "title": title, "category": cat, "category_label": cat_label,
            "value": "", "summary": "线报酷自动抓取，规则与截止时间以原文为准。",
            "note": "", "url": url, "deadline": None,
            "deadline_label": "以原文为准", "urgent": False,
            "checked_at": now.date().isoformat(),
            "source": "xianbao", "source_label": "线报酷 · 自动",
            "published_at": pub.strip(),
            "fetched_at": now.isoformat(timespec="seconds"),
        })
    # 与上一轮自动条目合并（72 小时内）：同链接/同标题指纹视为
    # 同一条，保留首次抓取时间（增量语义），内容以新抓为准；
    # 去重后按发布时间倒序
    merged = {}
    for it in fresh(old_auto):
        merged[canonical_url(it.get("url") or "")] = it
    for it in hits:
        key = canonical_url(it["url"])
        prev = merged.get(key)
        if prev and prev.get("fetched_at"):
            it = {**it, "fetched_at": prev["fetched_at"]}
        merged[key] = it
    items = sorted(merged.values(),
                   key=lambda x: x.get("published_at") or "", reverse=True)
    items, dropped = dedupe_items(items)
    if dropped:
        log(f"线报酷自动源指纹去重 {dropped} 条（同题不同链接）")
    items = items[:XIANBAO_MAX_ITEMS]
    log(f"线报酷自动源：sitemap {len(rows)} 条，过滤命中 {len(hits)} 条，"
        f"合并保留 {len(items)} 条（上限 {XIANBAO_MAX_ITEMS}，72 小时时效）")
    for it in items[:3]:
        log(f"  自动线报样例：[{it['category_label']}] {it['title']}")
    return items, True, ""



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
        data = http_json("https://apis.juhe.cn/gnyj/query?key=" + urllib.parse.quote(key), timeout=15)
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
    oil_urls = (CFG.get("oil") or {}).get("urls") or \
        ["https://www.qiyoujiage.com/", "http://www.qiyoujiage.com/"]
    for url, retries in [(u, 0 if u.startswith("https") else 2)
                         for u in oil_urls]:
        try:
            raw = http_get(url, retries=retries, timeout=15).decode("utf-8", "ignore")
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
    之后只用均价变化量推算新一轮全国平均价。不可信则保留旧数据。
    返回 (oil, ok, error)：抓取/解析成功即 ok（未达阈值不追加、
    校验未过保留旧价都属正常）；抓取失败才算源失败。"""
    oil = copy.deepcopy(old_oil or {})
    series = oil.get("series") or []
    if not series:
        warn("油价序列为空，无法自动校验，保留现状")
        return oil, False, "油价序列为空"
    try:
        mean92, mean95, n, window, forecast, source = fetch_oil_provincial()
    except Exception as exc:
        warn(f"油价自动抓取失败，保留上一版：{exc}")
        return oil, False, str(exc)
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
        return oil, True, ""
    d92 = round(mean92 - baseline["mean92"], 2)
    d95 = round(mean95 - baseline["mean95"], 2)
    if abs(d92) < 0.05 or abs(d95) < 0.05:
        log(f"油价均价变化 92号 {d92:+.2f}、95号 {d95:+.2f}，未达调价阈值，不追加")
        return oil, True, ""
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
        return oil, True, ""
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
    return oil, True, ""


SOURCE_IDS = ["toutiao", "douyin", "baidu", "life", "air", "oil", "deals", "xianbao"]
SOURCE_NAMES = {"toutiao": "今日头条", "douyin": "抖音", "baidu": "百度",
                "life": "天气", "air": "空气质量", "oil": "油价", "deals": "线报",
                "xianbao": "线报酷"}
FAIL_ALERT_THRESHOLD = 3  # 任一源连续失败达此次数 -> 健康度 fail（红叉+邮件）


# 公开 data.json 的 last_error 只存错误码类别（v3.10 脱敏）：
# 完整错误原文可能含接口地址/异常文本，只进 Actions 日志，不上 CDN。
_ERROR_CODE_RE = re.compile(r"^E_[A-Z0-9_]+$")


def error_code(error):
    """把任意错误原文映射为公开错误码；已是错误码的原样保留（旧值兼容），
    空值返回空串。映射只看类别关键词，不回显原文任何片段。"""
    text = str(error or "").strip()
    if not text:
        return ""
    if _ERROR_CODE_RE.match(text):
        return text
    low = text.lower()
    if "主源失败已切备源" in text or "primary" in low and "fallback" in low:
        return "E_PRIMARY_FALLBACK"
    m = re.search(r"http\s*(\d{3})", low)
    if m:
        code = int(m.group(1))
        if code in (403, 429):
            return f"E_HTTP_{code}"
        if code >= 500:
            return "E_HTTP_5XX"
        return f"E_HTTP_{code}"
    if "timeout" in low or "timed out" in low or "超时" in text:
        return "E_TIMEOUT"
    if "不是 json" in text or "jsondecode" in low or "结构变更" in text or "解析" in text:
        return "E_PARSE"
    if any(k in low for k in ("urlerror", "connection", "network", "dns",
                              "name or service", "ssl", "eof")) or "连接" in text:
        return "E_NETWORK"
    return "E_UNKNOWN"


def init_source_status(old):
    """从旧 data.json 读入跨运行状态；旧文件无 source_status 时
    兼容初始化（last_success 用各板块已有时间推断，失败计数 0）。"""
    raw = old.get("source_status") if isinstance(old, dict) else None
    status = {}
    platform_time = {}
    news = old.get("news") if isinstance(old, dict) else None
    if isinstance(news, dict):
        for pl in news.get("platforms", []):
            if isinstance(pl, dict):
                platform_time[pl.get("id")] = pl.get("updated_at") or ""
    inferred = {"life": (old.get("life") or {}).get("updated_at") or "",
                "air": (old.get("life") or {}).get("updated_at") or "",
                "oil": old.get("updated_at") or "",
                "deals": old.get("updated_at") or ""}
    for sid in SOURCE_IDS:
        prev = raw.get(sid) if isinstance(raw, dict) else None
        if isinstance(prev, dict):
            status[sid] = {
                "state": "stale" if prev.get("state") == "stale" else "ok",
                "last_success_at": prev.get("last_success_at") or "",
                "consecutive_failures": safe_int(prev.get("consecutive_failures")),
                "last_error": error_code(prev.get("last_error")),
                "source": str(prev.get("source") or ""),
                "primary_failures": safe_int(prev.get("primary_failures")),
            }
        else:
            status[sid] = {
                "state": "ok",
                "last_success_at": platform_time.get(sid) or inferred.get(sid) or "",
                "consecutive_failures": 0,
                "last_error": "",
                "source": "",
                "primary_failures": 0,
            }
    return status


def apply_source_results(status, results, now):
    """results: {sid: (ok, error)} 或热榜 (ok, error, source, primary_error)。
    成功清零（自愈）；备源顶上算成功（不计失败、不标红），但单独记
    primary_failures 与 source=fallback，主源恢复自动切回并清零。"""
    stamp = now.isoformat(timespec="seconds")
    for sid, result in results.items():
        if result is None:  # 本轮未测（如天气失败时空气不重复计）
            continue
        ok, error = result[0], result[1]
        source = result[2] if len(result) > 2 else ""
        primary_error = result[3] if len(result) > 3 else ""
        entry = status[sid]
        if ok and source == "fallback":
            warn(f"{sid} 主源失败已切备源（完整错误仅日志）：{primary_error}")
            entry.update(state="ok", last_success_at=stamp,
                         consecutive_failures=0, source="fallback",
                         primary_failures=entry.get("primary_failures", 0) + 1,
                         last_error="E_PRIMARY_FALLBACK")
        elif ok:
            entry.update(state="ok", last_success_at=stamp,
                         consecutive_failures=0, last_error="",
                         source=source or entry.get("source", ""),
                         primary_failures=0 if source == "primary"
                         else entry.get("primary_failures", 0))
        else:
            warn(f"{sid} 本轮失败（完整错误仅日志）：{error or '未知错误'}")
            entry.update(state="stale",
                         consecutive_failures=entry["consecutive_failures"] + 1,
                         last_error=error_code(error or "未知错误"))
            if source == "" and primary_error:
                entry["primary_failures"] = entry.get("primary_failures", 0) + 1
    return status


def health_of(status, results):
    """ok=全成功且主源；warn=部分失败或有平台靠备源顶着；
    fail=全部失败或任一源主备都失败连续达阈值。
    返回 (health, failed, degraded)：degraded 为备源顶上的平台。"""
    failed = [sid for sid, r in results.items() if r is not None and not r[0]]
    degraded = [sid for sid, r in results.items()
                if r is not None and r[0] and len(r) > 2 and r[2] == "fallback"]
    tested = [r for r in results.values() if r is not None]
    if failed and (len(failed) == len(tested) or any(
            status[sid]["consecutive_failures"] >= FAIL_ALERT_THRESHOLD
            for sid in failed)):
        return "fail", failed, degraded
    if failed or degraded:
        return "warn", failed, degraded
    return "ok", failed, degraded


def substantive(data):
    """内容实质比较：忽略各时间戳与 source_status 的 last_success_at/
    last_error（每轮都变），但 state/连续失败计数变化算实质变化，
    保证失败标记与恢复清零一定落盘、前端能显示。"""
    clone = copy.deepcopy(data)
    clone.pop("updated_at", None)
    life = clone.get("life")
    if isinstance(life, dict):
        life.pop("updated_at", None)
    news = clone.get("news")
    if isinstance(news, dict):
        for pl in news.get("platforms", []):
            if isinstance(pl, dict):
                pl.pop("updated_at", None)
    status = clone.get("source_status")
    if isinstance(status, dict):
        for entry in status.values():
            if isinstance(entry, dict):
                entry.pop("last_success_at", None)
                entry.pop("last_error", None)
    return clone


def validate_data(new, old):
    """提交前校验门：不过校验绝不写文件。原则是「不回退」——
    热榜每平台 >=5 条（旧数据本就不足 5 时不要求凭空变多，
    但不得比旧的更少）；life 关键字段齐全；deals/oil 结构合法。"""
    problems = []
    old_counts = {}
    for pl in ((old.get("news") or {}).get("platforms") or []):
        if isinstance(pl, dict):
            old_counts[pl.get("id")] = len(pl.get("items") or [])
    platforms = ((new.get("news") or {}).get("platforms") or [])
    if len(platforms) != 3:
        problems.append(f"热榜平台数 {len(platforms)} != 3")
    for pl in platforms:
        count = len(pl.get("items") or []) if isinstance(pl, dict) else 0
        floor = min(HOT_MIN_ITEMS, old_counts.get(pl.get("id"), HOT_MIN_ITEMS)) \
            if isinstance(pl, dict) else HOT_MIN_ITEMS
        if count < floor:
            problems.append(f"热榜 {pl.get('id')} 只有 {count} 条（下限 {floor}）")
        if count < old_counts.get(pl.get("id"), 0) and count < HOT_MIN_ITEMS:
            problems.append(f"热榜 {pl.get('id')} 条数回退 "
                            f"{old_counts.get(pl.get('id'))} -> {count}")
    life = new.get("life") or {}
    old_life = old.get("life") or {}
    if old_life.get("current") and not (life.get("current") or {}).get("temp") is not None:
        problems.append("life.current.temp 缺失")
    if not isinstance(new.get("deals"), list):
        problems.append("deals 不是数组")
    if not ((new.get("oil") or {}).get("series")) and (old.get("oil") or {}).get("series"):
        problems.append("oil.series 被清空")
    if not isinstance(new.get("source_status"), dict):
        problems.append("source_status 缺失")
    return problems


def summary_line(life_ok, news_ok, news, deals_count, old_oil, new_oil, status=None):
    """一行汇总：Actions 日志里一眼判断各源状态，是真没变还是没抓到。"""
    counts = "/".join(str(len(pl.get("items", [])))
                       for pl in (news or {}).get("platforms", [])) or "0/0/0"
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
    line = (f"汇总：life_ok={life_ok} news_ok={news_ok} "
            f"热榜（头条/抖音/百度）{counts} 条，线报 {deals_count} 条，{oil_desc}")
    if status:
        stale = [f"{SOURCE_NAMES[sid]}(连续失败{status[sid]['consecutive_failures']}次)"
                 for sid in SOURCE_IDS if status[sid]["state"] == "stale"]
        fb = [SOURCE_NAMES[sid] for sid in SOURCE_IDS
              if status[sid].get("source") == "fallback"
              and status[sid]["state"] == "ok"]
        line += "；源状态：" + ("、".join(stale) + " 暂未更新" if stale else "全部正常")
        if fb:
            line += "；备源顶上：" + "、".join(fb)
    return line


def emit_health(health, failed, status, degraded=()):
    """把健康度交给 workflow：先提交数据、最后才按健康度决定红叉。
    脚本本身只要安全落盘就返回 0，避免非零退出中断 commit 步骤。"""
    if failed:
        names = "、".join(SOURCE_NAMES[sid] for sid in failed)
        if health == "fail":
            print(f"::error::数据源健康度 fail：{names} 失败"
                  f"（全部失败或连续失败>={FAIL_ALERT_THRESHOLD} 次），"
                  f"旧数据已保留，数据提交后本任务将标红告警", flush=True)
        else:
            print(f"::warning::数据源部分失败：{names}，已保留旧数据并标记 stale",
                  flush=True)
    if degraded and health != "fail":
        names = "、".join(SOURCE_NAMES[sid] for sid in degraded)
        print(f"::warning::热榜主源失败、备源顶上：{names}"
              f"（数据新鲜，不标红；主源恢复自动切回）", flush=True)
    log(f"健康度 health={health}"
        + (f"，失败源：{','.join(failed)}" if failed else "")
        + (f"，备源顶上：{','.join(degraded)}" if degraded else "")
        + ("，全部源正常" if not failed and not degraded else ""))
    out = os.environ.get("GITHUB_OUTPUT", "").strip()
    if out:
        try:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(f"health={health}\n")
                fh.write(f"failed_sources={','.join(failed)}\n")
                fh.write(f"degraded_sources={','.join(degraded)}\n")
        except OSError as exc:
            log(f"写 GITHUB_OUTPUT 失败（不影响数据落盘）：{exc}")


def atomic_write(path, payload):
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


def main():
    now = datetime.now(TZ)
    try:
        old = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(old, dict):
            raise ValueError("data.json 顶层不是对象")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"::error::data.json 读取失败，无法保留旧数据，退出不写文件：{exc}",
              flush=True)
        return 2
    status = init_source_status(old)

    life, life_ok, air_ok, life_err, air_err = fetch_life(old.get("life", {}), now)
    news, news_ok, hot_results = fetch_hot(old.get("news", {}), now)
    new_oil, oil_ok, oil_err = update_oil(old.get("oil", {}), now)
    deals, deals_ok, deals_err = load_deals(now.date())
    old_deals = old.get("deals") if isinstance(old.get("deals"), list) else []
    old_auto = [d for d in old_deals
                if isinstance(d, dict) and d.get("source") == "xianbao"]
    auto_deals, xb_ok, xb_err = fetch_xianbao(old_auto, now)

    results = dict(hot_results)
    results.update({"life": (life_ok, life_err), "air": (air_ok, air_err),
                    "oil": (oil_ok, oil_err), "deals": (deals_ok, deals_err),
                    "xianbao": (xb_ok, xb_err)})
    # 天气整份失败时空气无从谈起，不重复计失败（避免一次故障记两源）
    if not life_ok:
        results["air"] = None
    status = apply_source_results(status, results, now)
    health, failed, degraded = health_of(status, results)
    any_ok = any(r is not None and r[0] for r in results.values())

    new = copy.deepcopy(old)
    new.pop("tech", None)
    new["life"], new["news"], new["oil"] = life, news, new_oil
    # 线报合并：手动源优先置顶，自动源去重后接在后面
    manual = deals if deals is not None else \
        [d for d in old_deals
         if isinstance(d, dict) and d.get("source") != "xianbao"]
    manual_fps = {title_fingerprint(d.get("title")) for d in manual}
    auto_kept = [d for d in auto_deals
                 if title_fingerprint(d.get("title")) not in manual_fps]
    new["deals"] = manual + auto_kept
    log(f"线报合并：手动 {len(manual)} 条置顶 + 线报酷自动 {len(auto_kept)} 条")
    new["source_status"] = status
    new["timezone"] = "Asia/Shanghai"
    new["note"] = ("今日生活（深圳天气与生活指数）、三大热榜（头条/抖音/百度）每小时更新；"
                   "油价自动校验追加；生活线报手动维护优先、线报酷自动补充，过期自动下架；"
                   "单源失败保留旧数据并在 source_status 标记。")

    problems = validate_data(new, old)
    if problems:
        print("::error::提交前校验未过，不写文件（旧数据原样保留）："
              + "；".join(problems), flush=True)
        emit_health("fail", failed or SOURCE_IDS[:], status, degraded)
        return 2

    summary = summary_line(life_ok, news_ok, news,
                           len(new.get("deals", [])), old.get("oil", {}),
                           new_oil, status)
    if substantive(new) == substantive(old):
        # 内容与源状态都没变：不写文件、不产生无意义提交。
        # updated_at 语义：只在实际写文件且有源成功时推进（见下）。
        log("内容与源状态无实质变化，不写文件；" + summary)
        emit_health(health, failed, status, degraded)
        return 0

    if any_ok:
        # 任一源成功更新 -> updated_at 推进到本轮
        new["updated_at"] = now.isoformat(timespec="seconds")
    else:
        # 全部失败：只落盘 source_status（失败计数/stale 标记），
        # 内容与 updated_at 原样保留，前端过期标注与计数都可见，
        # 拒绝静默断更；健康度 fail 由 workflow 提交后标红。
        new["updated_at"] = old.get("updated_at", "")
        warn("全部数据源失败：内容原样保留，仅更新 source_status 失败标记")
    order = ["updated_at", "timezone", "note", "life", "news", "deals",
             "oil", "source_status"]
    new = {k: new[k] for k in order if k in new} | \
          {k: v for k, v in new.items() if k not in order}
    atomic_write(DATA_FILE, new)
    log(f"data.json 已更新（原子写），updated_at={new['updated_at']}；" + summary)
    emit_health(health, failed, status, degraded)
    return 0


def validate_file(path):
    """workflow 提交前校验门：python3 scripts/update.py --validate data.json"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"::error::校验失败：{path} 不可解析：{exc}", flush=True)
        return 2
    problems = validate_data(data, data)
    # 独立校验时按硬门槛：三大热榜各 >=5、life 关键字段齐全
    for pl in ((data.get("news") or {}).get("platforms") or []):
        if len(pl.get("items") or []) < HOT_MIN_ITEMS:
            problems.append(f"热榜 {pl.get('id')} 不足 {HOT_MIN_ITEMS} 条")
    if (data.get("life") or {}).get("current", {}).get("temp") is None:
        problems.append("life.current.temp 缺失")
    problems = sorted(set(problems))
    if problems:
        print("::error::提交前校验未过，不提交：" + "；".join(problems), flush=True)
        return 2
    counts = "/".join(str(len(pl.get("items") or []))
                       for pl in data["news"]["platforms"])
    log(f"提交前校验通过：热榜 {counts} 条，life/deals/oil/source_status 齐全")
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--validate":
        sys.exit(validate_file(sys.argv[2]))
    sys.exit(main())
