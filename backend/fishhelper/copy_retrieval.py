"""Collect traceable, current listing evidence and reviewed writing guidance for a draft."""
import asyncio
import logging
import re

from .repository import MARKET_ROWS
from .semantic import reciprocal_rank
from .product_query import is_scene_term, product_query


LOG = logging.getLogger(__name__)
# Only the transferable sections of the reviewed guides. Their examples describe other products.
GENERAL_SECTIONS = {
    "标题与使用场景", "货源与库存", "发货与配送", "质量售后与无理由退货",
    "标题一致性", "卖点与赠品", "商品规格", "SKU与价格", "库存与物流", "售后与咨询",
}


async def _vector_ids(semantic, kind, text, *, platform=None):
    if not semantic or not semantic.provider:
        return []
    try:
        async with asyncio.timeout(8):
            return await semantic.semantic_ids(kind, text, platform=platform, limit=12)
    except Exception as exc:
        # Embeddings are optional. Keep the SQL evidence usable during provider outages.
        LOG.warning("文案检索已回退到关键词 (%s)", type(exc).__name__)
        return []


async def _current_products(repo, ids):
    """Revalidate selected or vector-recalled IDs against the latest live snapshot."""
    if not ids:
        return []
    async with repo.pool.connection() as conn:
        cursor = await conn.execute(f"""
            SELECT s.document, (SELECT jsonb_object_agg(field_name, evidence)
                                FROM fishhelper.product_findings WHERE snapshot_id=s.id)
            FROM ({MARKET_ROWS}) s
            WHERE s.id=ANY(%s) AND s.document->>'source_kind'<>'synthetic_fixture'
            """, (ids,))
        products = []
        for document, facts in await cursor.fetchall():
            document["findings"] = facts or document.get("findings", {})
            products.append(document)
        await repo.attach_galleries(conn, products)
    return products


async def _products(repo, semantic, terms, scenes, suggestions):
    if not terms:
        return [], False, {}
    hints = [*scenes, *(term for term in terms[1:] if is_scene_term(term))]
    qualifiers = [term for term in terms[1:] if not is_scene_term(term)]
    resolver = getattr(semantic, "aliases", None)
    if resolver:
        plan = await resolver.plan(terms[0], qualifiers=qualifiers, hints=hints,
                                   category=terms[0], suggestions=suggestions)
    else:
        plan = product_query(terms[0], qualifiers=qualifiers, hints=hints)
    # A writing request must identify a product, even if a pure scenario can be searched.
    if not plan.required:
        return [], False, plan.search_info()
    hits, xianyu, wholesale = await asyncio.gather(
        repo.products(plan.semantic_text, limit=16, plan=plan),
        _vector_ids(semantic, "market", plan.semantic_text, platform="xianyu"),
        _vector_ids(semantic, "market", plan.semantic_text, platform="1688"),
    )
    vectors = reciprocal_rank(xianyu, wholesale)
    lexical = {item["sample_id"]: item for item in hits["items"]}
    extra = await _current_products(repo, [key for key in vectors if key not in lexical])
    candidates = {**lexical, **{item["sample_id"]: item for item in extra}}
    ranked = reciprocal_rank(list(lexical), vectors)
    relevant = []
    for key in ranked:
        if key not in candidates:
            continue
        product = candidates[key]
        score = plan.score(product)
        if score is not None:
            title_hit = bool(re.search(plan.required[0], product["title"].casefold()))
            relevant.append((key, title_hit, score))
    # Preserve the fused order for ties, while rewarding evidence of the requested scene.
    relevant.sort(key=lambda row: (row[1], row[2]), reverse=True)
    selected = [key for key, _, _ in relevant[:4]]
    return [{k: v for k, v in candidates[key].items() if k not in ("task_id", "retrieval_signals")}
            for key in selected], bool(set(selected).intersection(vectors)), plan.search_info()


async def _references(repo, semantic, terms):
    query = " ".join([*terms, "文案标题 使用场景 库存 发货 售后"])
    reviewed, vectors = await asyncio.gather(repo.search_knowledge(""), _vector_ids(semantic, "knowledge", query))
    entries = {item["item_id"]: item for item in reviewed}
    missing = [key for key in vectors if key not in entries]
    if missing:
        entries.update({item["item_id"]: item for item in await repo.knowledge_by_ids(missing)})
    ranked = reciprocal_rank([item["item_id"] for item in reviewed], vectors)
    references = []
    for key in ranked:
        item = entries.get(key)
        if not item or item["review_status"] != "structure_reviewed" or item["section"] not in GENERAL_SECTIONS:
            continue
        # Knowledge keys are <document_id>:<version>:<position>.
        reference = {name: item[name] for name in ("item_id", "section", "guidance", "source_ref", "version")}
        reference["document_id"] = key.rsplit(":", 2)[0]
        references.append(reference)
        if len(references) == 4:
            break
    return references, any(item["item_id"] in vectors for item in references)


async def retrieve_copy_context(repo, semantic, terms: list[str], *, sample_id: str | None = None, scenes=(),
                                suggestions=()) -> dict:
    """The first term is the product category. A pinned product overrides free-text retrieval."""
    terms = list(dict.fromkeys(term.strip() for term in terms if term.strip()))
    info = {}
    if sample_id is not None:
        products = await _current_products(repo, [sample_id])
        if not products:
            raise ValueError("所选商品已更新或不存在，请重新搜索并选择。")
        product_vectors = False
        references, guide_vectors = await _references(repo, semantic, terms)
    else:
        (products, product_vectors, info), (references, guide_vectors) = await asyncio.gather(
            _products(repo, semantic, terms, scenes, suggestions), _references(repo, semantic, [*terms, *scenes]))
    return {"products": products, "references": references, "vector_used": product_vectors or guide_vectors,
            "search_info": info}
