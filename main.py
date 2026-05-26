"""v3 main: 单进程内 N 路并发 + 心跳监测 + 批量 cache 写 + 空 ZIP 黑名单 + --output-dir。

并发模型：
- 一个共享 BrowserContext，N 个 worker 用 asyncio.gather 并发跑 query / enrich
- Cache 写入用 asyncio.Lock 串行化
- 每 CACHE_FLUSH_EVERY 个操作 flush 一次 cache（不是每个都写）

心跳监测：
- 最近 HEARTBEAT_WINDOW 次 query 的 got 平均值低于阈值 → 暂停 RATE_LIMIT_PAUSE_SEC 秒
- Ctrl+C 时强制 flush
"""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from collections import deque
from datetime import date, datetime
from pathlib import Path

from playwright.async_api import async_playwright, Browser, BrowserContext

from config import (
    CONTEXT_RECYCLE_EVERY,
    COOKIES_JSON,
    HEADLESS,
    HEARTBEAT_LOW_AVG_GOT,
    HEARTBEAT_WINDOW,
    KEYWORDS,
    OUTPUT_DIR,
    OUTPUT_XLSX_NAME,
    COMPANIES_CACHE_NAME,
    FAILED_NAME,
    PHOTOS_DIR_NAME,
    EMPTY_ZIPS_NAME,
    RATE_LIMIT_PAUSE_SEC,
    REVIEW_DATE_CUTOFF,
    SKIP_ZERO_REVIEW_COMPANIES,
    USE_NEW_HEADLESS,
    WORKERS_PER_PROCESS,
    expand_zips,
    parse_keywords,
    parse_ranges,
)
from cookies import load_cookies
from excel_writer import CompanyRecord, write_workbook
from reviews import Review, download_thumbnails
from scraper import Business, make_context, random_sleep, scrape_query, scrape_reviews


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def save_json(path: Path, obj, indent: "int | None" = 2) -> None:
    if indent is None:
        path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    else:
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=indent))


def _business_to_dict(b: Business) -> dict:
    return {
        "name": b.name, "zip_code": b.zip_code, "address": b.address,
        "city": b.city, "state": b.state, "phone": b.phone,
        "rating": b.rating, "category": b.category, "keyword": b.keyword,
        "place_url": b.place_url, "place_id": b.place_id,
        "review_count": b.review_count,
    }


def _dict_to_business(d: dict) -> Business:
    return Business(
        name=d["name"], zip_code=d["zip_code"], address=d["address"],
        city=d["city"], state=d["state"], phone=d["phone"],
        rating=d["rating"], category=d["category"], keyword=d["keyword"],
        place_url=d["place_url"], place_id=d["place_id"],
        review_count=d.get("review_count", -1),
    )


def _row_from_business(b: Business) -> dict:
    return {
        "公司名": b.name, "邮编": b.zip_code, "地址": b.address,
        "城市": b.city, "州": b.state, "电话": b.phone,
        "评分": b.rating, "分类": b.category, "关键词": b.keyword,
    }


def _count_skipped_queries(
    queries: list[tuple[str, str]],
    done: set[str],
    empty_zips: set[str],
) -> tuple[int, int]:
    skipped_done = 0
    skipped_empty = 0
    for z, kw in queries:
        if f"{z}|{kw}" in done:
            skipped_done += 1
        elif z in empty_zips:
            skipped_empty += 1
    return skipped_done, skipped_empty


# ------------------ 共享状态 ------------------

class State:
    """跑一次任务的共享状态：cache、failed、空 ZIP、心跳、锁。"""

    def __init__(self, paths: dict):
        self.paths = paths
        self.cache = load_json(paths["cache"], {"_done_queries": [], "companies": {}})
        self.failed: list[dict] = load_json(paths["failed"], [])
        self.empty_zips: set[str] = set(load_json(paths["empty_zips"], []))
        self.done: set[str] = set(self.cache.get("_done_queries", []))
        self.lock = asyncio.Lock()
        # 心跳窗口
        self.recent_got = deque(maxlen=HEARTBEAT_WINDOW)
        # 写盘节流。cache 不带 indent，写盘块儿更小；flush_every 加大减少 I/O 频率。
        self.dirty = 0
        self.flush_every = 25

    async def add_results(self, key: str, results: list[Business]) -> int:
        """把一批 query 结果合并进 cache。返回新增公司数。"""
        async with self.lock:
            new_count = 0
            for b in results:
                companies = self.cache.setdefault("companies", {})
                if b.place_id in companies:
                    continue
                companies[b.place_id] = {
                    "business": _business_to_dict(b),
                    "reviews": None,
                    "enriched_at": None,
                }
                new_count += 1
            self.done.add(key)
            self.cache["_done_queries"] = sorted(self.done)
            self.recent_got.append(len(results))
            self.dirty += 1
            if self.dirty >= self.flush_every:
                save_json(self.paths["cache"], self.cache, indent=None)
                self.dirty = 0
            return new_count

    async def record_failed(self, entry: dict) -> None:
        async with self.lock:
            self.failed.append(entry)
            save_json(self.paths["failed"], self.failed)

    async def mark_done_only(self, key: str) -> None:
        """query 失败后只标记 done，避免无限重试。"""
        async with self.lock:
            self.done.add(key)
            self.cache["_done_queries"] = sorted(self.done)
            self.dirty += 1

    async def update_enriched(self, place_id: str, reviews: list[Review],
                              fetched_addr: str, review_count: int) -> None:
        async with self.lock:
            entry = self.cache.get("companies", {}).get(place_id)
            if entry is None:
                return
            if fetched_addr and not entry["business"].get("address", "").strip():
                entry["business"]["address"] = fetched_addr
            entry["business"]["review_count"] = review_count
            entry["reviews"] = [r.to_dict() for r in reviews]
            entry["enriched_at"] = datetime.now().isoformat()
            self.dirty += 1
            if self.dirty >= self.flush_every:
                save_json(self.paths["cache"], self.cache, indent=None)
                self.dirty = 0

    async def add_empty_zip(self, zip_code: str) -> None:
        async with self.lock:
            self.empty_zips.add(zip_code)
            save_json(self.paths["empty_zips"], sorted(self.empty_zips))

    def flush(self) -> None:
        save_json(self.paths["cache"], self.cache, indent=None)
        save_json(self.paths["failed"], self.failed)
        save_json(self.paths["empty_zips"], sorted(self.empty_zips))
        self.dirty = 0

    def heartbeat_avg(self) -> float:
        if not self.recent_got:
            return -1.0
        return sum(self.recent_got) / len(self.recent_got)


# ------------------ Phase 1: 并发搜索 ------------------

async def phase_search(
    browser: Browser,
    state: State,
    queries: list[tuple[str, str]],
    cookies: list[dict],
    workers: int,
) -> None:
    pending = [(z, kw) for z, kw in queries if f"{z}|{kw}" not in state.done
               and z not in state.empty_zips]
    total_all = len(queries)
    total_pending = len(pending)
    skipped_done, skipped_empty = _count_skipped_queries(queries, state.done, state.empty_zips)
    print(f"[{datetime.now():%H:%M:%S}] Phase 1 — Search: {total_all} queries "
          f"({total_pending} pending; workers={workers}; "
          f"skipped_done={skipped_done}; skipped_empty_zip={skipped_empty})", flush=True)

    # 跟踪每个 ZIP 的"该 ZIP 是否所有关键词都 0 命中"，用于建空 ZIP 黑名单
    # zip_seen[zip] = (kw 计数器, 累计 got)
    zip_stats: dict[str, list[int]] = {}  # [count_done, total_got]
    zip_kw_total: dict[str, int] = {}     # 该 ZIP 下需要跑的 kw 总数
    for z, _kw in queries:
        zip_kw_total[z] = zip_kw_total.get(z, 0) + 1

    # 切片成 workers 个队列
    queue: asyncio.Queue = asyncio.Queue()
    for q in pending:
        queue.put_nowait(q)
    completed = {"n": len(state.done)}  # 实际已完成数（含 cache 命中）

    rate_limit_event = asyncio.Event()  # set = 正常；clear = 暂停

    async def heartbeat_watcher():
        """监测窗口内平均 got 数，过低时暂停所有 worker 一段时间。"""
        rate_limit_event.set()
        while not queue.empty():
            await asyncio.sleep(15)
            avg = state.heartbeat_avg()
            if avg >= 0 and len(state.recent_got) >= HEARTBEAT_WINDOW \
                    and avg < HEARTBEAT_LOW_AVG_GOT:
                print(f"[{datetime.now():%H:%M:%S}] ⚠ Heartbeat low (avg got={avg:.2f}). "
                      f"Pausing {RATE_LIMIT_PAUSE_SEC}s.", flush=True)
                rate_limit_event.clear()
                # 强 flush 一次
                async with state.lock:
                    state.flush()
                await asyncio.sleep(RATE_LIMIT_PAUSE_SEC)
                # 清空窗口避免立刻又触发
                state.recent_got.clear()
                rate_limit_event.set()

    async def worker(wid: int):
        ctx = await make_context(browser, cookies)
        uses = 0
        try:
            while True:
                try:
                    z, kw = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                # ZIP 黑名单中途生效（其他 worker 把它拉黑了）
                if z in state.empty_zips:
                    completed["n"] += 1
                    continue
                await rate_limit_event.wait()
                key = f"{z}|{kw}"
                t0 = datetime.now()
                if uses >= CONTEXT_RECYCLE_EVERY:
                    try:
                        await ctx.close()
                    except Exception:
                        pass
                    ctx = await make_context(browser, cookies)
                    uses = 0
                uses += 1
                try:
                    results = await scrape_query(ctx, kw, z)
                except Exception as e:
                    print(f"  [FAIL Q w{wid}] {key}: {e}", flush=True)
                    await state.record_failed(
                        {"phase": "search", "zip": z, "keyword": kw, "error": str(e)}
                    )
                    await state.mark_done_only(key)
                    completed["n"] += 1
                    await random_sleep()
                    continue

                new_count = await state.add_results(key, results)
                completed["n"] += 1
                # 累计 ZIP 统计
                st = zip_stats.setdefault(z, [0, 0])
                st[0] += 1
                st[1] += len(results)
                # 这个 ZIP 所有关键词都跑完了？
                if st[0] >= zip_kw_total.get(z, 0) and st[1] == 0:
                    await state.add_empty_zip(z)
                    print(f"  ⚫ ZIP {z} -> empty blacklist (all {st[0]} keywords got 0)", flush=True)

                dt = (datetime.now() - t0).total_seconds()
                total_unique = len(state.cache.get("companies", {}))
                print(f"[{completed['n']:>5}/{total_all}] w{wid} {key:>20} "
                      f"got={len(results):>3} new={new_count:>3} "
                      f"unique={total_unique:>5} ({dt:.1f}s)", flush=True)
                await random_sleep()
        finally:
            try:
                await ctx.close()
            except Exception:
                pass

    hb_task = asyncio.create_task(heartbeat_watcher())
    try:
        await asyncio.gather(*[worker(i) for i in range(workers)])
    finally:
        hb_task.cancel()
        try:
            await hb_task
        except asyncio.CancelledError:
            pass
        async with state.lock:
            state.flush()


# ------------------ Phase 2: 并发 enrich ------------------

async def phase_enrich(
    browser: Browser,
    state: State,
    cookies: list[dict],
    photos_dir: Path,
    workers: int,
) -> None:
    companies = state.cache.get("companies", {})
    pending = [pid for pid, entry in companies.items() if entry.get("reviews") is None]
    total = len(pending)
    print(f"[{datetime.now():%H:%M:%S}] Phase 2 — Enrich: {len(companies)} companies "
          f"({total} pending; workers={workers})", flush=True)

    today = date.today()
    queue: asyncio.Queue = asyncio.Queue()
    for pid in pending:
        queue.put_nowait(pid)
    completed = {"n": 0}

    async def worker(wid: int):
        ctx = await make_context(browser, cookies)
        uses = 0
        try:
            while True:
                try:
                    pid = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                entry = companies[pid]
                b = _dict_to_business(entry["business"])
                t0 = datetime.now()
                if uses >= CONTEXT_RECYCLE_EVERY:
                    try:
                        await ctx.close()
                    except Exception:
                        pass
                    ctx = await make_context(browser, cookies)
                    uses = 0
                uses += 1
                try:
                    reviews, fetched_addr, review_count = await scrape_reviews(
                        ctx, b, REVIEW_DATE_CUTOFF, today,
                    )
                except Exception as e:
                    print(f"  [FAIL R w{wid}] {b.name!r}: {e}", flush=True)
                    await state.record_failed(
                        {"phase": "reviews", "place_id": pid, "name": b.name, "error": str(e)}
                    )
                    await state.update_enriched(pid, [], "", -1)
                    completed["n"] += 1
                    await random_sleep()
                    continue

                if reviews:
                    try:
                        await download_thumbnails(reviews, photos_dir)
                    except Exception as e:
                        print(f"  [WARN photos] {b.name!r}: {e}", flush=True)

                await state.update_enriched(pid, reviews, fetched_addr, review_count)
                completed["n"] += 1
                dt = (datetime.now() - t0).total_seconds()
                photo_count = sum(len(r.thumb_paths) for r in reviews)
                print(f"[{completed['n']:>5}/{total}] w{wid} {b.name[:38]:<38} "
                      f"rc={review_count:>4} reviews={len(reviews):>3} "
                      f"photos={photo_count:>3} ({dt:.1f}s)", flush=True)
                await random_sleep()
        finally:
            try:
                await ctx.close()
            except Exception:
                pass

    try:
        await asyncio.gather(*[worker(i) for i in range(workers)])
    finally:
        async with state.lock:
            state.flush()


# ------------------ Phase 3: 写 Excel ------------------

def phase_write(state: State, xlsx_path: Path) -> None:
    companies = state.cache.get("companies", {})
    records: list[CompanyRecord] = []
    for pid, entry in companies.items():
        b = _dict_to_business(entry["business"])
        rvs_raw = entry.get("reviews") or []
        rvs = [Review(**{k: v for k, v in r.items() if k in Review.__dataclass_fields__})
               for r in rvs_raw]
        rvs = [r for r in rvs if r.text]
        records.append(CompanyRecord(business_row=_row_from_business(b), reviews=rvs))
    records.sort(key=lambda r: (
        r.business_row.get("州", ""),
        r.business_row.get("城市", ""),
        r.business_row.get("公司名", ""),
    ))
    print(f"[{datetime.now():%H:%M:%S}] Phase 3 — Writing workbook: "
          f"{len(records)} companies", flush=True)
    write_workbook(xlsx_path, records)
    print(f"[{datetime.now():%H:%M:%S}] Wrote {xlsx_path}")


# ------------------ 入口 ------------------

async def run(
    zip_subset: list[str] | None,
    ranges: list[tuple[str, int, int]] | None,
    keywords: list[str] | None,
    limit: int | None,
    workers: int,
    output_dir: str,
    cookies_path: str,
    skip_search: bool,
    skip_enrich: bool,
) -> None:
    out_dir = Path(output_dir)
    out_dir.mkdir(exist_ok=True, parents=True)
    paths = {
        "cache":     out_dir / COMPANIES_CACHE_NAME,
        "failed":    out_dir / FAILED_NAME,
        "empty_zips": out_dir / EMPTY_ZIPS_NAME,
        "xlsx":      out_dir / OUTPUT_XLSX_NAME,
        "photos":    out_dir / PHOTOS_DIR_NAME,
    }

    state = State(paths)

    cookies = load_cookies(Path(cookies_path))
    if cookies:
        print(f"[{datetime.now():%H:%M:%S}] Loaded {len(cookies)} cookies from {cookies_path}.")
    else:
        print(f"[{datetime.now():%H:%M:%S}] WARNING: no cookies at {cookies_path}. "
              f"Reviews will be 'limited view'.")

    zips = zip_subset if zip_subset is not None else expand_zips(ranges)
    kws = keywords if keywords else KEYWORDS
    queries = [(z, kw) for z in zips for kw in kws]
    if limit:
        queries = queries[:limit]

    # Ctrl+C 兜底：flush cache
    loop = asyncio.get_running_loop()

    def _flush_on_signal():
        print("\nFlushing cache on signal...", flush=True)
        try:
            state.flush()
        except Exception:
            pass

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _flush_on_signal)
        except (NotImplementedError, RuntimeError):
            pass

    async with async_playwright() as p:
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-crash-reporter",
            "--disable-crashpad",
        ]
        launch_headless = HEADLESS
        if HEADLESS and USE_NEW_HEADLESS:
            launch_headless = False
            launch_args.append("--headless=new")
        browser = await p.chromium.launch(
            headless=launch_headless,
            args=launch_args,
        )
        try:
            if not skip_search:
                await phase_search(browser, state, queries, cookies, workers)
            if not skip_enrich:
                await phase_enrich(browser, state, cookies, paths["photos"], workers)
        finally:
            await browser.close()

    state.flush()
    phase_write(state, paths["xlsx"])
    print(f"[{datetime.now():%H:%M:%S}] Done. "
          f"Companies={len(state.cache.get('companies', {}))} "
          f"Failed={len(state.failed)} "
          f"EmptyZips={len(state.empty_zips)} "
          f"(see {paths['failed']}).")


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zips", nargs="*")
    ap.add_argument("--ranges", nargs="*")
    ap.add_argument("--keywords", nargs="*")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=WORKERS_PER_PROCESS,
                    help=f"单进程内并发数（默认 {WORKERS_PER_PROCESS}，同账号建议 2-4）")
    ap.add_argument("--output-dir", default=OUTPUT_DIR,
                    help="输出目录，多路并行用不同目录")
    ap.add_argument("--cookies", default=COOKIES_JSON,
                    help="cookies.json 路径")
    ap.add_argument("--skip-search", action="store_true")
    ap.add_argument("--skip-enrich", action="store_true")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    try:
        ranges = parse_ranges(args.ranges) if args.ranges else None
        keywords = parse_keywords(args.keywords) if args.keywords else None
        asyncio.run(run(
            zip_subset=args.zips, ranges=ranges, keywords=keywords,
            limit=args.limit, workers=args.workers,
            output_dir=args.output_dir, cookies_path=args.cookies,
            skip_search=args.skip_search, skip_enrich=args.skip_enrich,
        ))
    except KeyboardInterrupt:
        print("\nInterrupted. Progress saved — rerun to resume.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
