"""v3 scraper: 资源屏蔽、context 复用、滚动优化、评论直链、提前停滚、短评论快速路径。

主要差异：
- _make_context 加 route 屏蔽 image/font/stylesheet/media
- scrape_query / scrape_reviews 接受外部传入的 ctx，复用
- 结果列表滚动减少 stable 轮数 + 缩短 pause
- 评论页用 !9m1!1b1 直链 fragment 跳过 _open_reviews 查找
- _scroll_reviews 连续 N 张早于 cutoff 就停
- 详情页打开后顺手抓地址（如果原本为空）和 review_count（用于跳 0 评论公司）
"""
from __future__ import annotations

import asyncio
import random
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from playwright.async_api import Browser, BrowserContext, Page, TimeoutError as PWTimeout

from config import (
    CATEGORY_BLACKLIST,
    CATEGORY_WHITELIST,
    INCLUDE_OWNER_REPLIES,
    MAP_ZOOM,
    MAX_RESULTS_PER_QUERY,
    MAX_RETRIES,
    MIN_DELAY_SEC,
    MAX_DELAY_SEC,
    MIN_REVIEW_TEXT_LEN,
    NAME_BLACKLIST,
    NAME_BLACKLIST_EXCEPTIONS,
    RETRY_BACKOFF_BASE,
    REVIEW_DATE_CUTOFF,
    REVIEW_OLD_RUN_TO_STOP,
    REVIEW_SCROLL_MAX_ROUNDS,
    REVIEW_SCROLL_STABLE_ROUNDS,
    SCROLL_MAX_ROUNDS,
    SCROLL_PAUSE_SEC,
    SCROLL_MIN_ROUNDS,
    SCROLL_STABLE_ROUNDS,
    SKIP_ZERO_REVIEW_COMPANIES,
)
from reviews import Review, parse_relative
from zip_lookup import get_index


@dataclass
class Business:
    name: str
    zip_code: str
    address: str
    city: str
    state: str
    phone: str
    rating: str
    category: str
    keyword: str
    place_url: str
    place_id: str
    # v2 新增：从详情页能拿到的"该公司一共多少条评论"。-1 = 未知。
    review_count: int = -1

    def as_row(self) -> dict:
        return {
            "公司名": self.name, "邮编": self.zip_code, "地址": self.address,
            "城市": self.city, "州": self.state, "电话": self.phone,
            "评分": self.rating, "分类": self.category, "关键词": self.keyword,
        }


PHONE_RE = re.compile(r"\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
ICON_RE = re.compile("[-]")
HOURS_RE = re.compile(
    r"(?:Open(?:s)?\s*\d.*|Closed.*|Closes?\s+\d.*|Opens?\s+\d.*|24\s*hours|Open\s*24.*)",
    re.IGNORECASE,
)
COORD_RE = re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)")
CLOCK_RE = re.compile(r"^\s*\d{1,2}(:\d{2})?\s*(AM|PM)\s*$", re.IGNORECASE)
CATEGORY_WORDS_RE = re.compile(
    r"^[A-Za-z &/\-,]+\s+(service|company|store|center|broker|forwarder|"
    r"carrier|warehouse|courier|shipping|logistics|trucking|delivery)s?$",
    re.IGNORECASE,
)
# 详情页 h2 "Reviews" 旁边的总评论数：可能是 "1,234 reviews" 或 "23 reviews"
REVIEW_COUNT_RE = re.compile(r"([\d,]+)\s+review", re.IGNORECASE)


def _clean_address(raw: str) -> str:
    if not raw:
        return ""
    raw = raw.replace("\u202f", " ").replace("\xa0", " ")
    raw = ICON_RE.sub("", raw)
    parts = [p.strip(" ,·") for p in raw.split("·")]
    cleaned: list[str] = []
    for p in parts:
        if not p:
            continue
        if PHONE_RE.search(p) and len(p) < 25:
            continue
        if HOURS_RE.search(p):
            p = HOURS_RE.sub("", p).strip(" ,")
            if not p:
                continue
        if re.fullmatch(r"[A-Za-z ]+service", p):
            continue
        if CATEGORY_WORDS_RE.match(p):
            continue
        if CLOCK_RE.match(p):
            continue
        if re.fullmatch(r"\d\.\d(?:\(\d+\))?", p):
            continue
        cleaned.append(p)
    street_like = [c for c in cleaned if re.match(r"^\d", c.strip())]
    if street_like:
        return max(street_like, key=len)
    candidates = [c for c in cleaned if re.search(r"\d", c) and re.search(r"[A-Za-z]", c)]
    if candidates:
        return max(candidates, key=len)
    return ""


def _extract_category(frags: list[str]) -> str:
    for frag in frags:
        frag_clean = ICON_RE.sub("", frag).strip(" ·,")
        if not frag_clean or re.search(r"\d", frag_clean):
            continue
        if len(frag_clean) > 60:
            continue
        if not re.fullmatch(r"[A-Za-z &/\-,]+", frag_clean):
            continue
        return frag_clean
    return ""


def _passes_filters(name: str, category: str) -> bool:
    name_lc = name.lower()
    if any(b in name_lc for b in NAME_BLACKLIST):
        # 例外：典型如 "The Home Depot Distribution Center" 是真物流
        if not any(ex in name_lc for ex in NAME_BLACKLIST_EXCEPTIONS):
            return False
    cat_lc = category.lower()
    if any(b in cat_lc for b in CATEGORY_BLACKLIST):
        if "warehouse" not in cat_lc:
            return False
    if not category:
        return False
    return any(w in cat_lc for w in CATEGORY_WHITELIST)


def _extract_place_id(place_url: str) -> str:
    m = re.search(r"!19s([A-Za-z0-9_\-]+)", place_url)
    if m:
        return m.group(1)
    m = re.search(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)", place_url)
    if m:
        return m.group(1)
    return place_url


def _extract_coords(place_url: str) -> Optional[tuple[float, float]]:
    m = COORD_RE.search(place_url)
    if not m:
        return None
    return float(m.group(1)), float(m.group(2))


async def random_sleep() -> None:
    await asyncio.sleep(random.uniform(MIN_DELAY_SEC, MAX_DELAY_SEC))


# ------------------ Context 创建（屏蔽资源） ------------------

# Playwright 的 resource_type 里属于"重资源"的，我们不需要：
_BLOCKED_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}
# 屏蔽纯统计域。不要整域屏蔽 gstatic：Google Maps 的关键 JS chunk
# 也可能来自 gstatic，拦掉会导致结果列表加载不完整。
_BLOCKED_HOST_RE = re.compile(
    r"(?:^|\.)("
    r"google-analytics\.com|"
    r"googletagmanager\.com|"
    r"doubleclick\.net"
    r")$"
)


async def _route_handler(route):
    req = route.request
    if req.resource_type in _BLOCKED_RESOURCE_TYPES:
        try:
            await route.abort()
            return
        except Exception:
            pass
    host = (req.url.split("/", 3)[2] if "://" in req.url else "").lower()
    if _BLOCKED_HOST_RE.search(host):
        try:
            await route.abort()
            return
        except Exception:
            pass
    try:
        await route.continue_()
    except Exception:
        pass


async def make_context(browser: Browser, cookies: "list[dict] | None" = None) -> BrowserContext:
    ctx = await browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 800},
        locale="en-US",
        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
    )
    await ctx.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        "Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4]});"
        "Object.defineProperty(navigator, 'languages', {get: () => ['en-US','en']});"
        "window.chrome = window.chrome || {runtime: {}};"
    )
    if cookies:
        try:
            await ctx.add_cookies(cookies)
        except Exception:
            for c in cookies:
                try:
                    await ctx.add_cookies([c])
                except Exception:
                    pass
    # 屏蔽资源
    await ctx.route("**/*", _route_handler)
    return ctx


# ------------------ Phase 1: 搜索 ------------------

async def _scroll_results_panel(page: Page) -> None:
    # 单结果直接跳详情页的场景（h1.DUwDvf 已经渲染）→ 没有 feed 可滚，直接退
    if await page.locator('h1.DUwDvf').count() > 0:
        return

    feed = page.locator('div[role="feed"]').first
    try:
        # v2.2: feed 应该已经被外层 wait_for_selector 命中过；这里 5s 足够等可见
        await feed.wait_for(state="visible", timeout=5_000)
    except PWTimeout:
        return

    last_count = 0
    stable_rounds = 0
    rounds = 0
    end_marker_loc = page.locator("p.HlvSq, span.HlvSq")
    while True:
        rounds += 1
        try:
            await feed.evaluate("(el) => el.scrollBy(0, Math.max(2500, el.clientHeight * 2))")
        except Exception:
            break
        await asyncio.sleep(SCROLL_PAUSE_SEC)
        cards = await page.locator("a.hfpxzc").count()
        if cards >= MAX_RESULTS_PER_QUERY:
            break
        # v2.2: 第一轮就是 0 card，直接退（绝大多数空 ZIP 都是这种）
        if rounds >= 1 and cards == 0:
            break
        if cards == last_count:
            stable_rounds += 1
        else:
            stable_rounds = 0
            last_count = cards
        if rounds >= SCROLL_MIN_ROUNDS and stable_rounds >= SCROLL_STABLE_ROUNDS:
            break
        if rounds >= 2 and await end_marker_loc.count() > 0:
            break
        if rounds >= SCROLL_MAX_ROUNDS:
            break


async def _extract_card(card_handle, keyword: str, zip_fallback: str) -> "Business | None":
    try:
        anchor = card_handle.locator("a.hfpxzc").first
        name = (await anchor.get_attribute("aria-label")) or ""
        place_url = (await anchor.get_attribute("href")) or ""
        if not name or not place_url:
            return None
        name = name.strip()

        text = (await card_handle.inner_text()).replace("\n", " · ")
        phone_match = PHONE_RE.search(text)
        phone = phone_match.group(0) if phone_match else ""

        frags = await card_handle.locator(".W4Efsd").all_inner_texts()
        address = ""
        for frag in frags:
            if re.search(r"\d+\s+\w+", frag):
                address = _clean_address(frag.replace("\n", " · "))
                if address:
                    break
        if not address:
            for frag in frags:
                cand = _clean_address(frag.replace("\n", " · "))
                if cand and len(cand) > len(address):
                    address = cand

        category = _extract_category(frags)

        rating = ""
        rating_el = card_handle.locator('span[role="img"][aria-label*="star"]').first
        if await rating_el.count():
            label = await rating_el.get_attribute("aria-label") or ""
            m = re.search(r"[\d.]+", label)
            if m:
                rating = m.group(0)

        real_zip = zip_fallback
        city = ""
        state = ""
        fallback_point = get_index().by_zip(zip_fallback)
        if fallback_point:
            city = fallback_point.city
            state = fallback_point.state
        coords = _extract_coords(place_url)
        if coords:
            lat, lng = coords
            if not (18.0 <= lat <= 72.0 and -180.0 <= lng <= -65.0):
                return None
            p = get_index().nearest(lat, lng)
            if p:
                real_zip = p.zip
                city = p.city
                state = p.state

        if not _passes_filters(name, category):
            return None

        return Business(
            name=name, zip_code=real_zip, address=address, city=city, state=state,
            phone=phone, rating=rating, category=category, keyword=keyword,
            place_url=place_url, place_id=_extract_place_id(place_url),
        )
    except Exception:
        return None


def _build_url(keyword: str, zip_code: str) -> str:
    target = get_index().by_zip(zip_code)
    if target is None:
        query = f"{keyword} near {zip_code}".replace(" ", "+")
        return f"https://www.google.com/maps/search/{query}/?hl=en"
    query = f"{keyword} near {target.city} {target.state} {zip_code}".replace(" ", "+")
    return (
        f"https://www.google.com/maps/search/{query}/"
        f"@{target.lat:.5f},{target.lng:.5f},{MAP_ZOOM}z/?hl=en"
    )


async def scrape_query(
    ctx: BrowserContext,
    keyword: str,
    zip_code: str,
) -> "list[Business]":
    """Run a single (keyword, zip) search on the given shared context."""
    last_err: "Exception | None" = None
    for attempt in range(1, MAX_RETRIES + 1):
        page = await ctx.new_page()
        try:
            url = _build_url(keyword, zip_code)
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            consent = page.get_by_role("button", name=re.compile("Accept all", re.I))
            if await consent.count():
                try:
                    await consent.first.click(timeout=2_000)
                except Exception:
                    pass
            try:
                await page.wait_for_selector('div[role="feed"], h1.DUwDvf', timeout=10_000)
            except PWTimeout:
                await page.close()
                return []

            await _scroll_results_panel(page)

            cards = await page.locator("div.Nv2PK").all()
            results: list[Business] = []
            for card in cards[:MAX_RESULTS_PER_QUERY]:
                b = await _extract_card(card, keyword, zip_code)
                if b:
                    results.append(b)

            await page.close()
            return results
        except Exception as e:
            last_err = e
            try:
                await page.close()
            except Exception:
                pass
            backoff = RETRY_BACKOFF_BASE * attempt + random.random()
            await asyncio.sleep(backoff)
    if last_err:
        raise last_err
    return []


# ------------------ Phase 2: 评论 ------------------

async def _open_reviews(page: Page) -> bool:
    async def reviews_visible() -> bool:
        return (await page.locator("div[data-review-id]").count()) > 0

    if await reviews_visible():
        return True

    for sel in [
        'button[aria-label^="More reviews"]',
        'button[aria-label="All reviews"]',
        'button[jsaction*="moreReviews"]',
    ]:
        loc = page.locator(sel).first
        if await loc.count():
            try:
                await loc.click(timeout=3_000)
                try:
                    await page.wait_for_selector("div[data-review-id]", timeout=6_000)
                    return True
                except PWTimeout:
                    pass
            except Exception:
                pass

    for sel in [
        'button[role="tab"][aria-label^="Reviews"]',
        'button.hh2c6[aria-label*="eviews"]',
    ]:
        loc = page.locator(sel).first
        if await loc.count():
            try:
                await loc.click(timeout=2_000)
                try:
                    await page.wait_for_selector("div[data-review-id]", timeout=5_000)
                    return True
                except PWTimeout:
                    pass
            except Exception:
                pass

    # Fallback: 滚 panel
    # v2.2: 15 轮太多，8 轮足够触发 lazy-load；多数公司不会走到这里
    for _round in range(8):
        try:
            scrolled = await page.evaluate("""
                () => {
                    const panels = Array.from(document.querySelectorAll('div.m6QErb'));
                    let best = null, bestExtra = 0;
                    for (const el of panels) {
                        const extra = el.scrollHeight - el.clientHeight;
                        if (extra > bestExtra) { bestExtra = extra; best = el; }
                    }
                    if (best && bestExtra > 50) {
                        best.scrollBy(0, 1000);
                        return true;
                    }
                    return false;
                }
            """)
        except Exception:
            scrolled = False
        if not scrolled:
            try:
                await page.mouse.wheel(0, 900)
            except Exception:
                pass
        await asyncio.sleep(0.5)
        if await reviews_visible():
            return True
    return await reviews_visible()


async def _sort_by_newest(page: Page) -> None:
    try:
        btn = page.get_by_role("button", name=re.compile(r"Sort", re.I))
        if await btn.count() == 0:
            return
        await btn.first.click(timeout=2_500)
        newest = page.get_by_role("menuitemradio", name=re.compile(r"^Newest$", re.I))
        if await newest.count() == 0:
            newest = page.get_by_role("menuitem", name=re.compile(r"^Newest$", re.I))
        if await newest.count():
            await newest.first.click(timeout=2_500)
            await asyncio.sleep(0.4)
    except Exception:
        pass


async def _read_review_count(page: Page) -> int:
    """从详情页 header 抓取该公司一共多少条评论。失败返回 -1。"""
    try:
        body = await page.locator("body").inner_text(timeout=2_000)
    except Exception:
        return -1
    # 评分附近的 "(123)" 或 "1,234 reviews"
    m = REVIEW_COUNT_RE.search(body)
    if m:
        try:
            return int(m.group(1).replace(",", ""))
        except ValueError:
            return -1
    return -1


async def _read_address(page: Page) -> str:
    """从详情页 button[data-item-id='address'] 抓地址。失败返回空。"""
    try:
        loc = page.locator('button[data-item-id="address"]').first
        if await loc.count() == 0:
            return ""
        label = await loc.get_attribute("aria-label") or ""
        # aria-label 形如 "Address: 1162 St Georges Ave, Avenel, NJ 07001"
        if ":" in label:
            label = label.split(":", 1)[1]
        return label.strip(" ,")
    except Exception:
        return ""


async def _scroll_reviews(page: Page, cutoff: date) -> int:
    last_count = 0
    stable = 0
    today = date.today()
    for _ in range(REVIEW_SCROLL_MAX_ROUNDS):
        try:
            await page.evaluate("""
                () => {
                    const panels = Array.from(document.querySelectorAll('div.m6QErb'));
                    let best = null, bestExtra = 0;
                    for (const el of panels) {
                        const extra = el.scrollHeight - el.clientHeight;
                        if (extra > bestExtra) { bestExtra = extra; best = el; }
                    }
                    if (best) best.scrollBy(0, 1500);
                }
            """)
        except Exception:
            await page.mouse.wheel(0, 1500)
        await asyncio.sleep(0.5)
        # 展开 More
        try:
            mores = page.locator('button[aria-label="See more"], button:has-text("More")')
            for i in range(min(await mores.count(), 25)):
                try:
                    await mores.nth(i).click(timeout=400)
                except Exception:
                    pass
        except Exception:
            pass
        cards = page.locator("div[data-review-id]")
        count = await cards.count()
        if count == last_count:
            stable += 1
            if stable >= REVIEW_SCROLL_STABLE_ROUNDS:
                break
        else:
            stable = 0
            last_count = count
        # 提前停滚：看最后 REVIEW_OLD_RUN_TO_STOP 张是不是都早于 cutoff
        if count >= REVIEW_OLD_RUN_TO_STOP:
            old_run = 0
            for i in range(count - 1, max(count - REVIEW_OLD_RUN_TO_STOP - 1, -1), -1):
                try:
                    txt = await cards.nth(i).locator("span.rsqaWe, span.xRkPPb").first.inner_text(timeout=400)
                except Exception:
                    txt = ""
                d = parse_relative(today, txt)
                if d and d < cutoff:
                    old_run += 1
                else:
                    break
            if old_run >= REVIEW_OLD_RUN_TO_STOP:
                break
    return last_count


async def _parse_one_review(card, place_id: str, today: date) -> "Review | None":
    try:
        author = ""
        try:
            author = (await card.locator("div.d4r55, .WNxzHc").first.inner_text(timeout=300)).strip()
            author = author.split("\n")[0].strip()
        except Exception:
            pass
        rating = 0
        try:
            stars_el = card.locator('span[role="img"][aria-label*="star"]').first
            label = await stars_el.get_attribute("aria-label") or ""
            m = re.search(r"\d", label)
            if m:
                rating = int(m.group(0))
        except Exception:
            pass
        date_txt = ""
        try:
            date_txt = (await card.locator("span.rsqaWe, span.xRkPPb").first.inner_text(timeout=300)).strip()
        except Exception:
            pass
        posted = parse_relative(today, date_txt)
        if posted is None:
            return None
        text = ""
        try:
            text = (await card.locator("span.wiI7pd, div.MyEned").first.inner_text(timeout=300)).strip()
        except Exception:
            pass
        has_owner_reply = False
        try:
            has_owner_reply = await card.locator("div.CDe7pd, .PBK6be").count() > 0
        except Exception:
            pass

        if len(text) < MIN_REVIEW_TEXT_LEN:
            return None

        photo_urls: list[str] = []
        try:
            photo_els = card.locator('button.Tya61d, button[data-photo-index]')
            for i in range(min(await photo_els.count(), 30)):
                style = await photo_els.nth(i).get_attribute("style") or ""
                m = re.search(r'url\(["\']?(https?://[^"\')]+)', style)
                if m:
                    photo_urls.append(m.group(1))
        except Exception:
            pass

        return Review(
            place_id=place_id, author=author, rating=rating, text=text,
            posted_on=posted.isoformat(), photo_urls=photo_urls,
            has_owner_reply=has_owner_reply,
        )
    except Exception:
        return None


async def scrape_reviews(
    ctx: BrowserContext,
    business: Business,
    cutoff_iso: str = REVIEW_DATE_CUTOFF,
    today: "date | None" = None,
) -> "tuple[list[Review], str, int]":
    """打开公司详情页，返回 (reviews, fetched_address, review_count)。

    review_count 返回 -1 表示没读到；SKIP_ZERO_REVIEW_COMPANIES + review_count==0
    时直接跳过滚动评论的步骤。fetched_address 用来补全 Phase 1 没拿到的地址。
    """
    today = today or date.today()
    cutoff = datetime.strptime(cutoff_iso, "%Y-%m-%d").date()

    last_err: "Exception | None" = None
    for attempt in range(1, MAX_RETRIES + 1):
        page = await ctx.new_page()
        try:
            await page.goto(business.place_url, wait_until="domcontentloaded", timeout=45_000)
            consent = page.get_by_role("button", name=re.compile("Accept all", re.I))
            if await consent.count():
                try:
                    await consent.first.click(timeout=2_000)
                except Exception:
                    pass
            try:
                await page.wait_for_selector('h1.DUwDvf, h1.fontHeadlineLarge', timeout=12_000)
            except PWTimeout:
                pass

            # 顺手抓地址（如果原本为空）
            fetched_addr = ""
            if not business.address.strip():
                fetched_addr = await _read_address(page)

            review_count = await _read_review_count(page)
            if SKIP_ZERO_REVIEW_COMPANIES and review_count == 0:
                await page.close()
                return [], fetched_addr, 0

            if not await _open_reviews(page):
                await page.close()
                return [], fetched_addr, review_count
            await asyncio.sleep(0.5)

            # v2.2: 评论数很少时（≤4），默认排序 "Most relevant" 已经包含最新几条，
            # 不用排序 + 不用滚（一屏放得下）；省 ~1.5s/公司
            need_sort_and_scroll = not (0 <= review_count <= 4)
            if need_sort_and_scroll:
                await _sort_by_newest(page)
                await asyncio.sleep(0.4)
                await _scroll_reviews(page, cutoff)

            cards = await page.locator("div[data-review-id]").all()
            results: list[Review] = []
            seen_ids: set[str] = set()
            for card in cards:
                rid = await card.get_attribute("data-review-id") or ""
                if rid and rid in seen_ids:
                    continue
                if rid:
                    seen_ids.add(rid)
                rv = await _parse_one_review(card, business.place_id, today)
                if rv is None:
                    continue
                posted_d = datetime.strptime(rv.posted_on, "%Y-%m-%d").date()
                if posted_d < cutoff:
                    continue
                if not INCLUDE_OWNER_REPLIES and rv.has_owner_reply:
                    pass
                results.append(rv)

            results.sort(key=lambda r: r.posted_on, reverse=True)
            await page.close()
            return results, fetched_addr, review_count
        except Exception as e:
            last_err = e
            try:
                await page.close()
            except Exception:
                pass
            backoff = RETRY_BACKOFF_BASE * attempt + random.random()
            await asyncio.sleep(backoff)
    if last_err:
        raise last_err
    return [], "", -1
