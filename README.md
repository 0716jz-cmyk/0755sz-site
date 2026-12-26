# 0755sz 个人网站 v2（每小时更新 · 精细化版）

轻量静态站：每日一言、互联网科技（关键词过滤）、三大热榜（今日头条 / 抖音 / 百度）、
生活羊毛线报（银行立减金、加油优惠）、国内油价曲线、微信公众号二维码联系。
GitHub Actions 每小时第 7 分钟抓取更新 `data.json` 并提交，Cloudflare Pages 自动发布。

## 从 v1 升级（覆盖进仓库根目录即可）

把 zip 解压后的全部文件覆盖到 GitHub 仓库根目录（注意隐藏目录 `.github`，
网页上传看不到时，用 Add file → Create new file 输入 `.github/workflows/update.yml` 手动建）。
Cloudflare Pages 设置不变：构建命令留空、输出目录 `/`。

覆盖文件：`index.html`、`data.json`、`scripts/update.py`、`.github/workflows/update.yml`、`README.md`
新增文件：`favicon.svg`、`og-image.png`、`robots.txt`、`sitemap.xml`、`_headers`、`wechat-qr-README.txt`
不变文件：`deals-manual.json`、`quotes.json`、`.gitignore`

覆盖后去仓库 Actions 页手动 Run workflow 跑一次，看日志确认三大热榜都抓到了。

## SEO / 分享卡片 / 缓存

- `index.html` 已含 title、description、keywords、canonical、Open Graph、Twitter Card、
  JSON-LD（WebSite）、theme-color 和 `favicon.svg`。
- 分享图 `og-image.png`（1200×630），微信/社交分享时自动显示。
- `robots.txt` + `sitemap.xml`（只含首页）供搜索引擎收录；可在百度/必应站长平台提交 sitemap。
- `_headers` 是 Cloudflare Pages 的缓存与安全头配置：`data.json`/`quotes.json`/首页
  缓存 5 分钟（stale-while-revalidate 10 分钟），图片长缓存；页面抓数据时还带
  按小时变化的参数，避免访客看到旧内容。

## 三大热榜（新闻板块）

- 数据源：今日头条热榜、抖音热点榜、百度热搜榜的公开接口，每平台取前 20 条，
  页面按平台切换显示排名、标题（链回原平台）和热度。
- 单平台抓取失败会保留该平台上一版数据，下个整点自动重试，不会写空。
- **重要风险**：GitHub Actions 是境外 IP，百度/头条/抖音可能对境外 IP 限流或拦截。
  本地实测（2026-12-26）三家都能抓到，但部署后务必看 Actions 日志里
  「热榜「…」抓到 N 条」是否齐全。若某家在 Actions 里被拦：
  1. 先看日志报错，偶发失败下个整点会自愈，页面显示的是上一版；
  2. 长期被拦时，可在 `scripts/update.py` 里把该平台的抓取函数换成其他公开接口，
     或暂时只保留能抓到的平台（页面会自动只显示有数据的平台）；
  3. 不要用需要登录 cookie 或破解签名的方式绕过平台验证。

## 油价（自动校验追加）

- 抖音热榜只有话题标题和热度，**没有结构化油价数据，不能作为油价数据源**，
  所以油价走下面的自动方案，与抖音热榜无关。
- 脚本每小时抓汽油价格网（qiyoujiage.com）的省级价格表，剔除海南、西藏等
  高价地区后算均价。省级均价口径与站内序列（全国平均）有固定偏差，
  所以先校准基线，之后只用均价的**变化量**推算新一轮价格；
  变化 ≥0.05 元/升、92/95 同向、单轮变化 ≤0.6、距上轮 ≥7 天等校验全过，
  才自动追加到油价曲线。校验不过或抓取失败就保留旧数据并打日志，绝不编造。
- 下一轮调价窗口和初步测算也会从该站自动同步。
- 可选增强：在聚合数据（juhe.cn）申请「今日国内油价查询」key，
  在仓库 Settings → Secrets and variables → Actions 里加 `JUHE_OIL_KEY`，
  脚本会自动优先用该 API（更稳定）；不配置也能跑。
- 兜底手动追加：打开 `data.json`，在 `oil.series` 末尾加
  `{"date":"YYYY-MM-DD","p92":7.84,"p95":8.34}`，并改 `oil.updated_at` 等字段。
  注意手动追加后脚本会重新校准基线，不会重复追加。

## 联系我二维码

把微信公众号后台下载的**官方二维码图片**命名为 `wechat-qr.png`，
放到仓库根目录（与 `index.html` 同级）推送即可，页面会自动显示二维码。
没有图片时显示公众号 ID `aliys2023` + 一键复制按钮，不会出现破图。
不要用把文字 aliys2023 编码成的二维码冒充公众号二维码，扫出来只是文本、关注不了。

## 科技过滤

`scripts/update.py` 顶部有 `WHITELIST` / `BLACKLIST` 关键词表：
标题+摘要命中白名单（AI、大模型、芯片、互联网、手机等）且不命中黑名单
（盲盒、电影、明星、旅行攻略等）才保留；每源限量（IT之家 4、Solidot 4、少数派 3），
按内容分类为 AI / 芯片硬件 / 互联网 / 手机数码，页面可按分类筛选。
想调整口味直接改这两个词表。

## 日常维护

- 线报：改 `deals-manual.json`（标题/分类/链接/截止日期），过期自动下架、临期自动标记。
- 语录：改 `quotes.json`，页面按日期轮换。
- 注意：GitHub 定时任务可能延迟几分钟；私有仓库注意 Actions 免费分钟数；
  热榜标题与链接均来自原平台，线报领取规则以官方页面当日显示为准。
