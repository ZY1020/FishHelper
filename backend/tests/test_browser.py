"""Run explicitly with FISHHELPER_BROWSER_TESTS=1. All requests use local test responses."""
import asyncio
import os
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs,urlsplit
from uuid import uuid4

from fishhelper.browser_search import HOME, search_window
from fishhelper.contracts import BrowserBatch, WindowAction
from fishhelper.crawler import StopCrawl
from fishhelper.gallery import collect_gallery
from fishhelper.prepared_window import PreparedWindows
from fishhelper.sources import SourceError


@unittest.skipUnless(os.getenv("FISHHELPER_BROWSER_TESTS") == "1", "requires Chrome and Playwright")
class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_window_isolation_and_resume(self):
        from playwright.async_api import async_playwright
        windows = PreparedWindows()
        task_id = uuid4()
        plan = {"id": "pause", "platforms": ["xianyu", "1688"], "term": "吹风机"}
        observed = []

        async def offline(route):
            url = urlsplit(route.request.url)
            if route.request.url == HOME["xianyu"]:
                html = """<input type=password><button onclick="document.querySelector('input').remove()">已登录</button>
                          <form target="_blank" action="/search"><input name=q placeholder="搜索"></form>"""
            elif url.hostname == "www.goofish.com" and url.path == "/search":
                observed.append(parse_qs(url.query)["q"])
                html = '<a href="/item?id=456">负离子吹风机<br>¥57<br>已售12件<img src="https://img.alicdn.com/logo.png"></a>'
            elif route.request.url == "https://www.goofish.com/item?id=456":
                html = '''<div class="picList--5sh">
                    <img src="//img.alicdn.com/box-0-xy_item.jpg_100x100Q90.jpg_.webp">
                    <img src="//gw.alicdn.com/icon-tps-84-60.png">
                    <img class="user-avatar" src="//img.alicdn.com/face.jpg">
                    <img src="//img.alicdn.com/y-mtopupload.jpg_110x10000Q90.jpg_.webp">
                    <img data-src="https://outside.example/a.jpg">
                    <img data-src="https://img.alicdn.com/b.jpg?token=secret">
                    <a href="/item?id=123"><img src="//img.alicdn.com/other-xy_item.jpg"></a>
                    </div>
                    <div class="preview"><img src="//img.alicdn.com/box-0-xy_item.jpg_900x10000Q90.jpg_.webp"></div>
                    <div class="recommend"><div class="gallery"><img src="//img.alicdn.com/extra-xy_item.jpg"></div></div>
                    <script>setTimeout(()=>document.querySelector('div').insertAdjacentHTML('beforeend',
                    '<img width="80" height="80" src="data:," data-original="//img.alicdn.com/scarf-0-xy_item.jpg_80x80.jpg">'),650)
                    document.querySelector('.picList--5sh').onmouseover = e => {
                        if (e.target.dataset.original) document.querySelector('.preview img').src = '//img.alicdn.com/scarf-0-xy_item.jpg';
                    };</script>'''
            elif route.request.url == HOME["1688"]:
                html = '<input type=search>'
            else:
                return await route.abort()
            await route.fulfill(content_type="text/html; charset=utf-8", body=html)

        @asynccontextmanager
        async def launch(direct):
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True,
                                                   proxy={"server":"http://127.0.0.1:1"})
                try:
                    context = await browser.new_context(service_workers="block")
                    await context.route("**/*", offline)
                    yield context
                finally:
                    await browser.close()

        async def act(action, platform=None, page=None, task=task_id):
            return await windows.run(task, plan, WindowAction(interrupt_id=plan["id"], action=action,
                                                              platform=platform, page_id=page))

        async def manual_login():
            context = windows.windows[task_id, "pause"].context
            await context.pages[0].get_by_role("button", name="已登录").click()

        with patch("fishhelper.prepared_window.task_context", launch), patch(
                "fishhelper.prepared_window.check_rules") as rules:
            try:
                self.assertFalse((await act("detect"))["open"])
                [target] = (await act("open", "xianyu"))["pages"]
                self.assertEqual(len((await act("open", "xianyu"))["pages"]), 1)
                self.assertFalse((await act("detect", task=uuid4()))["open"])
                with self.assertRaisesRegex(SourceError, "登录"):
                    await act("collect", "xianyu", target["id"])
                rules.assert_not_called()
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(manual_login(), windows.loop))
                await act("open", "1688")
                with self.assertRaises(SourceError):
                    await act("collect", "1688", target["id"])
                rules.side_effect = SourceError("站点限制")
                with self.assertRaisesRegex(SourceError, "站点限制"):
                    await act("collect", "xianyu", target["id"])
                self.assertFalse(observed)
                rules.side_effect = None
                result = await act("collect", "xianyu", target["id"])
                [item] = BrowserBatch(listings=result["listings"]).listings
                self.assertEqual(item.listing_id, "456")
                self.assertEqual(item.sales.displayed_text, "已售12件")
                self.assertEqual(item.image_reference_urls, [])
                with patch("fishhelper.prepared_window.PublicReader.check_access") as check:
                    async def album(key):
                        return await windows.run(task_id, plan, WindowAction(interrupt_id=plan["id"], action="gallery",
                                                                            platform="xianyu", listing_id=key))
                    with self.assertRaisesRegex(SourceError, "不在"):
                        await album("999")
                    check.assert_not_called()
                    pics = await album("456")
                    check.assert_awaited_once_with("https://www.goofish.com/item?id=456")
                    self.assertEqual(pics["image_reference_urls"], [
                        "https://img.alicdn.com/box-0-xy_item.jpg_900x10000Q90.jpg_.webp",
                        "https://img.alicdn.com/scarf-0-xy_item.jpg"])
                [matched] = [p for p in result["pages"] if p["matches"]]
                with patch("fishhelper.prepared_window.IDLE_SECONDS", .2):
                    await act("collect", "xianyu", matched["id"])
                    self.assertEqual(observed, [["吹风机"]])
                    await asyncio.sleep(.6)
                    self.assertFalse((await act("detect"))["open"])
                await act("open", "1688")
                self.assertFalse((await act("close"))["open"])
                saved = {"id": "gallery", "platforms": ["xianyu"], "term": ""}
                async def from_report(action):
                    target = {"saved_url":"https://www.goofish.com/item?id=456"} if action == "gallery" else {}
                    return await windows.run(task_id, {**saved, **target}, WindowAction(
                        interrupt_id="gallery", action=action, platform="xianyu",
                        listing_id="456" if action == "gallery" else None))
                with patch("fishhelper.prepared_window.PublicReader.check_access"):
                    await from_report("open")
                    self.assertEqual((await from_report("gallery"))["image_reference_urls"],
                                     pics["image_reference_urls"])
                    self.assertIn((task_id, "gallery"), windows.windows)
                    await windows.release(task_id, "gallery")
                    self.assertNotIn((task_id, "gallery"), windows.windows)
            finally:
                await windows.shutdown()

    async def test_dynamic_results(self):
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True,
                                               proxy={"server": "http://127.0.0.1:1"})
            try:
                for platform, encoding in (("xianyu", "utf-8"), ("1688", "gbk"), ("1688", "utf-8")):
                    context = await browser.new_context(service_workers="block")
                    search_url, key, path = ("https://www.goofish.com/search","q","/item?id=123") if platform == "xianyu" else (
                        "https://s.1688.com/selloffer/offer_search.htm","keywords","https://detail.1688.com/offer/234.html")
                    observed = []

                    async def offline(route):
                        request = route.request
                        if request.url == HOME[platform]:
                            target = "_blank" if platform == "1688" else "_self"
                            html = f'<form action="{search_url}" target="{target}"><input name="{key}" placeholder="搜索"></form>'
                        elif request.url.startswith(search_url+"?"):
                            observed.append(parse_qs(urlsplit(request.url).query, encoding=encoding)[key])
                            html = f"""<script>setTimeout(() => document.body.innerHTML =
                                '<a href="{path}">围巾 #秋冬<br>¥39.5<br>15人想要<img src="https://image.example/pic"></a>'
                                + '<a href="{path}">重复</a><a href="https://example.org/item?id=12">其他网站</a>',200)</script><body/>"""
                        elif request.url == "https://www.goofish.com/item?id=123":
                            html = '<div class="slider"><img src="//img.alicdn.com/one.jpg"><img src="//img.alicdn.com/two.jpg"></div>'
                        else:
                            return await route.abort()
                        await route.fulfill(content_type="text/html; charset="+encoding,
                                            body=html.encode(encoding, errors="xmlcharrefreplace"))
                    await context.route("**/*", offline)
                    info = {"issues":[]}
                    reader = AsyncMock() if platform == "xianyu" else None
                    [row] = await search_window(context, platform, "围巾", info, reader)
                    self.assertEqual(observed, [["围巾"]])
                    self.assertEqual(info, {"pages":1, "links":1, "issues":[]})
                    self.assertEqual(str(row.sample_price_yuan), "39.5")
                    self.assertIsNone(row.sales)
                    self.assertEqual(row.tags, ["秋冬"])
                    self.assertEqual(row.source_kind, "rendered_page")
                    if reader:
                        self.assertEqual(row.image_origin, "detail_gallery")
                        self.assertEqual([str(u) for u in row.image_reference_urls],
                                         ["https://img.alicdn.com/one.jpg","https://img.alicdn.com/two.jpg"])
                    else:
                        self.assertFalse(row.image_reference_urls)
                    await context.close()
                for html, reason in [('<input type="password">', "登录"),
                                     ('<p>非法访问，请使用正常浏览器访问闲鱼</p>', "平台拒绝")]:
                    context = await browser.new_context(service_workers="block")
                    await context.route("**/*", lambda route: route.fulfill(
                        content_type="text/html; charset=utf-8", body=html))
                    with self.assertRaisesRegex(SourceError, reason):
                        await search_window(context, "xianyu", "围巾", {})
                    await context.close()
            finally:
                await browser.close()

    async def test_1688_gallery_and_access_screen(self):
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True,
                                               proxy={"server":"http://127.0.0.1:1"})
            try:
                context = await browser.new_context(service_workers="block")
                url = "https://detail.1688.com/offer/123.html"
                markup = '''<div class="offer-gallery">
                    <picture><source srcset="//cbu01.alicdn.com/one.jpg_120x120.jpg 120w, //cbu01.alicdn.com/one.jpg 900w">
                    <img src="//cbu01.alicdn.com/one.jpg_120x120.jpg"></picture>
                    <div style="background-image:url(//cbu01.alicdn.com/two.jpg)"></div></div>
                    <script type="application/ld+json">{"@type":"Product","productID":"456",
                        "image":"https://img.alicdn.com/wrong.jpg"}</script>
                    <meta property="og:image" content="https://img.alicdn.com/other.jpg">'''
                async def respond(route):
                    if route.request.url != url:
                        return await route.abort()
                    await route.fulfill(content_type="text/html; charset=utf-8", body=markup)
                await context.route("**/*", respond)
                reader = AsyncMock()
                with self.assertRaises(SourceError):
                    await collect_gallery(context, reader, "1688", "321", url)
                reader.check_access.assert_not_called()
                self.assertEqual(await collect_gallery(context, reader, "1688", "123", url),
                                 ["https://cbu01.alicdn.com/one.jpg", "https://cbu01.alicdn.com/two.jpg"])
                self.assertEqual(len(context.pages), 0)
                markup = '<input type="password"><div class="gallery"><img src="//img.alicdn.com/logo.jpg"></div>'
                with self.assertRaisesRegex(StopCrawl, "登录"):
                    await collect_gallery(context, reader, "1688", "123", url, keep_login=True)
                self.assertEqual(len(context.pages), 1)
                await context.pages[0].set_content('''<script type="application/ld+json">{"@type":"Product",
                    "productID":"123","image":["https://img.alicdn.com/product.jpg"]}</script>''')
                self.assertEqual(await collect_gallery(context, reader, "1688", "123", url),
                                 ["https://img.alicdn.com/product.jpg"])
                self.assertEqual(len(context.pages), 1)
            finally:
                await browser.close()
