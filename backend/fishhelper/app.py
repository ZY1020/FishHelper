import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.encoders import jsonable_encoder
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from mcp.server.fastmcp import FastMCP
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from .contracts import BrowserReply, Clarification, GalleryRequest, SourceMode, StartResearch, SavedListing, Sample, WindowAction
from .copywriter import CopyRequest, DraftInputError, build_copy_graph, generate_copy
from .crawler import SITES, canonical
from .gallery import gallery_url
from .deepseek import DeepSeek, ModelOutputInvalid, ModelUnavailable
from .evidence import evidence_packages
from .local_vectors import LocalTextVectors
from .prepared_window import PreparedWindows
from .repository import PACKAGE, Repository, TaskConflict, TaskNotFound, report_samples
from .research import build_research_graph
from .semantic import EmbeddingClient, SemanticSearch
from .sources import GatewaySource, JsonLdSource, SourceError, platform_url, safe_url


log = logging.getLogger(__name__)
WORKER_LOCK = 391639024752891


@dataclass(frozen=True)
class Settings:
    database_url: str
    api_token: str
    deepseek_key: str
    model_name: str = "deepseek-flash"
    source_mode: SourceMode = "demo"
    sources: tuple[GatewaySource | JsonLdSource, ...] = ()
    embedding_url: str | None = None
    embedding_key: str | None = None
    embedding_model: str = "BAAI/bge-m3"
    embedding_dimensions: int = 1024
    deepseek_direct: bool = False
    crawler_direct: bool = False

    @classmethod
    def from_env(cls):
        project_env = Path("backend/.env")
        load_dotenv(project_env if project_env.is_file() else Path(".env"), override=False)
        required = ("FISHHELPER_DATABASE_URL", "FISHHELPER_API_TOKEN", "DEEPSEEK_API_KEY")
        missing = [name for name in required if not os.getenv(name) or os.environ[name] == "CHANGE_ME"]
        if missing:
            raise RuntimeError(f"请在 backend/.env 或环境变量中配置 {', '.join(missing)}")
        mode = os.getenv("FISHHELPER_SOURCE_MODE", "demo")
        if mode not in {"demo", "live"}:
            raise RuntimeError("FISHHELPER_SOURCE_MODE 须为 demo 或 live")
        sources = []
        if mode == "live":
            for platform in ("xianyu", "1688"):
                prefix = f"FISHHELPER_{platform.upper()}_"
                gateway, search_page = os.getenv(prefix + "GATEWAY_URL"), os.getenv(prefix + "SEARCH_PAGE")
                if gateway and search_page:
                    raise RuntimeError(f"{platform} 每个数据源只选一种接入方式")
                if gateway:
                    sources.append(GatewaySource(platform, gateway, os.getenv(prefix + "GATEWAY_TOKEN")))
                if search_page:
                    sources.append(JsonLdSource(platform, search_page, env_hosts(prefix + "DETAIL_HOSTS")))
        return cls(
            *(os.environ[name] for name in required), model_name=os.getenv("FISHHELPER_DEEPSEEK_MODEL", "deepseek-flash"),
            source_mode=mode, sources=tuple(sources),
            embedding_url=os.getenv("FISHHELPER_EMBEDDING_URL"), embedding_key=os.getenv("FISHHELPER_EMBEDDING_KEY"),
            embedding_model=os.getenv("FISHHELPER_EMBEDDING_MODEL", "BAAI/bge-m3"),
            embedding_dimensions=int(os.getenv("FISHHELPER_EMBEDDING_DIMENSIONS", "1024")),
            deepseek_direct=os.getenv("FISHHELPER_DEEPSEEK_DIRECT", "").strip().lower() in {"1", "true", "yes"},
            crawler_direct=os.getenv("FISHHELPER_CRAWLER_DIRECT", "").strip().lower() in {"1", "true", "yes"},
        )


def env_hosts(name):
    return tuple(item.strip().lower() for item in os.getenv(name, "").split(",") if item.strip())


def search_links(task):
    # Build links at read time so previously saved tasks also use the correct encoding.
    pending = task["interrupt"] or {}
    if task["status"] == "waiting" and pending.get("kind") == "browser":
        terms = {p: [pending["term"]] for p in pending["platforms"]}
    else:
        report = task["report"] or {}
        terms = dict(report.get("search_keywords", {}))
        for source in report.get("source_coverage", []):
            if source["status"] == "not_read":
                terms.setdefault(source["platform"], report["intent"]["search_terms"])
    return {
        p: [{"term": term, "url": SITES[p].search_url(term)} for term in keywords]
        for p, keywords in terms.items() if p in SITES
    }


def task_view(task, *, include_report=False):
    fields = ("id", "request_id", "query", "status", "interrupt", "error", "created_at", "updated_at")
    result = {name: task[name] for name in fields}
    result["workbench_path"] = f"/workbench?task={task['id']}"
    result["search_links"] = search_links(task)
    if include_report:
        result["report"] = task["report"]
    elif task["report"]:
        report = task["report"]
        result["candidate_count"] = len(report["candidates"])
        result["reviewed_sample_count"] = report["reviewed_sample_count"]
        result["source_scope"] = report["source_scope"]
        result["source_coverage"] = report.get("source_coverage", [])
    return jsonable_encoder(result)


async def run_task(repo: Repository, graph, task):
    task_id = task["id"]
    config = {"configurable": {"thread_id": str(task_id)}, "recursion_limit": 20}
    try:
        checkpoint = await graph.aget_state(config)
        pending = checkpoint.interrupts
        answer = task["answer"]
        if pending and answer and answer["interrupt_id"] == pending[0].id:
            await graph.ainvoke(Command(resume={pending[0].id: answer["answer"]}), config=config)
        elif not pending:
            if checkpoint.next:
                await graph.ainvoke(None, config=config)
            elif not checkpoint.values:
                inputs = {"task_id": str(task_id), "query": task["query"]}
                inputs["browser_platforms"] = task["browser_platforms"]
                inputs["crawl_platforms"] = task["crawl_platforms"]
                inputs["render_search"] = task["render_search"]
                if task.get("source_mode"):
                    inputs["source_mode"] = task["source_mode"]
                await graph.ainvoke(inputs, config=config)
        checkpoint = await graph.aget_state(config)
        if checkpoint.interrupts:
            event = checkpoint.interrupts[0]
            await repo.finish(task_id, "waiting", waiting={**event.value, "id": event.id})
        elif report := checkpoint.values.get("report"):
            await repo.finish(task_id, "completed", report=report)
        else:
            await repo.finish(task_id, "failed", error="任务没有生成报告")
    except (ModelUnavailable, ModelOutputInvalid) as exc:
        await repo.finish(task_id, "failed", error=str(exc))


async def worker(repo: Repository, graph):
    while True:
        try:
            async with repo.pool.connection() as conn:
                cursor = await conn.execute("SELECT pg_try_advisory_lock(%s)", (WORKER_LOCK,))
                if (await cursor.fetchone())[0]:
                    try:
                        while True:
                            task = await repo.claim()
                            if task is None:
                                await asyncio.sleep(0.5)
                                # Check that the session that owns the lock is still connected.
                                await conn.execute("SELECT 1")
                                continue
                            try:
                                await run_task(repo, graph, task)
                            except Exception as exc:
                                log.error("Task %s failed (%s)", task["id"], type(exc).__name__)
                                await repo.finish(task["id"], "failed", error="任务执行异常，请检查服务日志")
                    finally:
                        if not conn.closed and not conn.broken:
                            await conn.execute("SELECT pg_advisory_unlock(%s)", (WORKER_LOCK,))
        except Exception as exc:
            log.error("Worker connection interrupted (%s)", type(exc).__name__)
        await asyncio.sleep(2)


def create_app(settings: Settings | None = None, *, model_override=None, http_transport=None):
    settings = settings or Settings.from_env()
    if len(settings.api_token) < 24:
        raise RuntimeError("FISHHELPER_API_TOKEN 至少需要 24 个字符")
    pool = AsyncConnectionPool(settings.database_url, min_size=1, max_size=6, open=False, timeout=10,
                               kwargs={"autocommit": True})
    checkpoints = AsyncConnectionPool(
        make_conninfo(settings.database_url, options="-c search_path=fishhelper_graph"),
        min_size=1, max_size=4, open=False, timeout=10,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    repo = Repository(pool)
    windows = PreparedWindows(settings.crawler_direct)
    window_actions = set()

    @contextmanager
    def window_action(task_id):
        if task_id in window_actions:
            raise HTTPException(409, "浏览器操作正在进行，请稍后重试。")
        window_actions.add(task_id)
        try:
            yield
        finally:
            window_actions.discard(task_id)

    mcp = FastMCP("FishHelper", stateless_http=True, json_response=True)

    @mcp.tool()
    async def start_research(query: str, request_id: UUID | None = None, source_mode: SourceMode | None = None,
                             crawl_platforms: list[str] | None = None, render_search: bool = False,
                             browser_platforms: list[str] | None = None) -> dict[str, Any]:
        """For user-assisted collection set live and browser_platforms (xianyu, 1688), then open workbench_path.
        For automated public browser search use live, crawl_platforms and render_search=true instead.
        """
        try:
            return task_view(await repo.start(StartResearch(query=query, request_id=request_id or uuid4(),
                                                           source_mode=source_mode, crawl_platforms=crawl_platforms or [],
                                                           render_search=render_search,
                                                           browser_platforms=browser_platforms or [])))
        except (TaskConflict, ValidationError) as exc:
            return {"error": str(exc)}

    @mcp.tool()
    async def get_task(task_id: UUID) -> dict[str, Any]:
        """Read task progress, any clarification question, and the workbench path."""
        try:
            return task_view(await repo.get(task_id))
        except TaskNotFound as exc:
            return {"error": str(exc)}

    @mcp.tool()
    async def clarify_research(task_id: UUID, interrupt_id: str, answer: str) -> dict[str, Any]:
        """Submit the user's actual answer to the current question, using its interrupt ID."""
        try:
            return task_view(await repo.answer(task_id, Clarification(interrupt_id=interrupt_id, answer=answer)))
        except (TaskConflict, TaskNotFound, ValidationError) as exc:
            return {"error": str(exc)}

    @mcp.tool()
    async def get_report(task_id: UUID) -> dict[str, Any]:
        """Read the persisted candidate report and its original source references."""
        try:
            return task_view(await repo.get(task_id), include_report=True)
        except TaskNotFound as exc:
            return {"error": str(exc)}

    @mcp.tool()
    async def get_product_evidence(task_id: UUID) -> dict[str, Any]:
        """Read completed research evidence grouped by candidate, with text, specifications, image references and source."""
        try:
            task = await repo.get(task_id)
        except TaskNotFound as exc:
            return {"error": str(exc)}
        if task["report"] is None:
            return {"error": "报告尚未生成"}
        return evidence_packages(task["report"])

    @mcp.tool()
    async def search_knowledge(query: str = "", product_facts: bool = False) -> list[dict[str, Any]]:
        """Find reviewed copy guidance, or set product_facts for unverified, source-linked historical listing attributes."""
        if product_facts:
            return jsonable_encoder(await repo.findings(query.strip()[:120]))
        return await app.state.semantic.knowledge(query.strip()[:120])

    @mcp.tool()
    async def compose_listing_copy(query: str, sample_id: str | None = None) -> dict[str, Any]:
        """Write an unpublished Chinese listing draft with separate sources and seller checks.
        Specify a saved sample_id only if the user chose that exact listing as reference.
        """
        try:
            return await generate_copy(app.state.copy_graph, CopyRequest(query=query, sample_id=sample_id))
        except ValidationError:
            return {"error": "请提供 1 至 2000 字的写作需求和有效商品编号。"}
        except (DraftInputError, ModelOutputInvalid, ModelUnavailable) as exc:
            return {"error": str(exc)}

    mcp_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(app):
        async with (
            pool, checkpoints, httpx.AsyncClient(timeout=25, transport=http_transport) as client,
            httpx.AsyncClient(timeout=15, transport=http_transport, trust_env=not settings.crawler_direct) as crawler_client,
            httpx.AsyncClient(timeout=25, transport=http_transport, trust_env=not settings.deepseek_direct) as model_client,
        ):
            await pool.wait()
            await repo.initialize()
            await checkpoints.wait()
            saver = AsyncPostgresSaver(checkpoints)
            await saver.setup()
            model = model_override if model_override is not None else DeepSeek(model_client, settings.deepseek_key, settings.model_name)
            embedding = None
            if settings.embedding_url:
                embedding = EmbeddingClient(client, settings.embedding_url, settings.embedding_model,
                                            settings.embedding_dimensions, settings.embedding_key)
            semantic = SemanticSearch(repo, embedding, model=model)
            await semantic.initialize()
            app.state.semantic = semantic
            # Writing can use a local text index without changing research or curated search behavior.
            writing_search = semantic
            if not embedding:
                writing_search = SemanticSearch(repo, LocalTextVectors())
                await writing_search.initialize()
            app.state.copy_graph = build_copy_graph(repo, model, writing_search)
            graph = build_research_graph(repo, model, saver, client=client, crawler_client=crawler_client, semantic=semantic,
                                         crawler_direct=settings.crawler_direct,
                                         sources={source.platform: source for source in settings.sources},
                                         source_mode=settings.source_mode)
            app.state.graph = graph
            async with mcp.session_manager.run():
                workers = [asyncio.create_task(worker(repo, graph)),
                           asyncio.create_task(writing_search.index_forever())]
                try:
                    yield
                finally:
                    await windows.shutdown()
                    for running_worker in workers:
                        running_worker.cancel()
                    for running_worker in workers:
                        with suppress(asyncio.CancelledError):
                            await running_worker

    app = FastAPI(title="FishHelper", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def authorize(request: Request, call_next):
        if request.url.path not in {"/health", "/workbench", "/workbench-logo.png", "/workbench.css", "/workbench.js"}:
            supplied = request.headers.get("Authorization", "").encode("utf-8")
            expected = f"Bearer {settings.api_token}".encode("utf-8")
            if not hmac.compare_digest(supplied, expected):
                return JSONResponse({"detail": "需要 FishHelper API token"}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(TaskNotFound)
    async def not_found(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(TaskConflict)
    async def conflict(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/health")
    async def health():
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")
        return {"status": "ok", "service": "fishhelper", "engine": app.state.semantic.engine,
                "model": settings.embedding_model if settings.embedding_url else None}

    @app.get("/workbench", response_class=HTMLResponse)
    async def workbench():
        return (PACKAGE / "workbench.html").read_text(encoding="utf-8")

    @app.get("/workbench-logo.png", response_class=FileResponse)
    async def workbench_logo():
        return FileResponse(PACKAGE / "logo.png", media_type="image/png")

    @app.get("/workbench.css")
    async def workbench_styles():
        return FileResponse(PACKAGE / "workbench.css", media_type="text/css")

    @app.get("/workbench.js")
    async def workbench_script():
        return FileResponse(PACKAGE / "workbench.js", media_type="text/javascript")

    @app.post("/api/research", status_code=202)
    async def submit(request: StartResearch):
        return task_view(await repo.start(request))

    @app.get("/api/research")
    async def recent():
        return await repo.recent()

    @app.get("/api/research/{task_id}")
    async def status(task_id: UUID):
        task = task_view(await repo.get(task_id))
        if task["status"] in ("running", "waiting"):
            checkpoint = await app.state.graph.aget_state({"configurable": {"thread_id": str(task_id)}})
            task["stage"] = checkpoint.next[0] if checkpoint.next else "interpret"
            for key in ("intent", "clarification", "research_window", "source_coverage", "search_calls"):
                task[key] = checkpoint.values.get(key)
            allowed = checkpoint.values.get("crawl_platforms") or checkpoint.values.get("browser_platforms")
            if allowed and task["intent"]:
                selected = task["intent"].get("platforms") or allowed
                task["intent"] = {**task["intent"], "platforms": [p for p in selected if p in allowed]}
                if checkpoint.values.get("render_search"):
                    task["intent"]["search_terms"] = task["intent"]["search_terms"][:1]
        return task

    @app.post("/api/research/{task_id}/clarification", status_code=202)
    async def clarify(task_id: UUID, request: Clarification):
        return task_view(await repo.answer(task_id, request))

    @app.post("/api/research/{task_id}/window")
    async def prepared_window(task_id: UUID, command: WindowAction):
        with window_action(task_id):
            task = await repo.get(task_id)
            plan = task["interrupt"] or {}
            if (task["status"] != "waiting" or plan.get("kind") != "browser"
                    or plan["id"] != command.interrupt_id):
                raise HTTPException(409, "本次采集已结束或任务已更新，请刷新任务。")
            if command.platform and command.platform not in plan["platforms"]:
                raise HTTPException(422, "平台不在本次任务范围内。")
            try:
                return await windows.run(task_id, plan, command)
            except SourceError as exc:
                raise HTTPException(409, str(exc)) from None

    @app.post("/api/research/{task_id}/gallery")
    async def update_gallery(task_id: UUID, request: GalleryRequest):
        with window_action(task_id):
            task = await repo.get(task_id)
            sample = next((s for s in report_samples(task["report"] or {})
                           if s["sample_id"] == request.sample_id), None)
            if (task["status"] != "completed" or not sample
                    or sample["source_kind"] not in {"prepared_page", "rendered_page"}):
                raise HTTPException(409, "只能补采本报告中通过任务窗口或浏览器搜索获取的商品。")
            platform, url = sample["platform"], sample["source_ref"]
            if canonical(platform, url, url) != (sample.get("listing_id"), url):
                raise HTTPException(422, "商品编号与详情页不匹配。")
            plan = {"id": "gallery", "platforms": [platform], "term": ""}
            if request.action == "close":
                await windows.release(task_id, plan["id"])
                return {"open": False}
            if request.action == "gallery":
                plan["saved_url"] = url
            command = WindowAction(interrupt_id=plan["id"], action=request.action, platform=platform,
                                   listing_id=sample["listing_id"] if request.action == "gallery" else None)
            try:
                result = await windows.run(task_id, plan, command)
            except SourceError as exc:
                raise HTTPException(409, str(exc)) from None
            if request.action == "open":
                return {"open": result["open"]}
            urls = result["image_reference_urls"]
            if not urls:
                raise HTTPException(409, result["issue"] + " 已保留原有记录。")
            await repo.save_gallery(request.sample_id, urls)
            return {"image_reference_urls": urls, "image_origin": "detail_gallery"}

    @app.post("/api/research/{task_id}/browser", status_code=202)
    async def browser_result(task_id: UUID, request: BrowserReply):
        with window_action(task_id):
            result = await accept_browser_result(task_id, request)
            await windows.release(task_id, request.interrupt_id)
            return result

    async def accept_browser_result(task_id: UUID, request: BrowserReply):
        task = await repo.get(task_id)
        pending = task.get("interrupt") or {}
        if task["answer"] == request.model_dump(mode="json"):
            return task_view(task)
        if pending.get("kind") != "browser" or set(pending["platforms"]) != set(request.answer):
            raise HTTPException(409, "采集平台与任务不一致或该任务已结束")
        if not any(batch.listings for batch in request.answer.values()):
            raise HTTPException(422, "请先添加至少一条商品")
        for platform, batch in request.answer.items():
            for listing in batch.listings:
                key = listing.listing_id
                expected = (f"https://www.goofish.com/item?id={key}" if platform == "xianyu"
                            else f"https://detail.1688.com/offer/{key}.html")
                if not key.isascii() or not key.isdigit() or str(listing.source_url) != expected:
                    raise HTTPException(422, "商品 ID 和平台详情链接不匹配")
                if any(not safe_url(str(url)) for url in listing.image_reference_urls):
                    raise HTTPException(422, "图片链接无效")
                if listing.image_origin and (key not in batch.page_listing_ids or not listing.image_reference_urls
                                              or not all(gallery_url(str(u)) for u in listing.image_reference_urls)):
                    raise HTTPException(422, "请核对详情相册来源及链接。")
                if listing.sales and (listing.sales.window or listing.sales.units is not None):
                    raise HTTPException(422, "浏览器只接受页面展示的销量文字")
        return task_view(await repo.answer(task_id, request))

    @app.get("/api/research/{task_id}/report")
    async def report(task_id: UUID):
        task = await repo.get(task_id)
        if task["report"] is None:
            raise HTTPException(409, "报告尚未生成")
        return task["report"]

    @app.get("/api/research/{task_id}/evidence")
    async def evidence(task_id: UUID):
        task = await repo.get(task_id)
        if task["report"] is None:
            raise HTTPException(409, "报告尚未生成")
        return evidence_packages(task["report"])

    @app.post("/api/copy/draft")
    async def draft(request: CopyRequest):
        try:
            return await generate_copy(app.state.copy_graph, request)
        except DraftInputError as exc:
            raise HTTPException(422, str(exc)) from None
        except ModelOutputInvalid as exc:
            raise HTTPException(502, str(exc)) from None
        except ModelUnavailable as exc:
            raise HTTPException(503, str(exc)) from None

    @app.get("/api/listings")
    async def search_listings(query: str = "", offset: int = Query(0, ge=0, le=2_147_483_647), expand: bool = False):
        return await app.state.semantic.listings(query.strip()[:120], offset, expand=expand)

    @app.post("/api/listings", status_code=201)
    async def save_listing(item: SavedListing):
        if item.source_url and not platform_url(str(item.source_url), item.platform):
            raise HTTPException(422, "请填写所选平台的 HTTPS 商品链接，或留空。")
        if any(not safe_url(str(url)) for url in item.image_reference_urls):
            raise HTTPException(422, "图片请使用 HTTPS 链接。")
        identity = str(item.source_url) if item.source_url else item.title + "\n" + item.description_reference
        key = "manual:" + str(uuid5(NAMESPACE_URL, item.platform + ":" + identity))
        sample = Sample(**item.model_dump(exclude={"source_url"}), sample_id="manual:" + str(uuid4()),
                        listing_id=key, source_kind="user_provided", observed_at=datetime.now(timezone.utc),
                        source_ref=str(item.source_url or f"fishhelper://user/{key}"), tags=[], specs={},
                        image_reference_notes=[])
        await repo.save_snapshots([sample])
        return {"snapshot_id": sample.sample_id, "title": sample.title}

    @app.get("/api/findings")
    async def findings(query: str = ""):
        return await repo.findings(query.strip()[:120])

    @app.get("/api/capabilities")
    async def capabilities():
        return {"source_mode": settings.source_mode,
                "smart_aliases": app.state.semantic.aliases.has_bge,
                "connected_platforms": [source.platform for source in settings.sources],
                "writing_engine": "embedding" if settings.embedding_url else "local_vector",
                "semantic_engine": app.state.semantic.engine}

    @app.get("/api/knowledge")
    async def knowledge(query: str = ""):
        return await app.state.semantic.knowledge(query.strip()[:120])

    app.mount("/", mcp_app)
    return app
