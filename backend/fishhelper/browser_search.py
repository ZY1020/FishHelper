"""Search public pages in a temporary browser. No extension or existing user profile."""
import asyncio
import re
import sys
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import ValidationError

from .contracts import ListingDetail, SalesEvidence
from .crawler import PublicReader, SITES, StopCrawl, canonical
from .gallery import collect_gallery
from .sources import SourceError, snapshot

HOME = {"xianyu": "https://www.goofish.com/", "1688": "https://www.1688.com/"}
INPUTS = ('input[type=search]:visible, input[placeholder*="搜"]:visible, input[aria-label*="搜"]:visible, '
          'input[name=q]:visible, input[name=keywords]:visible, input#search-key:visible, '
          'input[class*="search" i]:visible, [class*="search" i] input[type=text]:visible')
CARDS = {"xianyu": 'a[href*="/item?"]', "1688": 'a[href*="/offer/"][href*=".html"]'}
PRICE = re.compile(r"[¥￥]\s*(\d{1,6}(?:\s*\.\d{1,2})?)(?![\d.,])")
SOLD = re.compile(r"(?:已售|已成交|月销|累计销量|销量)\s*[:：]?\s*\d[\d,.]*[万千+]*\s*(?:件|单|笔)?")
LIMIT = 8


def listing(platform, pair, description, images, *, image_origin=None):
    key, url = pair
    text = description.strip()[:20000]
    title = next((s.strip() for s in text.splitlines()
                  if len(s.strip()) > 1 and not PRICE.match(s.strip()) and not SOLD.match(s.strip())), "")
    if not title or not re.search(r"[a-zA-Z\u4e00-\u9fff]", title):
        return None
    price = PRICE.search(text)
    sold = SOLD.search(text)
    tags = list(dict.fromkeys(re.findall(r"#([^\s#]{1,40})", text)))[:15]
    try:
        item = ListingDetail(listing_id=key, source_url=url, observed_at=datetime.now(timezone.utc),
                             title=title[:120], description_reference=text, image_reference_urls=images,
                             image_origin=image_origin,
                             sample_price_yuan="".join(price[1].split()) if price else None, tags=tags,
                             sales=SalesEvidence(displayed_text=sold[0].strip()[:120]) if sold else None)
    except ValidationError:
        return None
    return snapshot(platform, item).model_copy(update={"source_kind": "rendered_page"})


def permitted_page(platform, url):
    parsed = urlsplit(url)
    expected = urlsplit(SITES[platform].search_template)
    return parsed.scheme == "https" and (
        (parsed.netloc == urlsplit(HOME[platform]).netloc and parsed.path in ("", "/"))
        or (parsed.netloc == expected.netloc and parsed.path == expected.path))


def matches_search(platform, url, term):
    parsed = urlsplit(url)
    if not permitted_page(platform, url) or parsed.path != urlsplit(SITES[platform].search_template).path:
        return False
    key = "q" if platform == "xianyu" else "keywords"
    return any(parse_qs(parsed.query, encoding=encoding, keep_blank_values=True).get(key) == [term]
               for encoding in {"utf-8", SITES[platform].search_encoding})


async def check_page(page, platform):
    if not permitted_page(platform, page.url):
        raise SourceError("页面跳转到登录页或其他地址，已停止读取")
    await check_access_screen(page)


async def check_access_screen(page):
    if await page.get_by_text(re.compile("非法访问|请使用正常浏览器")).first.is_visible():
        raise StopCrawl("平台拒绝自动浏览器访问，已停止读取。")
    if (re.search("登录|验证码|安全验证|访问受限|captcha", await page.title(), re.I)
            or await page.locator('input[type=password]:visible, iframe[src*="captcha"]:visible').count()
            or await page.get_by_text(re.compile("登录后查看|请先登录|滑动验证|访问过于频繁|请完成安全验证")).first.is_visible()):
        raise SourceError("页面要求登录、验证或限制访问，已停止读取")


async def read_cards(page, platform, info, limit=LIMIT):
    anchors = page.locator(CARDS[platform])
    seen, records = set(), []
    for index in range(min(60, await anchors.count())):
        link = anchors.nth(index)
        if not await link.is_visible():
            continue
        pair = canonical(platform, page.url, await link.get_attribute("href") or "")
        if not pair or pair[0] in seen:
            continue
        text = (await link.inner_text()).strip()
        if not text:
            text = (await link.get_attribute("title") or "").strip()
        if not text and await link.locator("img[alt]").count():
            text = await link.locator("img[alt]").first.get_attribute("alt") or ""
        # Card images mix covers, user avatars and platform badges. Fetch the album separately.
        if sample := listing(platform, pair, text, []):
            seen.add(pair[0])
            info["links"] = len(seen)
            records.append(sample)
        if len(records) >= limit:
            break
    return records


async def search_window(context, platform, term, info, reader=None):
    # Limit top-level navigation, including a new tab opened by the site's own search form.
    targets = set()
    async def restrict(route):
        request = route.request
        if (request.is_navigation_request() and request.resource_type == "document"
                and not permitted_page(platform, request.url) and request.url not in targets):
            await route.abort()
        else:
            await route.fallback()

    await context.route("**/*", restrict)
    page = await context.new_page()
    page.set_default_timeout(3000)
    response = await page.goto(HOME[platform], wait_until="domcontentloaded", timeout=18000)
    if not response or not response.ok:
        raise SourceError("平台首页无法访问")
    rows = await search_page(page, platform, term, info)
    if reader:
        try:
            async with asyncio.timeout(32):
                for i, row in enumerate(rows):
                    targets.add(row.source_ref)
                    try:
                        urls = await collect_gallery(context, reader, platform, row.listing_id, row.source_ref)
                        if urls:
                            rows[i] = listing(platform, (row.listing_id, row.source_ref), row.description_reference,
                                              urls, image_origin="detail_gallery") or row
                    except StopCrawl as exc:
                        info["issues"].append(str(exc))
                        break
                    except SourceError as exc:
                        info["issues"].append(str(exc))
        except TimeoutError:
            info["issues"].append("部分商品取图超时，可在报告中补采。")
    return rows


async def submit_search(page, platform, term):
    from playwright.async_api import TimeoutError as BrowserTimeout

    await check_page(page, platform)
    search = page.locator(INPUTS).and_(page.locator('input:not([type]), input[type=text], input[type=search]')).first
    try:
        await search.wait_for(state="visible", timeout=8500)
    except BrowserTimeout:
        await check_page(page, platform)
        raise SourceError("当前页面未找到可用的搜索框") from None
    await check_page(page, platform)
    await search.fill(term)
    if await search.input_value() != term:
        raise SourceError("未能将关键词填入搜索框")
    # Only follow this page or a popup it opens, never another login or search tab.
    pages = [page]
    on_popup = pages.append
    page.on("popup", on_popup)
    try:
        await search.press("Enter")
        for _ in range(36):
            for tab in reversed(pages):
                if not tab.is_closed() and matches_search(platform, tab.url, term):
                    return tab
            if not page.is_closed():
                await check_page(page, platform)
            await asyncio.sleep(.25)
    finally:
        page.remove_listener("popup", on_popup)
    raise SourceError("已提交搜索词，但未能确认对应的搜索结果页。请检查登录状态和搜索词。")


async def search_page(page, platform, term, info, *, limit=LIMIT):
    result = page if matches_search(platform, page.url, term) else await submit_search(page, platform, term)
    info["pages"] = 1
    for _ in range(30):
        await check_page(result, platform)
        if not matches_search(platform, result.url, term):
            raise SourceError("搜索页面已切换，请重新检测网页")
        if await result.locator(CARDS[platform] + ":visible").count():
            await asyncio.sleep(.65)
            await check_page(result, platform)
            if not matches_search(platform, result.url, term):
                raise SourceError("搜索词已改变，请重新检测网页")
            rows = await read_cards(result, platform, info, limit)
            if rows:
                await check_page(result, platform)
                if not matches_search(platform, result.url, term):
                    raise SourceError("搜索词已改变，本次商品未保留")
                return rows
        if await result.get_by_text(re.compile("暂无搜索结果|没有找到相关商品")).first.is_visible():
            raise SourceError("平台提示没有匹配的结果")
        await asyncio.sleep(.4)
    raise SourceError("已进入搜索结果页，但未读取到公开商品卡片")


async def launch(platform, term, info, direct, *, headless=False):
    from playwright.async_api import Error, async_playwright

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(channel="chrome", headless=headless, timeout=15000, chromium_sandbox=True,
                                                args=["--no-proxy-server"] if direct else [])
        except Error:
            raise SourceError("无法启动独立 Chrome 窗口，请检查是否已安装 Chrome 且桌面可用") from None
        try:
            context = await browser.new_context(accept_downloads=False, service_workers="block", locale="zh-CN")
            context.set_default_timeout(3000)
            async with asyncio.timeout(80), httpx.AsyncClient(timeout=12, trust_env=not direct) as client:
                return await search_window(context, platform, term, info, PublicReader(client))
        except Error:
            raise SourceError("浏览器未能完成搜索。页面可能要求验证、跳转或已关闭") from None
        finally:
            await browser.close()


def run_browser(platform, term, info, direct):
    # psycopg uses a selector loop on Windows. Playwright needs subprocess support.
    factory = asyncio.ProactorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        return runner.run(launch(platform, term, info, direct))


async def render_search(client, platform, term, direct):
    info = {"platform": platform, "status": "not_read", "sample_count": 0, "rendered": True,
            "pages": 0, "links": 0, "issues": []}
    rows = []
    try:
        reader = PublicReader(client)
        async with asyncio.timeout(25):
            await reader.check_access(HOME[platform])
            await reader.check_access(SITES[platform].search_url(term))
        rows = await asyncio.to_thread(run_browser, platform, term, info, direct)
        info.update(status="crawled", sample_count=len(rows))
    except ImportError:
        info["issues"].append("缺少 Playwright 依赖，请按使用手册安装后重启")
    except SourceError as exc:
        info["issues"].append(str(exc))
    except (TimeoutError, OSError, ValueError):
        info["issues"].append("浏览器搜索超时或启动失败")
    return rows, info
