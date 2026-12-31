import asyncio
import json
import logging
import math
import os

from psycopg import sql
from .alias_learning import AliasResolver
from .repository import KNOWLEDGE_ROWS, MARKET_ROWS
from .sources import SourceError, read_limited, safe_url


LOG = logging.getLogger(__name__)
# A local CPU may need to finish one document per HTTP timeout.
INDEX_BATCH = max(1, min(24, int(os.getenv("FISHHELPER_INDEX_BATCH", "24"))))

class EmbeddingClient:
    def __init__(self, http, endpoint, model, dimensions, token=None):
        if not safe_url(endpoint, local=True):
            raise ValueError("向量服务地址须为 HTTPS 或本地 HTTP")
        if not model or not 1 <= dimensions <= 2000:
            raise ValueError("向量模型和维数配置无效")
        self.http = http
        self.endpoint = endpoint
        self.model = model
        self.dimensions = dimensions
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}

    async def embed(self, texts):
        payload, _ = await read_limited(self.http, "POST", self.endpoint, headers=self.headers,
                                        json={"model": self.model, "input": texts})
        try:
            body = json.loads(payload)
            if body.get("model") != self.model:
                raise ValueError
            records = sorted(body["data"], key=lambda item: item["index"])
            if [item["index"] for item in records] != list(range(len(texts))):
                raise ValueError
            vectors = [[float(value) for value in item["embedding"]] for item in records]
            for vector in vectors:
                if len(vector) != self.dimensions or not all(math.isfinite(v) for v in vector):
                    raise ValueError
                magnitude = math.hypot(*vector)
                if not math.isfinite(magnitude) or magnitude <= 0:
                    raise ValueError
                vector[:] = [component / magnitude for component in vector]
            return vectors
        except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
            raise SourceError("向量服务返回的模型、维数或数据格式不符合配置") from None


def reciprocal_rank(keyword_ids, semantic_ids):
    scores = {}
    for ranking in (keyword_ids, semantic_ids):
        for position, item_id in enumerate(dict.fromkeys(ranking), 1):
            scores[item_id] = scores.get(item_id, 0) + 1 / (60 + position)
    return sorted(scores, key=scores.get, reverse=True)


class SemanticSearch:
    def __init__(self, repository, provider=None, *, model=None):
        self.repo = repository
        self.provider = provider
        self.pgvector_schema = None
        self.aliases = AliasResolver(repository, provider, model)

    async def initialize(self):
        if self.provider is None:
            return
        async with self.repo.pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace WHERE e.extname='vector'",
            )
            row = await cursor.fetchone()
            self.pgvector_schema = row[0] if row else None

    @property
    def engine(self):
        if self.provider is None:
            return "keyword"
        return "pgvector" if self.pgvector_schema else "postgres_exact"

    async def pending(self, kind):
        if kind == "market":
            rows = f"""SELECT id AS item_id, concat_ws(' ', document->>'title', document->>'description_reference',
                        document->>'tags', document->>'specs', document->>'attributes', document->>'brand') AS content FROM ({MARKET_ROWS}) AS source"""
        else:
            rows = f"""SELECT item_id, concat_ws(' ', title, section, guidance, example_notes) AS content
                        FROM ({KNOWLEDGE_ROWS}) AS source"""
        async with self.repo.pool.connection() as conn:
            cursor = await conn.execute(
                f"""SELECT item_id, content FROM ({rows}) AS item WHERE NOT EXISTS (
                    SELECT 1 FROM fishhelper.embeddings e WHERE e.item_id=item.item_id AND e.kind=%s
                    AND e.model=%s AND e.dimensions=%s) ORDER BY item_id LIMIT %s""",
                (kind, self.provider.model, self.provider.dimensions, INDEX_BATCH),
            )
            return await cursor.fetchall()

    async def index_batch(self):
        count = 0
        for kind in ("knowledge", "market"):
            pending = await self.pending(kind)
            if not pending:
                continue
            vectors = await self.provider.embed([content[:4000] for _, content in pending])
            async with self.repo.pool.connection() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cursor:
                        await cursor.executemany(
                            "INSERT INTO fishhelper.embeddings VALUES (%s,%s,%s,%s,%s::real[]) ON CONFLICT DO NOTHING",
                            [(kind, item_id, self.provider.model, self.provider.dimensions, vector)
                             for (item_id, _), vector in zip(pending, vectors, strict=True)],
                        )
            count += len(pending)
        return count

    async def index_forever(self):
        while True:
            delay = 5
            try:
                if await self.index_batch() >= INDEX_BATCH:
                    delay = 1
            except SourceError:
                LOG.warning("向量服务暂不可用，索引稍后重试。")
                delay = 30
            except Exception as exc:
                LOG.warning("向量索引暂不可用 (%s)", type(exc).__name__)
                delay = 30
            await asyncio.sleep(delay)

    async def semantic_ids(self, kind, query, *, platform=None, limit=12, min_similarity=None):
        if not self.provider or not query:
            return []
        if kind == "market":
            rows = sql.SQL(f"SELECT id AS item_id FROM ({MARKET_ROWS}) s WHERE (%s::text IS NULL OR platform=%s)")
            row_args = [platform, platform]
        else:
            rows = sql.SQL(f"SELECT item_id FROM ({KNOWLEDGE_ROWS}) s")
            row_args = []
        async with self.repo.pool.connection() as conn:
            enough = await conn.execute(
                sql.SQL("""SELECT 1 FROM fishhelper.embeddings e JOIN ({rows}) a USING (item_id)
                           WHERE e.kind=%s AND e.model=%s AND e.dimensions=%s LIMIT 1""").format(rows=rows),
                (*row_args, kind, self.provider.model, self.provider.dimensions),
            )
            if not await enough.fetchone():
                return []
        try:
            [vector] = await self.provider.embed([query])
        except SourceError:
            return []
        if self.pgvector_schema:
            schema = sql.Identifier(self.pgvector_schema)
            distance = sql.SQL("e.embedding::{s}.vector OPERATOR({s}.<=>) (%s::real[]::{s}.vector)").format(s=schema)
        else:
            # Both arrays are stored with unit norm, so 1 - dot product is cosine distance.
            distance = sql.SQL("1 - (SELECT sum(a::double precision * b) FROM unnest(e.embedding, %s::real[]) AS p(a,b))")
        async with self.repo.pool.connection() as conn:
            cursor = await conn.execute(
                sql.SQL("""SELECT e.item_id, {distance} AS distance
                           FROM fishhelper.embeddings e JOIN ({rows}) a USING (item_id)
                           WHERE e.kind=%s AND e.model=%s AND e.dimensions=%s
                           ORDER BY distance, e.item_id LIMIT %s""").format(rows=rows, distance=distance),
                (vector, *row_args, kind, self.provider.model, self.provider.dimensions, limit),
            )
            return [key for key, dist in await cursor.fetchall()
                    if min_similarity is None or 1 - dist >= min_similarity]

    async def listings(self, query, offset=0, *, limit=20, platform=None, hints=(), expand=False, plan=None):
        if not query.strip():
            return {"items": [], "total": 0}
        plan = plan or await self.aliases.plan(query, hints=hints, expand=expand)
        vectors = []
        try:
            async with asyncio.timeout(8):
                # With no named product, a distant neighbour is not a useful recommendation.
                vectors = await self.semantic_ids("market", plan.semantic_text, platform=platform, limit=48,
                                                  min_similarity=0.53 if not plan.required else None)
        except (SourceError, TimeoutError):
            LOG.warning("商品语义检索超时或不可用，保留关键词和别称匹配")
        result = await self.repo.products(query, offset, limit, plan=plan, vectors=vectors, platform=platform)
        return {**result, **plan.search_info()}

    async def market(self, terms, platform, *, limit=8, hints=(), plan=None):
        if not terms:
            return []
        matches = await self.listings(" ".join(terms), platform=platform, hints=hints, limit=limit, plan=plan)
        return [item["sample_id"] for item in matches["items"]]

    async def knowledge(self, query):
        keyword = await self.repo.search_knowledge(query)
        semantic = await self.semantic_ids("knowledge", query)
        if not semantic:
            return [{key: value for key, value in row.items() if key != "item_id"} for row in keyword]
        extra = await self.repo.knowledge_by_ids(semantic)
        rows = {row["item_id"]: row for row in [*keyword, *extra]}
        ranked = reciprocal_rank([row["item_id"] for row in keyword], semantic)
        return [{key: value for key, value in rows[item_id].items() if key != "item_id"}
                for item_id in ranked[:12] if item_id in rows]
