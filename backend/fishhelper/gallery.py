"""Read a single product album from a browser tab in the current task context."""
import asyncio
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from .crawler import StopCrawl, canonical
from .sources import SourceError, safe_url


EXTRACT = Path(__file__).with_name("gallery.js").read_text(encoding="utf-8")
IMAGE_HOSTS = ("alicdn.com", "tbcdn.cn", "1688.com", "goofish.com", "taobaocdn.com", "taobao.com", "alibaba.com")


class LoginRequired(StopCrawl):
    pass


def gallery_url(url):
    if not isinstance(url, str) or len(url) > 2048 or not safe_url(url):
        return False
    host = urlsplit(url).hostname
    return any(host == domain or host.endswith("." + domain) for domain in IMAGE_HOSTS)


async def read_album(page, platform, pair, *, allow_hover):
    from playwright.async_api import Error
    from .browser_search import check_access_screen

    params = {"platform": platform, "listingId": pair[0], "hosts": IMAGE_HOSTS}

    async def scan():
        if canonical(platform, page.url, page.url) != pair:
            raise StopCrawl("详情页已跳转，请在独立窗口检查登录状态。")
        try:
            await check_access_screen(page)
        except StopCrawl:
            raise
        except SourceError as exc:
            raise LoginRequired(str(exc) + "。请在独立窗口处理后重试。") from None
        rows = await page.evaluate(EXTRACT, params)
        if canonical(platform, page.url, page.url) != pair:
            raise StopCrawl("详情页已切换，未保留图片。")
        return [entry for entry in rows[:10] if gallery_url(entry["url"])]

    previous = []
    stable = 0
    for _ in range(20):
        rows = await scan()
        stable = stable + 1 if rows and rows == previous else 0
        if stable >= (4 if len(rows) > 1 else 7):
            break
        previous = rows
        await asyncio.sleep(.3)
    # Only hover in our own tab. A switch of preview must match the thumbnail's file path.
    if allow_hover:
        for i, entry in enumerate(rows):
            if not entry["thumbnail"]:
                continue
            handle = await page.evaluate_handle(EXTRACT, {**params, "target": entry["key"]})
            try:
                if not handle.as_element():
                    continue
                try:
                    await handle.as_element().hover(timeout=650)
                except Error:
                    continue
                await asyncio.sleep(.3)
                for image in await scan():
                    if image["key"] == entry["key"] and image["score"] > entry["score"]:
                        rows[i] = image
            finally:
                await handle.dispose()
    return [entry["url"] for entry in rows]


async def collect_gallery(context, reader, platform, listing_id, url, *, keep_login=False):
    """No caller-supplied navigation. Only follow the exact item selected by the backend."""
    from playwright.async_api import Error

    pair = (listing_id, url)
    if not url or canonical(platform, url, url) != pair:
        raise SourceError("未找到对应商品，请重新读取列表。")
    await reader.check_access(url)
    page = next((p for p in context.pages if not p.is_closed() and canonical(platform, p.url, p.url) == pair), None)
    owned = page is None
    if owned:
        page = await context.new_page()

    async def restrict(route):
        request = route.request
        if (request.is_navigation_request() and request.frame == page.main_frame
                and canonical(platform, request.url, request.url) != pair):
            return await route.abort()
        await route.fallback()

    try:
        if owned:
            await page.route("**/*", restrict)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            if not response or response.status in (401, 403, 429):
                raise StopCrawl("平台限制访问详情页，已暂停取图。")
            if not response.ok:
                raise SourceError(f"详情页无法打开（HTTP {response.status}）")
        return await read_album(page, platform, pair, allow_hover=owned)
    except LoginRequired:
        if keep_login and owned and not page.is_closed():
            await page.unroute("**/*", restrict)
            owned = False
        raise
    except Error:
        raise StopCrawl("详情页未能正常加载，请检查任务窗口和登录状态后重试。") from None
    finally:
        if owned:
            with suppress(Error):
                await page.close()
