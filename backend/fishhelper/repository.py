import json
from pathlib import Path
from uuid import UUID, uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .contracts import BrowserReply, Clarification, KnowledgeSection, Sample, SourceMode, StartResearch
from .product_query import product_name, product_query


PACKAGE = Path(__file__).parent
MARKET_ROWS = """
    SELECT DISTINCT ON (platform, listing_id) id, platform, listing_id, observed_at, document
    FROM fishhelper.listing_snapshots ORDER BY platform, listing_id, observed_at DESC, id DESC
"""
KNOWLEDGE_ROWS = """
    SELECT d.id || ':' || d.version || ':' || c.position AS item_id, d.id AS document_id,
           d.title, d.source_ref, d.version, d.review_status, c.position,
           c.section, c.guidance, c.example_notes
    FROM fishhelper.knowledge_chunks c JOIN fishhelper.knowledge_documents d
      ON (d.id, d.version)=(c.document_id, c.document_version)
    WHERE d.review_status='structure_reviewed' AND d.version=(
        SELECT max(v.version) FROM fishhelper.knowledge_documents v WHERE v.id=d.id)
"""
KNOWLEDGE_COLUMNS = "item_id, title, source_ref, version, review_status, section, guidance, example_notes"


class TaskNotFound(Exception):
    pass


class TaskConflict(Exception):
    pass


def report_samples(report):
    for item in report.get("candidates", []):
        yield item["sample"]
        for match in item.get("supplier_matches", []):
            yield match["sample"]


class Repository:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def initialize(self):
        fixtures = PACKAGE / "fixtures"
        samples = [item for filename in ("dorm-storage.json", "dorm-suppliers.json", "scarves.json")
                   for item in json.loads((fixtures / filename).read_text(encoding="utf-8"))]
        knowledge_versions = (
            (1, "闲鱼商品文案结构", "fishhelper://fixtures/listing-copy-example", "listing"),
            (2, "闲鱼吹风机商品文案结构", "fishhelper://fixtures/hair-dryer-copy-example", "hair-dryer"),
        )
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute((PACKAGE / "schema.sql").read_text(encoding="utf-8"))
                for item in samples:
                    sample = Sample.model_validate(item)
                    await conn.execute(
                        """INSERT INTO fishhelper.samples VALUES (%s, %s)
                           ON CONFLICT (id) DO UPDATE SET document=excluded.document
                           WHERE fishhelper.samples.document IS DISTINCT FROM excluded.document""",
                        (sample.sample_id, Jsonb(sample.model_dump(mode="json"))),
                    )
                for version, title, source_ref, stem in knowledge_versions:
                    raw = (fixtures / f"{stem}-example.txt").read_text(encoding="utf-8")
                    guide = json.loads((fixtures / f"{stem}-guide.json").read_text(encoding="utf-8"))
                    await conn.execute(
                        """INSERT INTO fishhelper.knowledge_documents
                           VALUES ('listing-copy-example', %s, %s, %s, %s, 'structure_reviewed')
                           ON CONFLICT DO NOTHING""", (version, title, source_ref, raw),
                    )
                    for position, item in enumerate(guide, start=1):
                        section = KnowledgeSection.model_validate(item)
                        await conn.execute(
                            """INSERT INTO fishhelper.knowledge_chunks VALUES
                               ('listing-copy-example', %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                            (version, position, section.section, section.guidance, section.example_notes),
                        )

    async def start(self, request: StartResearch):
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """INSERT INTO fishhelper.tasks (id, request_id, query, status, source_mode, browser_platforms,
                                                     crawl_platforms, render_search)
                       VALUES (%s, %s, %s, 'queued', %s, %s, %s, %s) ON CONFLICT (request_id) DO NOTHING RETURNING *""",
                    (uuid4(), request.request_id, request.query, request.source_mode, Jsonb(request.browser_platforms),
                     Jsonb(request.crawl_platforms), request.render_search),
                )
                task = await cursor.fetchone()
                if task is None:
                    await cursor.execute("SELECT * FROM fishhelper.tasks WHERE request_id=%s", (request.request_id,))
                    task = await cursor.fetchone()
                if (task["query"] != request.query or task["source_mode"] != request.source_mode
                        or task["render_search"] != request.render_search
                        or task["browser_platforms"] != request.browser_platforms or task["crawl_platforms"] != request.crawl_platforms):
                    raise TaskConflict("同一请求 ID 已用于其他需求")
                return task

    async def recent(self):
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("""SELECT id, query, status, created_at, report->>'source_mode' AS source_mode,
                                        jsonb_array_length(report->'candidates') AS result_count,
                                        report->'source_coverage' AS coverage,
                                        CASE WHEN render_search THEN '浏览器自动搜索'
                                             WHEN crawl_platforms <> '[]' THEN '公开网页爬虫'
                                             WHEN browser_platforms <> '[]' THEN '半自动采集'
                                             WHEN coalesce(source_mode,report->>'source_mode')='demo' THEN '演示样本'
                                             ELSE '正式资料库' END AS channel
                                        FROM fishhelper.tasks ORDER BY created_at DESC LIMIT 20""")
                tasks = await cursor.fetchall()
                for task in tasks:
                    coverage = task.pop("coverage") or []
                    task["unread"] = bool(coverage) and all(c["status"] == "not_read" for c in coverage)
                return tasks

    @staticmethod
    async def attach_galleries(conn, samples):
        ids = {s["sample_id"] for s in samples if s.get("source_kind") in ("prepared_page", "rendered_page")}
        if not ids:
            return
        cursor = await conn.execute(
            "SELECT snapshot_id, image_urls FROM fishhelper.listing_galleries WHERE snapshot_id=ANY(%s)", (list(ids),))
        albums = dict(await cursor.fetchall())
        for sample in samples:
            if urls := albums.get(sample["sample_id"]):
                sample.update(image_reference_urls=urls, image_origin="detail_gallery")

    async def save_gallery(self, sample_id, urls):
        async with self.pool.connection() as conn:
            await conn.execute(
                """INSERT INTO fishhelper.listing_galleries(snapshot_id, image_urls) VALUES (%s, %s)
                   ON CONFLICT (snapshot_id) DO UPDATE SET image_urls=excluded.image_urls, collected_at=now()""",
                (sample_id, Jsonb(urls)))

    async def get(self, task_id: UUID):
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("SELECT * FROM fishhelper.tasks WHERE id=%s", (task_id,))
                task = await cursor.fetchone()
                if task is None:
                    raise TaskNotFound("任务不存在")
                if task["report"]:
                    await self.attach_galleries(conn, list(report_samples(task["report"])))
                return task

    async def answer(self, task_id: UUID, clarification: Clarification | BrowserReply):
        answer = clarification.model_dump(mode="json")
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                """UPDATE fishhelper.tasks SET status='queued', answer=%s, updated_at=now()
                   WHERE id=%s AND status='waiting' AND interrupt->>'id'=%s
                   AND COALESCE(interrupt->>'kind','clarify')=%s""",
                (Jsonb(answer), task_id, clarification.interrupt_id,
                 "browser" if isinstance(clarification, BrowserReply) else "clarify"),
            )
            updated = cursor.rowcount == 1
        task = await self.get(task_id)
        if not updated and task["answer"] != answer:
            raise TaskConflict("追问已经处理或已过期")
        return task

    async def claim(self):
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """UPDATE fishhelper.tasks SET status='running', updated_at=now()
                       WHERE id=(SELECT id FROM fishhelper.tasks WHERE status IN ('queued', 'running')
                                 ORDER BY status='running' DESC, created_at, id LIMIT 1)
                       RETURNING *"""
                )
                return await cursor.fetchone()

    async def finish(self, task_id: UUID, status: str, *, waiting=None, report=None, error=None):
        async with self.pool.connection() as conn, conn.transaction():
            if report and report.get("source_mode") == "live":
                rows = {}
                for item in report["candidates"]:
                    for sample in (item["sample"], *(s["sample"] for s in item.get("supplier_matches", []))):
                        for key, value in sample.get("findings", {}).items():
                            rows[sample["sample_id"], key] = Jsonb(value)
                if rows:
                    async with conn.cursor() as cursor:
                        await cursor.executemany(
                            """INSERT INTO fishhelper.product_findings(snapshot_id, field_name, evidence, task_id)
                               VALUES (%s,%s,%s,%s) ON CONFLICT (snapshot_id, field_name)
                               DO UPDATE SET evidence=excluded.evidence, task_id=excluded.task_id""",
                            [(sid, key, value, task_id) for (sid, key), value in rows.items()],
                        )
            await conn.execute(
                """UPDATE fishhelper.tasks SET status=%s, interrupt=%s, report=%s, error=%s,
                   updated_at=now() WHERE id=%s""",
                (status, Jsonb(waiting) if waiting else None, Jsonb(report) if report else None, error, task_id),
            )

    async def known_aliases(self, text):
        async with self.pool.connection() as conn:
            cursor = await conn.execute(f"""
                WITH current_items AS ({MARKET_ROWS})
                SELECT a.name_a, a.name_b FROM fishhelper.category_aliases a
                JOIN current_items x ON a.evidence_a=x.id
                JOIN current_items y ON a.evidence_b=y.id
                WHERE strpos(%s, a.name_a)>0 OR strpos(%s, a.name_b)>0
                ORDER BY similarity DESC, name_a, name_b LIMIT 40
                """, (text, text))
            return await cursor.fetchall()

    async def alias_evidence(self, category, suggestions):
        """Return up to two distinct, current titles per name, preferring co-mentions."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(f"""
                WITH listings AS (
                    SELECT id, lower(document->>'title') AS title FROM ({MARKET_ROWS}) s
                    WHERE document->>'source_kind'<>'synthetic_fixture'
                ), matches AS (
                    SELECT DISTINCT ON (q.name, regexp_replace(title, '[[:space:][:punct:]]', '', 'g'))
                           q.name, id, title ~ %s AS co_mention
                    FROM listings JOIN unnest(%s::text[], %s::text[]) AS q(name, expr)
                        ON title ~ q.expr
                    ORDER BY q.name, regexp_replace(title, '[[:space:][:punct:]]', '', 'g'), co_mention DESC, id
                )
                SELECT name, (array_agg(id ORDER BY co_mention DESC, id))[1:2], count(*) FILTER (WHERE co_mention)
                FROM matches GROUP BY name
                """, (product_name(category), suggestions, [product_name(n) for n in suggestions]))
            return {name: (ids, count) for name, ids, count in await cursor.fetchall()}

    async def save_aliases(self, rows):
        async with self.pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.executemany("""
                    INSERT INTO fishhelper.category_aliases
                        (name_a, name_b, evidence_a, evidence_b, model, similarity)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (name_a, name_b) DO UPDATE SET evidence_a=excluded.evidence_a,
                        evidence_b=excluded.evidence_b, model=excluded.model,
                        similarity=excluded.similarity, verified_at=now()
                    """, rows)

    async def products(self, query, offset=0, limit=20, *, plan=None, vectors=(), platform=None):
        """Search saved listings even when the task extracted no extra attributes."""
        plan = plan or product_query(query)
        if not plan.semantic_text:
            return {"items": [], "total": 0}
        async with self.pool.connection() as conn:
            cursor = await conn.execute(f"""
                WITH candidates AS (
                SELECT s.document, f.facts, s.id, s.observed_at,
                    array_position(%s::text[], s.id) AS vector_rank,
                    lower(concat_ws(' ', s.document->>'title', s.document->>'description_reference',
                          s.document->>'brand', s.document->>'tags', s.document->>'specs',
                          s.document->>'attributes', s.listing_id, f.facts::text)) AS body
                FROM ({MARKET_ROWS}) s
                LEFT JOIN LATERAL (
                    SELECT jsonb_object_agg(field_name, evidence) AS facts
                    FROM fishhelper.product_findings WHERE snapshot_id=s.id
                ) f ON true
                WHERE (%s::text IS NULL OR s.platform=%s) AND s.document->>'source_kind'<>'synthetic_fixture'
                ), ranked AS (
                    SELECT *, (SELECT count(*) FROM unnest(%s::text[]) AS q(expr)
                               WHERE body ~ q.expr) AS scene_hits
                    FROM candidates WHERE body ~ ALL(%s::text[])
                    AND (%s OR (%s AND body ~ %s) OR lower(document->>'title') ~ %s)
                )
                SELECT document, facts, count(*) OVER (), scene_hits, vector_rank
                FROM ranked WHERE %s OR scene_hits>0 OR vector_rank IS NOT NULL
                ORDER BY scene_hits DESC, vector_rank NULLS LAST, observed_at DESC, id DESC LIMIT %s OFFSET %s
                """, (list(vectors), platform, platform, list(plan.preferred), list(plan.required),
                       not (plan.inferred or plan.aliases), not plan.inferred, plan.original,
                       plan.required[0] if plan.inferred or plan.aliases else "",
                       bool(plan.required), limit, offset))
            rows = await cursor.fetchall()
            if not rows:
                return {"items": [], "total": 0}
            samples = [row[0] for row in rows]
            await self.attach_galleries(conn, samples)
            # Old reports contain the snapshot IDs, including those without field evidence.
            cursor = await conn.execute("""
                SELECT DISTINCT ON (ref.sid) ref.sid, t.id
                FROM fishhelper.tasks t
                CROSS JOIN LATERAL jsonb_array_elements(t.report->'candidates') c
                CROSS JOIN LATERAL jsonb_array_elements(jsonb_build_array(c) ||
                    coalesce(c->'supplier_matches','[]'::jsonb)) AS member
                CROSS JOIN LATERAL (SELECT member->'sample'->>'sample_id' AS sid) ref
                WHERE t.status='completed' AND ref.sid=ANY(%s)
                ORDER BY ref.sid, t.created_at, t.id
                """, ([s["sample_id"] for s in samples],))
            reports = dict(await cursor.fetchall())
            for sample, facts, _, scene_hits, vector_rank in rows:
                sample["findings"] = facts or sample.get("findings", {})
                sample["task_id"] = reports.get(sample["sample_id"])
                sample["retrieval_signals"] = {"scene_matches": scene_hits, "semantic": vector_rank is not None}
                if alias := plan.matched_alias(sample["title"]):
                    sample["retrieval_signals"]["alias"] = alias
            return {"items": samples, "total": rows[0][2]}

    async def findings(self, query):
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("""
                    SELECT f.field_name, f.evidence, f.task_id, s.observed_at, s.platform,
                           s.document->>'title' AS title, s.document->>'source_ref' AS source_ref
                    FROM fishhelper.product_findings f JOIN fishhelper.listing_snapshots s ON s.id=f.snapshot_id
                    WHERE strpos(lower(concat_ws(' ', s.document->>'title', f.field_name, f.evidence->>'value')),
                                 lower(%s))>0
                    ORDER BY s.observed_at DESC, f.snapshot_id, f.field_name LIMIT 60""", (query,))
                return await cursor.fetchall()

    async def save_snapshots(self, samples: list[Sample]):
        async with self.pool.connection() as conn:
            async with conn.transaction():
                for sample in samples:
                    await conn.execute(
                        """INSERT INTO fishhelper.listing_snapshots (id, platform, listing_id, observed_at, document)
                           VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                        (sample.sample_id, sample.platform, sample.listing_id, sample.observed_at,
                         Jsonb(sample.model_dump(mode="json"))),
                    )

    async def samples(self, ids: list[str] | None = None, *, mode: SourceMode = "demo") -> list[Sample]:
        async with self.pool.connection() as conn:
            if mode == "live" and ids is not None:
                cursor = await conn.execute(
                    "SELECT document FROM fishhelper.listing_snapshots WHERE id=ANY(%s) ORDER BY id", (ids,),
                )
            elif mode == "live":
                raise ValueError("读取平台快照需要指定样本 ID")
            elif ids is None:
                cursor = await conn.execute("SELECT document FROM fishhelper.samples ORDER BY id")
            else:
                cursor = await conn.execute(
                    "SELECT document FROM fishhelper.samples WHERE id=ANY(%s) ORDER BY id", (ids,),
                )
            documents = [row[0] for row in await cursor.fetchall()]
            if mode == "live":
                await self.attach_galleries(conn, documents)
            return [Sample.model_validate(doc) for doc in documents]

    async def search_knowledge(self, query: str):
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"""SELECT {KNOWLEDGE_COLUMNS} FROM ({KNOWLEDGE_ROWS}) k
                        WHERE (%s='' OR strpos(lower(section || guidance || example_notes), lower(%s))>0
                                     OR strpos(lower(title), lower(%s))>0)
                        ORDER BY document_id, position LIMIT 12""", (query, query, query),
                )
                return await cursor.fetchall()

    async def knowledge_by_ids(self, ids: list[str]):
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    f"SELECT {KNOWLEDGE_COLUMNS} FROM ({KNOWLEDGE_ROWS}) k WHERE item_id=ANY(%s)", (ids,),
                )
                return await cursor.fetchall()
