"""User-assisted search in isolated, temporary Chrome windows owned by FishHelper."""
import asyncio
import sys
import threading
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .browser_search import HOME, check_page, matches_search, permitted_page, search_page
from .crawler import PublicReader, SITES, StopCrawl
from .gallery import collect_gallery
from .sources import SourceError


IDLE_SECONDS = 15 * 60
MAX_WINDOWS = 3


@asynccontextmanager
async def task_context(direct):
    from playwright.async_api import async_playwright

    async with async_playwright() as driver:
        browser = await driver.chromium.launch(
            channel="chrome", headless=False, chromium_sandbox=True, timeout=15000,
            args=["--no-proxy-server"] if direct else [],
        )
        try:
            context = await browser.new_context(accept_downloads=False, locale="zh-CN")
            context.set_default_timeout(3500)
            yield context
        finally:
            await browser.close()


async def check_rules(platform, term, direct):
    async with httpx.AsyncClient(timeout=12, trust_env=not direct) as client:
        reader = PublicReader(client)
        await reader.check_access(HOME[platform])
        await reader.check_access(SITES[platform].search_url(term))


def preview(sample):
    return {**sample.model_dump(mode="json", include={
        "listing_id", "observed_at", "title", "description_reference", "tags",
        "sample_price_yuan", "sales", "image_reference_urls",
    }), "source_url": sample.source_ref}


class Window:
    """Only expose opaque handles for supported tabs. Login pages stay in Chrome."""

    def __init__(self, context, stack):
        self.context = context
        self.stack = stack
        self.pages = {}
        self.targets = {}
        self.reader = None
        self.timer = None

    def inspect(self, plan):
        pages = {}
        rows = []
        for position, page in enumerate(self.context.pages, 1):
            if page.is_closed():
                continue
            platform = next((p for p in plan["platforms"] if permitted_page(p, page.url)), None)
            if not platform:
                continue
            # Invalidate a selection when the user navigates away or changes the search.
            key = next((k for k, pair in self.pages.items() if pair == (page, page.url)), None) or uuid4()
            pages[key] = (page, page.url)
            rows.append({"id": str(key), "position": position, "platform": platform,
                         "home": urlsplit(page.url).path in ("", "/"),
                         "matches": matches_search(platform, page.url, plan["term"])})
        self.pages = pages
        return {"open": True, "pages": rows}

    async def open_site(self, platform):
        for page in self.context.pages:
            if not page.is_closed() and permitted_page(platform, page.url):
                await page.bring_to_front()
                return
        page = await self.context.new_page()
        await page.bring_to_front()
        response = await page.goto(HOME[platform], wait_until="domcontentloaded", timeout=18000)
        if not response or not response.ok:
            raise SourceError("平台首页未正常打开，请检查任务窗口中的提示。")

    async def collect(self, command, term, direct):
        page, url = self.pages.get(command.page_id, (None, ""))
        platform = command.platform
        if not page or page.is_closed() or page.url != url or not permitted_page(platform, url):
            raise SourceError("所选网页已变化或关闭，请重新检测网页。")
        await check_page(page, platform)
        await check_rules(platform, term, direct)
        if page.is_closed() or page.url != url:
            raise SourceError("所选网页已变化，请重新检测网页。")
        await page.bring_to_front()
        samples = await search_page(page, platform, term, {}, limit=10)
        for sample in samples:
            self.targets[platform, sample.listing_id] = sample.source_ref
        return [preview(s) for s in samples]

    async def gallery(self, command, direct, saved_url=None):
        url = saved_url or self.targets.get((command.platform, command.listing_id))
        if not url:
            raise SourceError("该商品不在本任务读取的列表中，请重新采集。")
        if not self.reader:
            client = await self.stack.enter_async_context(httpx.AsyncClient(timeout=12, trust_env=not direct))
            self.reader = PublicReader(client)
        try:
            urls = await collect_gallery(self.context, self.reader, command.platform, command.listing_id,
                                         url, keep_login=True)
            return {"image_reference_urls": urls, "issue": "" if urls else "详情页未找到可确认的商品相册。"}
        except StopCrawl as exc:
            raise SourceError(str(exc)) from None
        except SourceError as exc:
            return {"image_reference_urls": [], "issue": str(exc)}


class PreparedWindows:
    """Playwright lives on one subprocess-capable loop, separate from psycopg on Windows."""

    def __init__(self, direct=False):
        self.direct = direct
        self.loop = None
        self.windows = {}
        self.busy = set()

    async def run(self, task_id, plan, command):
        key = (task_id, plan["id"])
        if self.loop is None:
            if command.action != "open" and not plan.get("saved_url"):
                if command.action in ("collect", "gallery"):
                    raise SourceError("任务窗口已关闭，请重新打开并登录。")
                return {"open": False, "pages": []}
            factory = asyncio.ProactorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
            self.loop = factory()
            self.thread = threading.Thread(target=self.loop.run_forever, name="fishhelper-windows", daemon=True)
            self.thread.start()
        future = asyncio.run_coroutine_threadsafe(self._handle(key, plan, command), self.loop)
        return await asyncio.wrap_future(future)

    async def _handle(self, key, plan, command):
        if key in self.busy:
            raise SourceError("该任务正在操作浏览器，请稍后再试。")
        self.busy.add(key)
        try:
            async with asyncio.timeout(60):
                return await self._operate(key, plan, command)
        except ImportError:
            raise SourceError("请先安装 Playwright 并重启 FishHelper。") from None
        except (TimeoutError, OSError):
            raise SourceError("浏览器操作超时或启动失败，请检查任务窗口和网络连接。") from None
        finally:
            self.busy.discard(key)
            window = self.windows.get(key)
            if window:
                window.timer = self.loop.call_later(IDLE_SECONDS, self._expire, key, window)

    async def _operate(self, key, plan, command):
        window = self.windows.get(key)
        if window:
            window.timer.cancel()
            if command.action == "close" or not window.context.pages:
                await self._close(key)
                window = None
        if not window and command.action != "open" and not plan.get("saved_url"):
            if command.action in ("collect", "gallery"):
                raise SourceError("任务窗口已关闭或过期，请重新打开并登录。")
            return {"open": False, "pages": []}
        if command.action == "detect":
            return window.inspect(plan)
        from playwright.async_api import Error

        try:
            if not window:
                if len(self.windows) >= MAX_WINDOWS:
                    raise SourceError("已有 3 个任务窗口，请先关闭不用的窗口。")
                async with AsyncExitStack() as stack:
                    context = await stack.enter_async_context(task_context(self.direct))
                    window = self.windows[key] = Window(context, stack.pop_all())
            listings = []
            if command.action == "open":
                await window.open_site(command.platform)
            elif command.action == "collect":
                listings = await window.collect(command, plan["term"], self.direct)
            elif command.action == "gallery":
                try:
                    return await window.gallery(command, self.direct, plan.get("saved_url"))
                finally:
                    # Keep a manually prepared session for the next product, never an empty browser.
                    if plan.get("saved_url") and not window.context.pages:
                        await self._close(key)
            return {**window.inspect(plan), "listings": listings}
        except Error:
            if not window:
                raise SourceError("无法启动独立 Chrome，请检查本机 Chrome 安装和桌面环境。") from None
            raise SourceError("页面已关闭、跳转或未加载完成。请检查任务窗口并重新检测。") from None

    def _expire(self, key, window):
        if self.windows.get(key) is window and key not in self.busy:
            self.loop.create_task(self._close(key))

    async def _close(self, key):
        window = self.windows.pop(key, None)
        if window:
            if window.timer:
                window.timer.cancel()
            with suppress(Exception):
                await window.stack.aclose()

    async def release(self, task_id, interrupt_id):
        if self.loop:
            future = asyncio.run_coroutine_threadsafe(self._close((task_id, interrupt_id)), self.loop)
            await asyncio.wrap_future(future)

    async def shutdown(self):
        if self.loop:
            async def close_all():
                await asyncio.gather(*(self._close(key) for key in list(self.windows)))

            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(close_all(), self.loop))
            self.loop.call_soon_threadsafe(self.loop.stop)
            await asyncio.to_thread(self.thread.join)
            self.loop.close()
            self.loop = None
