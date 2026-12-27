#!/usr/bin/env python3
"""数据源探针（v3.9，借 site_kit probe 的思路，仅 Python 标准库）。

源改版或接新源时，先探结构再写 scripts/sources.json，不用猜：

  python3 scripts/probe.py --source toutiao     # 探配置里该平台主/备源
  python3 scripts/probe.py --url https://某站/列表页   # 探任意 URL
  python3 scripts/probe.py --url https://接口/xxx --json

- JSON 响应：列出候选条目数组路径（长度、首条字段），并按当前配置
  的 rows/fields 路径试取，告诉你哪条路径命中、标题字段是哪个。
- HTML 页面：按文本量列候选正文容器（article/main/div/section
  的 class/id、字符数、图片数），挑最大的写选择器。
- 礼貌抓取：单次请求、尊重 robots.txt（--ignore-robots 仅限
  自有站点），不登录、不带 cookie、被 403/429 直接停下报错。
"""
import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.robotparser import RobotFileParser

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "scripts" / "sources.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def fetch(url, ignore_robots=False, referer=None):
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if not ignore_robots:
        rp = RobotFileParser()
        rp.set_url(origin + "/robots.txt")
        try:
            req = urllib.request.Request(origin + "/robots.txt",
                                         headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=10) as resp:
                rp.parse(resp.read().decode("utf-8", "ignore").splitlines()
                         if resp.status == 200 else [])
        except Exception:
            rp.parse([])  # 拿不到 robots 视为无限制，仍只发一次请求
        if not rp.can_fetch(UA, url):
            raise SystemExit(f"robots.txt 不允许抓取，停下：{url}")
    headers = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read(), resp.headers.get("Content-Type") or ""
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"HTTP {exc.code}：{url}（不重试、不绕过，"
                         f"等源恢复或换备源）") from exc


# ---- JSON 结构探针 ----

def candidate_arrays(obj, path="", depth=0, out=None):
    """递归找 dict 数组：条目列表的候选路径。"""
    out = [] if out is None else out
    if depth > 4:
        return out
    if isinstance(obj, list):
        dicts = [x for x in obj if isinstance(x, dict)]
        if dicts:
            out.append((path or "(根)", len(obj), sorted(dicts[0].keys())))
        for i, x in enumerate(obj[:3]):
            candidate_arrays(x, f"{path}.{i}" if path else str(i),
                             depth + 1, out)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            candidate_arrays(v, f"{path}.{k}" if path else k,
                             depth + 1, out)
    return out


def pick_path(obj, path):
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
            cur = next((x for x in cur if isinstance(x, dict)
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


def probe_json(data, source_cfg=None):
    if isinstance(data, dict):
        print(f"顶层 keys：{list(data.keys())[:15]}")
    cands = sorted(candidate_arrays(data), key=lambda c: -c[1])
    print(f"\n候选条目数组（{len(cands)} 个，按长度排）：")
    for path, length, keys in cands[:10]:
        print(f"  {path:<42} {length:>4} 条  首条字段：{keys[:10]}")
    if source_cfg:
        print("\n按当前配置试取：")
        for path in source_cfg.get("rows") or []:
            rows = pick_path(data, path)
            hit = isinstance(rows, list) and bool(rows)
            print(f"  rows {path:<40} {'命中 ' + str(len(rows)) + ' 条' if hit else '未命中'}")
            if hit and isinstance(rows[0], dict):
                for field, paths in (source_cfg.get("fields") or {}).items():
                    got = None
                    for fp in paths or []:
                        got = pick_path(rows[0], fp)
                        if got not in (None, "", []):
                            print(f"    {field:<8} ← {fp} = {str(got)[:60]}")
                            break
                    if got in (None, "", []) and paths:
                        print(f"    {field:<8} ← {paths} 全部未命中")
                break
    print("\n建议：条数最接近榜单长度、首条含标题/链接字段的路径，"
          "写进 sources.json 的 rows/fields。")


# ---- HTML 容器探针 ----

class ContainerProbe(HTMLParser):
    """统计 article/main/div/section 的文本量（标准库版 site_kit probe）。"""

    WATCH = {"article", "main", "div", "section"}
    SKIP = {"script", "style", "noscript", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []       # (tag, ident, text_parts, img_count)
        self.done = []
        self.skip_depth = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag in self.SKIP:
            self.skip_depth += 1
        if tag == "title":
            self._in_title = True
        if tag == "img" and self.stack:
            self.stack[-1][3] += 1
        if tag in self.WATCH:
            cls = ".".join((attr.get("class") or "").split())
            ident = tag + (f"#{attr['id']}" if attr.get("id") else "") \
                + (f".{cls}" if cls else "")
            self.stack.append([tag, ident, [], 0])

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
        if tag == "title":
            self._in_title = False
        if tag in self.WATCH:
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][0] == tag:
                    node = self.stack.pop(i)
                    text = re.sub(r"\s+", " ", "".join(node[2])).strip()
                    if len(text) >= 120:
                        self.done.append((len(text), node[3], node[1]))
                    break

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self.skip_depth:
            return
        for node in self.stack:
            node[2].append(data)


def probe_html(raw):
    text = raw.decode("utf-8", "ignore")
    parser = ContainerProbe()
    parser.feed(text)
    print(f"标题：{parser.title.strip()[:80]}")
    print(f"页面字符数：{len(text)}")
    rows = sorted(parser.done, reverse=True)[:20]
    print(f"\n{'候选容器':<44}{'字符数':>8}  {'图片':>4}")
    print("-" * 60)
    for length, imgs, ident in rows:
        print(f"{ident[:43]:<44}{length:>8}  {imgs:>4}")
    print("\n建议：取字符数明显最大、且像正文的容器写选择器；"
          "本探针只看静态 HTML，JS 渲染的页面需找其公开接口。")


def probe_url(url, ignore_robots=False, referer=None, source_cfg=None,
              force_json=False):
    print(f"\n=== {url}")
    raw, ctype = fetch(url, ignore_robots, referer)
    print(f"Content-Type：{ctype or '未知'}，{len(raw)} 字节")
    data = None
    if force_json or "json" in ctype:
        try:
            data = json.loads(raw.decode("utf-8", "ignore"))
        except json.JSONDecodeError:
            data = None
    if data is None and raw[:1] in (b"{", b"["):
        try:
            data = json.loads(raw.decode("utf-8", "ignore"))
        except json.JSONDecodeError:
            data = None
    if data is not None:
        probe_json(data, source_cfg)
    else:
        probe_html(raw)


def main():
    ap = argparse.ArgumentParser(description="0755sz 数据源探针")
    ap.add_argument("--url", help="探任意 URL")
    ap.add_argument("--source", help="探 sources.json 里某平台的主/备源"
                                     "（toutiao/douyin/baidu）")
    ap.add_argument("--json", action="store_true", help="强制按 JSON 解析")
    ap.add_argument("--ignore-robots", action="store_true",
                    help="仅限自有站点")
    args = ap.parse_args()
    if args.source:
        try:
            cfg = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"sources.json 读取失败：{exc}") from exc
        platforms = (cfg.get("hot") or {}).get("platforms") or []
        platform = next((p for p in platforms
                         if p.get("id") == args.source), None)
        if not platform:
            raise SystemExit(f"配置里没有平台 {args.source}，可用："
                             f"{[p.get('id') for p in platforms]}")
        for src in [platform["primary"]] + (platform.get("fallbacks") or []):
            print(f"\n##### {platform['name']} · {src.get('name')}")
            probe_url(src["url"], args.ignore_robots,
                      src.get("referer"), source_cfg=src)
        return 0
    if args.url:
        probe_url(args.url, args.ignore_robots, force_json=args.json)
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
