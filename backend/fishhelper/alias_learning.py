"""Bounded category expansion. Model suggestions never become product facts."""
import asyncio
import logging
import math
import re
import time
from collections import OrderedDict
from dataclasses import replace

from pydantic import Field

from .contracts import Contract, ShortText
from .deepseek import ModelOutputInvalid, ModelUnavailable, as_json, parse_output
from .product_query import CATEGORIES, FEATURES, is_scene_term, product_name, product_query, scene_words
from .sources import SourceError

LOG = logging.getLogger(__name__)
TEMPORARY_MIN = 0.68
LEARN_MIN = 0.72
PURPOSE_MIN = 0.65
ALIAS_INSTRUCTIONS = (
    "aliases 最多4个，仅列出与 category 指同种商品的常用别称或同义词。"
    "不要品牌、型号、规格、风格、场景、上位类别、细分类别、配件或搭配品。没有把握返回 []。"
)


class NameIdeas(Contract):
    category: str = Field(default="", max_length=40)
    purpose_category: str = Field(default="", max_length=40)
    qualifiers: list[ShortText] = Field(default_factory=list, max_length=8)
    aliases: list[ShortText] = Field(default_factory=list, max_length=4)


def _clean(name):
    return " ".join(name.casefold().split())


def _valid(name):
    return (2 <= len(name) <= 24 and re.fullmatch(r"[a-z\u3400-\u9fff]+(?:[ -][a-z\u3400-\u9fff]+)*", name)
            and not is_scene_term(name)
            and not any(name in group for group in FEATURES)
            and name not in {"商品", "产品", "东西", "用品", "物品", "配件", "其他", "未知", "未指定"}
            and not re.search(r"原装|同款|专用|适用|通用|赠品|配件|套装|正品|包邮|维修", name))


def candidates(category, names):
    """Never turn a shorter substring (e.g. a consumable) into an alternative."""
    return list(dict.fromkeys(
        n for value in names if (n := _clean(value)) and _valid(n)
        and n not in category and category not in n
        and not any(n in group for group in CATEGORIES)
    ))[:4]


class AliasResolver:
    def __init__(self, repo, provider, model):
        self.repo, self.provider, self.model = repo, provider, model
        self._cache = OrderedDict()
        self._locks = [asyncio.Lock() for _ in range(16)]

    @property
    def has_bge(self):
        # These cutoffs are for BGE-M3 dense vectors, not lexical hashes or arbitrary models.
        return self.provider is not None and self.provider.model.casefold().split("/")[-1] == "bge-m3"

    async def _suggest(self, text):
        # Cache only proposals. The database evidence is checked again even within the TTL.
        async with self._locks[hash(text) % len(self._locks)]:
            cached = self._cache.get(text)
            if cached and cached[0] > time.monotonic():
                return cached[1]
            try:
                async with asyncio.timeout(7):
                    message = await self.model.complete([
                        {"role": "system", "content": (
                            '你是商品检索助手。只返回 JSON {"category":"","aliases":[],"purpose_category":"","qualifiers":[]}。'
                            '从关键词原文中逐字提取最短、完整的商品名称作为 category，排除品牌、尺寸、型号、场景和颜色。'
                            'qualifiers 只能放具体品牌、型号、尺寸、颜色、材质，逐个照原文填写。排除场景和用途。'
                            '仅当整句只描述用途、没有商品名及具体限定且能明确判断品类时，category 填空，'
                            'purpose_category 填最可能的商品名称，aliases 填该商品别称。其他情况 purpose_category 为空。'
                            '只有属性、品牌、写作要求或指令时两个品类字段都填空。' + ALIAS_INSTRUCTIONS)},
                        {"role": "user", "content": as_json({"keywords": text})},
                    ])
                    ideas = parse_output(message, NameIdeas)
            except (TimeoutError, ModelOutputInvalid, ModelUnavailable):
                ideas = None
            self._cache[text] = (time.monotonic() + (600 if ideas else 30), ideas)
            self._cache.move_to_end(text)
            if len(self._cache) > 128:
                self._cache.popitem(last=False)
            return ideas

    async def _verify(self, category, names, *, purpose=""):
        evidence = await self.repo.alias_evidence(category, names)
        found = [name for name in names if name in evidence]
        if not found:
            return [], []
        async with asyncio.timeout(8):
            base, *vectors = await self.provider.embed([purpose or category, *found])
        accepted, learned, rows = [], [], []
        for name, vector in zip(found, vectors, strict=True):
            similarity = min(math.sumprod(base, vector), 1.0)
            if similarity < (PURPOSE_MIN if purpose else TEMPORARY_MIN):
                continue
            accepted.append((similarity, name))
            ids, both = evidence[name]
            if not purpose and both >= 2 and similarity >= LEARN_MIN:
                rows.append((*sorted((category, name)), *ids, self.provider.model, similarity))
                learned.append(name)
        if rows:
            await self.repo.save_aliases(rows)
        return [name for _, name in sorted(accepted, reverse=True)], learned

    async def _purpose(self, text, ideas, base):
        name = _clean(ideas.purpose_category)
        if (not _valid(name) or ideas.qualifiers or len(text) < 6 or re.search(r"[a-z0-9]", text)
                or not re.search(r"用来|用的|用于|想要?|需要|怎么办|怎么解决|适合|拿来|帮我找", text)
                or any(word in text for group in FEATURES for word in group)):
            return base
        try:
            names, _ = await self._verify(name, [name, *candidates(name, ideas.aliases)], purpose=text)
        except (SourceError, TimeoutError):
            return replace(base, notice="用途核验暂不可用，已使用原词检索。")
        if not names:
            return base
        # Purpose is a hypothesis about this search only. Never store it as an equivalence.
        plan = product_query(names[0], category=names[0], aliases=names[1:], hints=scene_words(text))
        return replace(plan, inferred=True, semantic_text=text)

    async def plan(self, text, *, hints=(), qualifiers=(), category="", suggestions=(), expand=False):
        base = product_query(text, qualifiers=qualifiers, hints=hints)
        if base.categories or not text.strip():
            return base
        text = _clean(text)
        category = _clean(category)
        pairs = await self.repo.known_aliases(text)
        known = {}
        for a, b in pairs:
            for name, other in ((a, b), (b, a)):
                if re.search(product_name(name), text):
                    known.setdefault(name, []).append(other)
        cached = self._cache.get(text)
        if not category and known and not (expand and cached and cached[0] > time.monotonic() and cached[1]):
            category = max(known, key=len)
        # Knowledge search calls the model only on explicit submission. Research and
        # writing pass proposals from their existing intent step, never a second call.
        if (expand and not category and self.model and self.has_bge
                and re.search(r"[a-z\u3400-\u9fff]{2}", text)
                and not re.search(r"@|://|\d{7}|[a-z0-9_-]{24}", text)):
            ideas = await self._suggest(text)
            if ideas is None:
                return replace(base, notice="智能扩词暂不可用，已使用本地检索。")
            category, suggestions = _clean(ideas.category), ideas.aliases
            if not category and ideas.purpose_category and not qualifiers:
                return await self._purpose(text, ideas, base)
            qualifiers = [*qualifiers, *(q for q in ideas.qualifiers if q.casefold() in text
                                        and q.casefold() not in category and not is_scene_term(q)
                                        and not re.search(r"(?:使用|用的?|的)$", q))]
        if not _valid(category) or not re.search(product_name(category), text):
            return base
        learned = known.get(category, [])[:6]
        proposed = candidates(category, [n for n in suggestions if _clean(n) not in learned])
        accepted, notice = [], ""
        if proposed and self.has_bge:
            try:
                accepted, new = await self._verify(category, proposed)
                learned = [*learned, *new]
            except (SourceError, TimeoutError):
                LOG.warning("别称向量核验不可用，保留原词和已验证别称")
                notice = "向量核验暂不可用，保留原词和已学别称。"
        aliases = list(dict.fromkeys([*learned, *accepted]))
        return product_query(text, hints=hints, qualifiers=qualifiers, category=category,
                             aliases=aliases, learned=learned, notice=notice)
