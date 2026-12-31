import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import ValidationError

from .contracts import ListingDetail, Platform, Sample


DETAIL_LIMIT = 4
MAX_SOURCE_BYTES = 2_000_000
PLATFORM_DOMAINS = {"xianyu": ("goofish.com", "xianyu.com", "2.taobao.com"), "1688": ("1688.com",)}


class SourceError(Exception):
    pass


def safe_url(value: str, hosts: tuple[str, ...] | None = None, *, local=False) -> bool:
    try:
        url = urlsplit(value)
        host = url.hostname
        secure_scheme = url.scheme == "https" or (local and url.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"})
        return bool(secure_scheme and host and not url.username and not url.password and not url.fragment
                    and (hosts is None or host in hosts))
    except ValueError:
        return False


def platform_url(url: str, platform: Platform) -> bool:
    if not safe_url(url):
        return False
    host = urlsplit(url).hostname
    return any(host == domain or host.endswith(f".{domain}") for domain in PLATFORM_DOMAINS[platform])


async def read_limited(client, method, url, *, max_bytes=MAX_SOURCE_BYTES, **kwargs):
    try:
        async with client.stream(method, url, follow_redirects=False, **kwargs) as response:
            if not response.is_success:
                raise SourceError(f"HTTP {response.status_code}")
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65_536):
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise SourceError("响应超出体积限额")
            return bytes(data), response.headers.get("Content-Type", "")
    except httpx.HTTPError:
        raise SourceError("数据源连接失败") from None


def snapshot(platform: Platform, detail: ListingDetail) -> Sample:
    url = str(detail.source_url)
    if not platform_url(url, platform):
        raise SourceError("商品链接不属于该平台")
    content = detail.model_dump(mode="json")
    snapshot_id = uuid5(NAMESPACE_URL, f"{platform}:{json.dumps(content, sort_keys=True, ensure_ascii=False)}")
    return Sample(
        **detail.model_dump(exclude={"source_url"}), sample_id=f"{platform}:{snapshot_id}",
        source_ref=url, source_kind="authorized_connector", platform=platform,
        image_reference_notes=[],
    )


def search_ids(data):
    ids = data.get("listing_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or any(not isinstance(item, str) or not 0 < len(item) <= 120 for item in ids):
        raise SourceError("搜索结果字段 listing_ids 无效")
    return list(dict.fromkeys(ids))


@dataclass(frozen=True)
class GatewaySource:
    platform: Platform
    base_url: str
    token: str | None

    def __post_init__(self):
        if not safe_url(self.base_url, local=True) or urlsplit(self.base_url).query:
            raise ValueError(f"{self.platform} 网关地址须为 HTTPS 或本地 HTTP 基础地址")

    async def request(self, client, action, body):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        data, _ = await read_limited(client, "POST", f"{self.base_url.rstrip('/')}/{action}",
                                     headers=headers, json={"platform": self.platform, **body})
        try:
            return json.loads(data)
        except (UnicodeError, ValueError):
            raise SourceError("网关返回的不是有效 JSON") from None

    async def search(self, client, terms, scope=None):
        body = {"terms": terms, "limit": DETAIL_LIMIT}
        if scope and any(scope.values()):
            body["research_scope"] = scope
        return search_ids(await self.request(client, "search", body)), "ok"

    async def detail(self, client, listing_id, scope=None):
        body = {"listing_id": listing_id}
        if scope and any(scope.values()):
            body["research_scope"] = scope
        payload = await self.request(client, "detail", body)
        try:
            item = ListingDetail.model_validate(payload.get("listing") if isinstance(payload, dict) else None)
        except ValidationError:
            raise SourceError("网关返回的商品字段无效") from None
        if item.listing_id != listing_id:
            raise SourceError("详情 ID 与搜索结果不一致")
        return snapshot(self.platform, item)


class JsonLdParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.current = None
        self.documents = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self.current = []

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.current is not None:
            try:
                self.documents.append(json.loads("".join(self.current)))
            except (ValueError, RecursionError):
                pass
            self.current = None


def typed_nodes(document, node_type):
    pending = [document]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(reversed(node))
        elif isinstance(node, dict):
            types = node.get("@type")
            if types == node_type or isinstance(types, list) and node_type in types:
                yield node
            if "@graph" in node:
                pending.append(node["@graph"])


@dataclass(frozen=True)
class JsonLdSource:
    platform: Platform
    search_template: str
    detail_hosts: tuple[str, ...]

    def __post_init__(self):
        if self.search_template.count("{query}") != 1 or not safe_url(self.search_template.replace("{query}", "test")):
            raise ValueError(f"{self.platform} 搜索页须为带有一个 {{query}} 的 HTTPS 地址")
        search_host = urlsplit(self.search_template).hostname
        if not self.detail_hosts or not any(platform_url(f"https://{host}/", self.platform) for host in self.detail_hosts):
            raise ValueError(f"{self.platform} 须配置获准访问的平台详情主机")
        if not platform_url(f"https://{search_host}/", self.platform):
            raise ValueError(f"{self.platform} 搜索主机须属于该平台")

    @property
    def search_encoding(self):
        # 1688's offer search reads GBK. GB18030 shares its Chinese byte pairs
        # and can also encode characters outside the legacy repertoire.
        url = urlsplit(self.search_template)
        if url.hostname == "s.1688.com" and url.path == "/selloffer/offer_search.htm":
            return "gb18030"
        return "utf-8"

    def search_url(self, term: str) -> str:
        keyword = quote(term.strip(), safe="", encoding=self.search_encoding)
        return self.search_template.replace("{query}", keyword)

    async def documents(self, client, url):
        data, _ = await read_limited(client, "GET", url)
        parser = JsonLdParser()
        parser.feed(data.decode("utf-8", errors="replace"))
        return parser.documents

    async def search(self, client, terms, scope=None):
        results = []
        available = 0
        attempted = terms[:2]
        for term in attempted:
            url = self.search_url(term)
            try:
                documents = await self.documents(client, url)
            except SourceError:
                continue
            item_lists = [node["itemListElement"] for document in documents for node in typed_nodes(document, "ItemList")
                          if isinstance(node.get("itemListElement"), list)]
            if item_lists:
                available += 1
            for items in item_lists:
                for item in items:
                    item = item.get("item", item.get("url")) if isinstance(item, dict) else item
                    if isinstance(item, dict):
                        item = item.get("url")
                    if isinstance(item, str):
                        target = urljoin(url, item)
                        if safe_url(target, self.detail_hosts) and platform_url(target, self.platform):
                            results.append(target)
        if available == 0:
            raise SourceError("搜索页暂不可用或未提供结构化数据")
        return list(dict.fromkeys(results)), "ok" if available == len(attempted) else "partial"

    async def detail(self, client, url, scope=None):
        if not safe_url(url, self.detail_hosts) or not platform_url(url, self.platform):
            raise SourceError("详情页主机超出配置范围")
        documents = await self.documents(client, url)
        product = next((node for document in documents for node in typed_nodes(document, "Product")), None)
        if not product or not isinstance(product.get("name"), str):
            raise SourceError("详情页未提供结构化 Product 数据")
        offer = product.get("offers")
        if isinstance(offer, list):
            offer = next((o for o in offer if isinstance(o, dict) and o.get("priceCurrency") == "CNY"), None)
        price = offer.get("price") if isinstance(offer, dict) and offer.get("priceCurrency") == "CNY" else None
        if price is not None and not re.fullmatch(r"\d{1,6}(?:\.\d{1,2})?", str(price)):
            price = None
        keywords = product.get("keywords", [])
        if isinstance(keywords, str):
            keywords = re.split(r"[,，、;；]", keywords)
        tags = [v.strip()[:120] for v in keywords if isinstance(v, str) and v.strip()][:15] if isinstance(keywords, list) else []
        images = product.get("image", [])
        if isinstance(images, (str, dict)):
            images = [images]
        if isinstance(images, list):
            images = [i.get("url") or i.get("contentUrl") if isinstance(i, dict) else i for i in images]
        description = product.get("description")
        brand = product.get("brand")
        if isinstance(brand, dict):
            brand = brand.get("name")
        brand = brand.strip()[:120] if isinstance(brand, str) and brand.strip() else None
        description = description if isinstance(description, str) and description.strip() else "页面未提供商品描述"
        specs = {}
        for key, label in (("material", "材质"), ("color", "颜色"), ("size", "尺寸"), ("sku", "SKU"),
                           ("model", "型号"), ("pattern", "图案")):
            value = product.get(key)
            if isinstance(value, str) and value.strip():
                specs[label] = value.strip()[:120]
        properties = product.get("additionalProperty")
        if isinstance(properties, list):
            for item in properties[:25-len(specs)]:
                if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("value"), (str, int, float)):
                    specs[item["name"][:120]] = str(item["value"])[:120]
        try:
            detail = ListingDetail(
                listing_id=str(uuid5(NAMESPACE_URL, url)), source_url=url, observed_at=datetime.now(timezone.utc),
                title=product["name"][:120], description_reference=description[:20000], specs=specs, tags=tags,
                sample_price_yuan=price, brand=brand, image_reference_urls=[urljoin(url, image) for image in images[:10]
                    if isinstance(image, str) and safe_url(urljoin(url, image))] if isinstance(images, list) else [],
            )
        except ValidationError:
            raise SourceError("详情页商品字段格式无效") from None
        return snapshot(self.platform, detail)


async def collect(source, client, terms, scope=None):
    try:
        ids, status = await source.search(client, terms, scope)
    except SourceError:
        return [], "unavailable"
    results = await asyncio.gather(*(source.detail(client, item, scope) for item in ids[:DETAIL_LIMIT]), return_exceptions=True)
    for item in results:
        if isinstance(item, BaseException) and not isinstance(item, SourceError):
            raise item
    samples = [item for item in results if isinstance(item, Sample)]
    return samples, "partial" if len(samples) != len(results) else status
