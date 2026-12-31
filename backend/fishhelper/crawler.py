"""Bounded HTTP crawl of public, server-rendered catalog pages."""
import asyncio
import re
from time import monotonic
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .contracts import SalesEvidence
from .sources import JsonLdParser, JsonLdSource, MAX_SOURCE_BYTES, SourceError, typed_nodes

AGENT = "FishHelper"
SITES = {
    "xianyu": JsonLdSource("xianyu", "https://www.goofish.com/search?q={query}", ("www.goofish.com",)),
    "1688": JsonLdSource("1688", "https://s.1688.com/selloffer/offer_search.htm?keywords={query}",
                         ("detail.1688.com",)),
}


class StopCrawl(SourceError):
    pass


class CatalogPage(JsonLdParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.next_url = None
        self.meta = {}
        self.in_title = False
        self.title = ""
        self.password = False
        self.field = None
        self.text = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        props = {key: value or "" for key, value in attrs}
        if tag == "title":
            self.in_title = True
        if self.field is None and tag in ("h1", "p", "span", "div"):
            key = props.get("itemprop", "").lower()
            if tag == "h1" and not key:
                key = "name"
            if key in ("name", "description", "price", "pricecurrency", "color", "material", "size", "sku"):
                self.field = (tag, key)
                self.text = []
        if tag == "img" and props.get("itemprop") == "image" and props.get("src"):
            self.meta.setdefault("og:image", props["src"])
        if tag == "input" and props.get("type") == "password":
            self.password = True
        if tag in ("a", "link") and props.get("href"):
            if "next" in props.get("rel", "").lower().split() or props.get("aria-label") == "下一页":
                self.next_url = props["href"]
            elif tag == "a":
                self.links.append(props["href"])
        if tag == "meta" and props.get("content"):
            key = (props.get("property") or props.get("name") or props.get("itemprop") or "").lower()
            self.meta.setdefault(key, props["content"].strip())

    def handle_data(self, data):
        super().handle_data(data)
        if self.in_title:
            self.title += data
        if self.field and self.current is None:
            self.text.append(data)

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if tag == "title":
            self.in_title = False
        if self.field and self.field[0] == tag:
            value = "".join(self.text).strip()
            if value:
                self.meta.setdefault(self.field[1], value)
            self.field = None

    def products(self):
        for doc in self.documents:
            for node in typed_nodes(doc, "ItemList"):
                items = node.get("itemListElement")
                for item in items if isinstance(items, list) else []:
                    if isinstance(item, dict):
                        item = item.get("item", item.get("url"))
                    if isinstance(item, dict):
                        item = item.get("url", item.get("@id"))
                    if isinstance(item, str):
                        yield item
            for node in typed_nodes(doc, "Product"):
                if isinstance(node.get("url"), str):
                    yield node["url"]
        yield from self.links

    def product_documents(self):
        if any(node.get("name") for doc in self.documents for node in typed_nodes(doc, "Product")):
            return self.documents
        m = self.meta
        name = m.get("og:title") or m.get("name")
        description = m.get("og:description") or m.get("description")
        if not name or not (description or m.get("product:price:amount") or m.get("price")):
            raise SourceError("详情页缺少可识别的正文或商品元数据")
        return [{"@type": "Product", "name": name, "description": description,
                 "brand": m.get("product:brand") or m.get("brand"), "image": m.get("og:image") or [],
                 "keywords": m.get("keywords", ""),
                 **{key: m[key] for key in ("size", "material", "color", "sku") if key in m},
                 "offers": {"price": m.get("product:price:amount") or m.get("price"),
                            "priceCurrency": m.get("product:price:currency") or m.get("pricecurrency")}}]


def canonical(platform, base, href):
    try:
        url = urlsplit(urljoin(base, href))
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc != SITES[platform].detail_hosts[0]:
        return None
    if platform == "xianyu" and url.path == "/item":
        key = parse_qs(url.query).get("id", [""])[0]
        if re.fullmatch("[0-9]{1,32}", key):
            return key, f"https://www.goofish.com/item?id={key}"
    if platform == "1688" and (match := re.fullmatch(r"/offer/([0-9]{1,32})\.html", url.path)):
        return match[1], f"https://detail.1688.com{url.path}"
    return None


class PublicReader:
    def __init__(self, client):
        self.client = client
        self.robots = {}
        self.last = {}
        self.requests = 0

    async def fetch(self, url, *, robots=False):
        # Standalone request: do not inherit the client's cookie jar or auth headers.
        req = httpx.Request("GET", url, headers={"User-Agent": "FishHelper/1.0", "Accept": "text/html,text/plain"})
        self.requests += 1
        try:
            response = await self.client.send(req, stream=True, follow_redirects=False, auth=None)
            try:
                if robots and response.status_code == 404:
                    return ""
                if response.is_redirect:
                    raise StopCrawl("页面发生跳转，未跟随登录或其他跳转")
                if response.status_code in (401, 403, 429):
                    raise StopCrawl(f"站点拒绝或限制访问（HTTP {response.status_code}）")
                if not response.is_success:
                    raise SourceError(f"HTTP {response.status_code}")
                data = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    data.extend(chunk)
                    if len(data) > MAX_SOURCE_BYTES:
                        raise SourceError("页面过大")
                charset = (response.charset_encoding or "").lower()
                if charset in ("gbk", "gb2312", "gb18030") or b"charset=gb" in data[:2048].lower():
                    return data.decode("gb18030", errors="replace")
                return data.decode("utf-8-sig", errors="replace")
            finally:
                await response.aclose()
        except httpx.TimeoutException:
            raise StopCrawl("访问站点超时") from None
        except httpx.ProxyError:
            raise StopCrawl("系统代理连接失败，请检查爬虫代理设置") from None
        except httpx.ConnectError:
            raise StopCrawl("无法建立连接，请检查网络和系统代理") from None
        except httpx.HTTPError:
            raise StopCrawl("网页传输失败") from None

    async def check_access(self, url):
        host = urlsplit(url).netloc
        if host not in self.robots:
            policy = RobotFileParser()
            try:
                raw = await self.fetch(f"https://{host}/robots.txt", robots=True)
            except SourceError as exc:
                raise StopCrawl(f"无法读取站点抓取规则，{exc}") from None
            if "<html" in raw.lower() or "<!doctype" in raw.lower():
                raise StopCrawl("站点抓取规则返回异常页面")
            policy.parse(raw.splitlines())
            self.robots[host] = policy
            self.last[host] = monotonic()
        policy = self.robots[host]
        if not policy.can_fetch(AGENT, url):
            raise StopCrawl("站点 robots.txt 禁止抓取此路径")
        rate = policy.request_rate(AGENT)
        delay = max(1, policy.crawl_delay(AGENT) or 0, rate.seconds / rate.requests if rate and rate.requests else 0)
        await asyncio.sleep(max(0, self.last[host] + delay - monotonic()))
        self.last[host] = monotonic()

    async def page(self, url):
        await self.check_access(url)
        html = await self.fetch(url)
        parser = CatalogPage()
        try:
            parser.feed(html)
            parser.close()
        except (ValueError, AssertionError):
            raise SourceError("网页结构异常") from None
        if parser.password or re.search("登录|验证码|访问受限|安全验证|captcha|sign in", parser.title, re.I):
            raise StopCrawl("页面要求登录或验证，已停止")
        return parser


class DetailParser(JsonLdSource):
    async def documents(self, reader, url):
        return (await reader.page(url)).product_documents()


async def crawl(client, platform, terms):
    site = SITES[platform]
    details = DetailParser(site.platform, site.search_template, site.detail_hosts)
    reader = PublicReader(client)
    visited, links, records, warnings = set(), {}, [], []
    pages = 0
    try:
        async with asyncio.timeout(55):
            for term in terms[:2]:
                url = site.search_url(term)
                base = urlsplit(url)
                while url and url not in visited and pages < 3 and len(links) < 8:
                    visited.add(url)
                    page = await reader.page(url)
                    pages += 1
                    for href in page.products():
                        if pair := canonical(platform, url, href):
                            links[pair[0]] = pair[1]
                            if len(links) >= 8:
                                break
                    if not page.next_url:
                        break
                    next_url = urlsplit(urljoin(url, page.next_url))
                    if (next_url.scheme, next_url.netloc, next_url.path) != (base.scheme, base.netloc, base.path):
                        break
                    url = next_url._replace(fragment="").geturl()
            if not links:
                warnings.append("静态搜索页未发现商品链接，可能无结果或依赖 JavaScript 渲染")
            for key, url in links.items():
                try:
                    sample = await details.detail(reader, url)
                    signal = re.search(r"(?:已售|已成交|月销|累计销量|销量)\s*[:：]?\s*[\d,.]+[万千+]*\s*(?:件|单|笔)?",
                                       sample.description_reference)
                    sales = SalesEvidence(displayed_text=signal[0].strip()[:120]) if signal else None
                    records.append(sample.model_copy(update={"listing_id": key, "source_kind": "public_page",
                                                             "sales": sales}))
                except StopCrawl:
                    raise
                except (SourceError, ValueError) as exc:
                    warnings.append(str(exc) if isinstance(exc, SourceError) else "详情字段无效")
    except TimeoutError:
        warnings.append("本轮抓取达到 55 秒时限")
    except SourceError as exc:
        warnings.append(str(exc))
    except ValueError:
        warnings.append("搜索页链接无效")
    status = "crawled" if records and not warnings else "partial" if records else "not_read"
    return records, {"platform": platform, "status": status, "sample_count": len(records),
                     "pages": pages, "links": len(links), "requests": reader.requests,
                     "issues": list(dict.fromkeys(warnings))[:4]}
