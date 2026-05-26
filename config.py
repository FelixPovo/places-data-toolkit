"""v3 config: 单进程并发 + 资源屏蔽 + 心跳保护 + 空 ZIP 黑名单 + 品牌过滤等参数。

与 v1 的差异：
- MIN/MAX_DELAY_SEC 缩短（配合并发，错峰本身就是延迟）
- 滚动相关参数下调（早停、轮数减少）
- 新增 WORKERS_PER_PROCESS（单进程内并发 query 数）
- 新增 SKIP_ZERO_REVIEW_COMPANIES（Phase 2 跳过 0 评论数公司）
- 新增 EMPTY_ZIP_BLACKLIST_THRESHOLD（连续 N 个 0 命中关键词的 ZIP 自动拉黑）
"""
from __future__ import annotations

KEYWORDS = ["logistics", "shipping", "warehouse"]


def parse_keywords(spec: "list[str] | None") -> "list[str] | None":
    if not spec:
        return None
    out: list[str] = []
    for item in spec:
        for part in item.replace(",", " ").split():
            kw = part.strip().lower()
            if kw:
                out.append(kw)
    return out or None


ZIP_RANGES = [
    ("CA", 900, 949),
    ("NJ", 70, 89),
    ("GA", 310, 329),
    ("TX", 739, 789),
]


def parse_ranges(spec: "list[str] | None") -> "list[tuple[str, int, int]] | None":
    if not spec:
        return None
    out: "list[tuple[str, int, int]]" = []
    for item in spec:
        if ":" not in item or "-" not in item:
            raise ValueError(f"Bad range {item!r}; expected STATE:LO-HI like CA:900-949")
        state, lohi = item.split(":", 1)
        lo_s, hi_s = lohi.split("-", 1)
        out.append((state.strip().upper(), int(lo_s), int(hi_s)))
    return out


def expand_zips(ranges: "list[tuple[str, int, int]] | None" = None) -> "list[str]":
    from zip_lookup import get_index
    if ranges is None:
        ranges = ZIP_RANGES
    points = get_index()._by_zip.values()
    states_ranges: "dict[str, list[tuple[int,int]]]" = {}
    for state, lo, hi in ranges:
        states_ranges.setdefault(state, []).append((lo, hi))
    zips: "list[str]" = []
    for p in points:
        rngs = states_ranges.get(p.state)
        if not rngs:
            continue
        try:
            zi = int(p.zip)
        except ValueError:
            continue
        prefix = zi // 100
        if any(lo <= prefix <= hi for lo, hi in rngs):
            zips.append(p.zip)
    return sorted(set(zips))


# ------------------ 速度参数 ------------------
# 单进程内并发 query 数。同账号建议 2-4，激进 4-6。
WORKERS_PER_PROCESS = 4

# 每个 worker 完成一次 query 后的随机等待（秒）。并发本身就是错峰所以可以短。
# v2.1: 实测 0 fail，原来的 1-3s 太保守；缩短到 0.4-1.5s。
# v2.2: 进一步压到 0.25-1.0s（workers=3 提速）。
MIN_DELAY_SEC = 0.25
MAX_DELAY_SEC = 1.0

# 结果列表滚动：v2 早停（2 轮无新增就停，不再等 3 轮）。
# v2.1: SCROLL_MIN_ROUNDS 从 5 降到 2 —— 0 结果 ZIP 不需要硬滚 5 轮。
# v2.2: SCROLL_PAUSE 0.5→0.4（每 query 平均 3 轮 ≈ 省 0.3s）。
SCROLL_PAUSE_SEC = 0.4
SCROLL_STABLE_ROUNDS = 2
SCROLL_MIN_ROUNDS = 2
# 硬上限，防止某些异常页面卡死循环。
SCROLL_MAX_ROUNDS = 12

# 每次 query 最多取多少卡片。
MAX_RESULTS_PER_QUERY = 60

# 单 query 重试次数 + 失败退避（秒；linear: 2s, 4s, 6s）。
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2

# Headless 模式。Playwright 1.47 在某些 macOS/Chromium 组合上会默认使用
# --headless=old，容易 SIGABRT；v2 默认显式使用 --headless=new。
HEADLESS = True
USE_NEW_HEADLESS = True

# 地图缩放等级（越大越紧）。
MAP_ZOOM = 13

# Context 复用：每多少个 query 重建一次 context（避免长时间会话被风控）。
CONTEXT_RECYCLE_EVERY = 200

# ------------------ Phase 2 优化 ------------------
# 跳过 review_count 为 0 的公司（详情页打开后判断）。
SKIP_ZERO_REVIEW_COMPANIES = True

# 评论列表滚动：v2 减小最大轮数（多数公司 10 轮内就到底了）。
REVIEW_SCROLL_MAX_ROUNDS = 40
REVIEW_SCROLL_STABLE_ROUNDS = 2
# 连续看到 N 张评论都早于 cutoff 就停止滚动。
REVIEW_OLD_RUN_TO_STOP = 3

# ------------------ 心跳监测（限速保护） ------------------
# 最近 N 次 query 的 got 平均值低于这个就触发限速保护（暂停 + 减并发）。
# v2.1: 实测发现 1.0 阈值对农村 ZIP 误报严重（76 次暂停 = 6.3h 浪费）。
# 降到 0.3 + 窗口扩到 30：只有连续 30 个 query 总共拿到不到 9 个结果时才触发。
# 这是真限速级别（包括 captcha / "Sorry" 页 / 整站不返回结果），而不是单纯地理稀疏。
HEARTBEAT_WINDOW = 30
HEARTBEAT_LOW_AVG_GOT = 0.3
# 限速触发后暂停秒数。v2.1: 300s 太长，120s 足够 Google 软限速冷却。
RATE_LIMIT_PAUSE_SEC = 120

# ------------------ 空 ZIP 黑名单 ------------------
# 一个 ZIP 的所有关键词都返回 0 → 加入黑名单，下次跳过。
EMPTY_ZIP_BLACKLIST_PATH = "output/empty_zips.json"

# ------------------ 过滤 ------------------
CATEGORY_WHITELIST = [
    "logistic", "freight", "shipping", "warehouse", "trucking",
    "courier", "delivery", "fulfillment", "distribution", "moving",
    "transport", "cargo", "storage", "mailing", "post office", "parcel",
]
CATEGORY_BLACKLIST = [
    "restaurant", "cafe", "store", "school", "bar ", "hotel", "salon",
    "clinic", "gym", "church", "office supply", "stationery",
    "print shop", "real estate",
]
NAME_BLACKLIST = [
    "staples", "office depot", "postalannex", "goin' postal",
    # v2.1: 实测发现以下品牌大量混入(零售店/打印店,不是物流目标)
    "ups store",          # The UPS Store —— print-and-ship 零售
    "fedex office",       # FedEx Office —— 打印店
    "costco",             # Costco Wholesale —— 会员制零售
    "sam's club",         # Sam's Club —— 会员制零售
    "bj's wholesale",     # BJ's Wholesale Club —— 会员制零售
    "home depot",         # Home Depot —— 五金零售(配送中心走例外保留)
    "container store",    # The Container Store —— 收纳零售
    "walmart",            # Walmart —— 会员制零售
    "best buy",           # Best Buy —— 电器零售
    "target",             # Target —— 超市零售
]

# 命中黑名单但若名字里也含这些词,视为真物流(典型:"The Home Depot Distribution Center")
NAME_BLACKLIST_EXCEPTIONS = [
    "distribution center",
    "fulfillment center",
]

# ------------------ 输出 / 缓存路径（默认值，可被 --output-dir 覆盖） ------------------
OUTPUT_DIR = "output"
OUTPUT_XLSX_NAME = "results.xlsx"
COMPANIES_CACHE_NAME = "companies_cache.json"
FAILED_NAME = "failed.json"
PHOTOS_DIR_NAME = "photos"
EMPTY_ZIPS_NAME = "empty_zips.json"

# Cookie 文件路径（默认；可被 --cookies 覆盖）。
COOKIES_JSON = "cookies.json"

# ------------------ 评论参数 ------------------
REVIEW_DATE_CUTOFF = "2025-12-15"
MAX_REVIEWS_PER_MONTH = 20
MAX_MONTH_CELL_CHARS = 30000
MIN_REVIEW_TEXT_LEN = 1
INCLUDE_OWNER_REPLIES = False

# ------------------ 缩略图 ------------------
PHOTO_THUMB_SIZE = 120
PHOTOS_PER_ROW = 4
PHOTO_CONCURRENCY = 8
PHOTO_TIMEOUT_SEC = 10.0
