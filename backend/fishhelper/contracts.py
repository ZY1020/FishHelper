from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, model_validator


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Money = Annotated[Decimal, Field(ge=0, le=1_000_000, decimal_places=2)]
Platform = Literal["xianyu", "1688"]
SourceMode = Literal["demo", "live"]
ResearchField = Literal["brand", "sales", "specs", "copy", "images", "keywords", "price"]
AttributeName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40, pattern=r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff /（）()·%-]*$")]
AttributeValue = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Attributes = Annotated[dict[AttributeName, AttributeValue], Field(max_length=60)]
ListingText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartResearch(Contract):
    query: Query
    request_id: UUID
    source_mode: SourceMode | None = None
    browser_platforms: list[Platform] = Field(default_factory=list, max_length=2)
    crawl_platforms: list[Platform] = Field(default_factory=list, max_length=2)
    render_search: bool = False

    @model_validator(mode="after")
    def check_browser(self):
        if self.render_search and not self.crawl_platforms:
            raise ValueError("浏览器搜索需要选择平台")
        if self.crawl_platforms and (self.source_mode != "live" or self.browser_platforms):
            raise ValueError("公开网页爬虫须单独用于正式任务")
        if self.browser_platforms and self.source_mode != "live":
            raise ValueError("浏览器采集仅用于正式任务")
        return self


class SavedListing(Contract):
    platform: Platform
    source_url: HttpUrl | None = None
    title: ShortText
    description_reference: ListingText
    image_reference_urls: list[HttpUrl] = Field(default_factory=list, max_length=10)
    sample_price_yuan: Money | None = None
    attributes: Attributes = Field(default_factory=dict)


class Clarification(Contract):
    interrupt_id: ShortText
    answer: Query


class IntentBrief(Contract):
    category: ShortText
    search_terms: list[ShortText] = Field(min_length=1, max_length=8)
    aliases: list[ShortText] = Field(default_factory=list, max_length=4)
    qualifiers: list[ShortText] = Field(default_factory=list, max_length=8)
    exclusions: list[ShortText] = Field(default_factory=list, max_length=8)
    preferences: list[ShortText] = Field(default_factory=list, max_length=8)
    required_locations: list[Literal["桌边", "桌面", "床边", "床底", "门后", "衣柜"]] = Field(default_factory=list)
    sale_price_min: Money | None = None
    sale_price_max: Money | None = None
    gross_margin_min: Annotated[Decimal, Field(ge=0, le=1)] | None = None
    requires_no_drill: bool = False
    purchase_quantity: Annotated[int, Field(ge=1, le=100_000)] | None = None
    fulfillment_cost_yuan: Money | None = None
    clarification_question: ShortText | None = None
    goal: Literal["sourcing", "market_research"] = "sourcing"
    platforms: list[Platform] = Field(default_factory=list, max_length=2)
    requested_fields: list[ResearchField] = Field(default_factory=list, max_length=7)
    extra_fields: list[AttributeName] = Field(default_factory=list, max_length=16)
    lookback_months: Annotated[int, Field(ge=1, le=36)] | None = None
    lookback_days: Annotated[int, Field(ge=1, le=1095)] | None = None

    @model_validator(mode="before")
    @classmethod
    def split_requested_fields(cls, data):
        # Some models return business labels in the built-in field list.
        if not isinstance(data, dict):
            return data
        requested = data.get("requested_fields") or []
        extras = data.get("extra_fields") or []
        if not isinstance(requested, list) or not isinstance(extras, list):
            return data
        if not all(isinstance(name, str) for name in [*requested, *extras]):
            return data
        aliases = {"品牌": "brand", "销量": "sales", "规格": "specs", "文案": "copy",
                   "图片": "images", "关键词": "keywords", "价格": "price"}
        names = [aliases.get(name.strip(), name.strip()) for name in [*requested, *extras] if name.strip()]
        unique = dict.fromkeys(names)
        return {**data, "requested_fields": [k for k in unique if k in aliases.values()],
                "extra_fields": [k for k in unique if k not in aliases.values()]}

    @model_validator(mode="after")
    def check_price_range(self):
        if self.sale_price_min is not None and self.sale_price_max is not None:
            if self.sale_price_min > self.sale_price_max:
                raise ValueError("售价下限大于上限")
        if self.lookback_months is not None and self.lookback_days is not None:
            raise ValueError("调研时段只使用一种单位")
        return self


class SearchSamples(Contract):
    terms: list[ShortText] = Field(min_length=1, max_length=8)
    platform: Platform | None = None


class CandidateRanking(Contract):
    ranked_sample_ids: list[ShortText] = Field(max_length=20)


class ComparableSpecs(Contract):
    product_type: ShortText
    size_mm: tuple[int, int, int] | None = None
    clamp_range_mm: tuple[int, int] | None = None
    units_per_pack: Annotated[int, Field(ge=1, le=10_000)] | None = None

    @model_validator(mode="after")
    def check_dimensions(self):
        if self.size_mm and any(value < 1 or value > 100_000 for value in self.size_mm):
            raise ValueError("尺寸须使用正整数毫米")
        if self.clamp_range_mm:
            minimum, maximum = self.clamp_range_mm
            if not 0 <= minimum <= maximum <= 100_000 or maximum == 0:
                raise ValueError("夹口范围无效")
        return self


class Offer(Contract):
    min_order_packs: Annotated[int, Field(ge=1, le=100_000)] | None = None
    inbound_shipping_per_pack_yuan: Money | None = None


class ResearchWindow(Contract):
    start: date
    end: date


class SalesEvidence(Contract):
    displayed_text: ShortText | None = None
    window: ResearchWindow | None = None
    units: Annotated[int, Field(ge=0)] | None = None

    @model_validator(mode="after")
    def check_window(self):
        if self.window and (self.window.end < self.window.start or self.units is None):
            raise ValueError("带时间范围的销量须包含有效日期和件数")
        return self


class Finding(Contract):
    value: AttributeValue
    origin: Literal["attributes", "specs", "description", "title"]
    quote: AttributeValue


class Sample(Contract):
    sample_id: ShortText
    source_ref: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
    source_kind: Literal["synthetic_fixture", "authorized_connector", "user_provided", "browser", "public_page", "rendered_page", "prepared_page"]
    observed_at: datetime
    title: ShortText
    description_reference: ListingText
    attributes: Attributes = Field(default_factory=dict)
    findings: dict[AttributeName, Finding] = Field(default_factory=dict)
    tags: list[ShortText]
    specs: dict[str, str]
    image_reference_notes: list[ShortText]
    sample_price_yuan: Money | None = None
    cost_yuan: Money | None = None
    no_drill: bool | None = None
    platform: Platform = "xianyu"
    listing_id: ShortText | None = None
    comparable_specs: ComparableSpecs | None = None
    offer: Offer | None = None
    image_reference_urls: list[HttpUrl] = Field(default_factory=list, max_length=10)
    image_origin: Literal["detail_gallery"] | None = None
    brand: ShortText | None = None
    sales: SalesEvidence | None = None


class ListingDetail(Contract):
    listing_id: ShortText
    source_url: HttpUrl
    observed_at: AwareDatetime
    title: ShortText
    description_reference: ListingText
    attributes: Attributes = Field(default_factory=dict)
    tags: list[ShortText] = Field(default_factory=list, max_length=15)
    specs: dict[ShortText, ShortText] = Field(default_factory=dict, max_length=25)
    sample_price_yuan: Money | None = None
    no_drill: bool | None = None
    comparable_specs: ComparableSpecs | None = None
    offer: Offer | None = None
    image_reference_urls: list[HttpUrl] = Field(default_factory=list, max_length=10)
    image_origin: Literal["detail_gallery"] | None = None
    brand: ShortText | None = None
    sales: SalesEvidence | None = None


class BrowserBatch(Contract):
    listings: list[ListingDetail] = Field(max_length=10)
    page_listing_ids: list[ShortText] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def check_origins(self):
        if not set(self.page_listing_ids).issubset(item.listing_id for item in self.listings):
            raise ValueError("页面采集标记须对应本次提交的商品")
        return self


class BrowserReply(Contract):
    interrupt_id: ShortText
    answer: dict[Platform, BrowserBatch] = Field(min_length=1, max_length=2)


class GalleryRequest(Contract):
    sample_id: ShortText
    action: Literal["open", "gallery", "close"] = "gallery"


class WindowAction(Contract):
    interrupt_id: ShortText
    action: Literal["detect", "open", "collect", "gallery", "close"]
    platform: Platform | None = None
    page_id: UUID | None = None
    listing_id: str | None = Field(None, pattern=r"^[0-9]{1,32}$")

    @model_validator(mode="after")
    def check_target(self):
        if (self.action in {"open", "collect", "gallery"}) != (self.platform is not None):
            raise ValueError("请按操作选择平台")
        if (self.action == "gallery") != (self.listing_id is not None):
            raise ValueError("采集详情图片时请指定商品")
        if (self.action == "collect") != (self.page_id is not None):
            raise ValueError("采集时请指定任务窗口内的网页")
        return self


class SourceCoverage(Contract):
    platform: Platform
    status: Literal["demo", "ok", "partial", "unconfigured", "unavailable", "submitted", "skipped", "crawled", "not_read"]
    sample_count: int = 0
    pages: int = 0
    links: int = 0
    requests: int = 0
    rendered: bool = False
    issues: list[str] = Field(default_factory=list)


class SupplierMatch(Contract):
    sample: Sample
    match: Literal["same_spec", "needs_verification"]
    gaps: list[str] = Field(default_factory=list)
    estimated_total_cost_yuan: Decimal | None = None
    estimated_gross_margin: Decimal | None = None


class Candidate(Contract):
    sample: Sample
    status: Literal["matches", "needs_verification"]
    gaps: list[str]
    estimated_gross_margin: Decimal | None = None
    supplier_matches: list[SupplierMatch] = Field(default_factory=list)


class Report(Contract):
    task_id: UUID
    query: Query
    clarification: Query | None = None
    intent: IntentBrief
    candidates: list[Candidate]
    reviewed_sample_count: int
    excluded_sample_count: int
    source_scope: str
    search_tool_calls: int
    notes: list[str] = Field(default_factory=list)
    source_mode: SourceMode = "demo"
    source_coverage: list[SourceCoverage] = Field(default_factory=list)
    search_keywords: dict[Platform, list[ShortText]] = Field(default_factory=dict)
    research_window: ResearchWindow | None = None
    brand_sample_counts: dict[str, int] = Field(default_factory=dict)
    samples_with_period_sales: int = 0
    field_coverage: dict[str, int] = Field(default_factory=dict)


class KnowledgeSection(Contract):
    section: ShortText
    guidance: Query
    example_notes: Query
