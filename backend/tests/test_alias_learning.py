"""No remote traffic. Optional integration checks require a dedicated PostgreSQL test DB."""
import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from psycopg_pool import AsyncConnectionPool

from fishhelper.alias_learning import AliasResolver
from fishhelper.contracts import Sample
from fishhelper.copy_retrieval import retrieve_copy_context
from fishhelper.deepseek import ModelUnavailable
from fishhelper.local_vectors import LocalTextVectors
from fishhelper.repository import Repository
from fishhelper.research import local_plan
from fishhelper.semantic import SemanticSearch
from fishhelper.sources import SourceError


def response(category, *aliases):
    return {"content": json.dumps(dict(category=category, aliases=aliases), ensure_ascii=False)}


def bge():
    async def encode(texts):
        return [[0.0, 1.0] if t == "猫粮" else [1.0, 0.0] for t in texts]
    return SimpleNamespace(model="BAAI/bge-m3", dimensions=2, embed=AsyncMock(side_effect=encode))


def item(title, **kwargs):
    return {"title": title, "source_kind": "prepared_page", **kwargs}


class AliasTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(known_aliases=AsyncMock(return_value=[]),
                                    alias_evidence=AsyncMock(return_value={}), save_aliases=AsyncMock())
        self.model = SimpleNamespace(complete=AsyncMock())
        self.engine = AliasResolver(self.repo, bge(), self.model)

    async def test_only_verified_names_can_pass_a_product_gate(self):
        self.model.complete.return_value = response("猫砂盆", "猫厕所", "猫粮", "猫砂", ".*")
        self.repo.alias_evidence.return_value = {"猫厕所": (["one"], 0), "猫粮": (["a", "b"], 2)}
        plan = await self.engine.plan("ACME X7 猫砂盆", expand=True)
        self.repo.alias_evidence.assert_awaited_once_with("猫砂盆", ["猫厕所", "猫粮"])
        self.assertEqual(plan.aliases, ("猫厕所",))
        self.assertEqual(plan.learned, ())
        self.assertIsNotNone(plan.score(item("ACME X7 猫厕所")))
        for other in ("ACME X70 猫厕所", "ACME X7 猫粮", "ACME X7 猫厕所配件", "X7 猫厕所"):
            self.assertIsNone(plan.score(item(other)))
        self.assertIsNone(plan.score(item("ACME X7 碗", description_reference="可搭配猫厕所")))
        self.repo.save_aliases.assert_not_awaited()

    async def test_no_model_for_offline_known_empty_or_sensitive_search(self):
        for q in ("围脖", "我想要吹风筒", " ", "https://example.com/item", "18" + "0" * 9 + " 商品", "demo@example.com"):
            await self.engine.plan(q, expand=True)
        await self.engine.plan("猫砂盆")
        lexical = AliasResolver(self.repo, LocalTextVectors(), self.model)
        await lexical.plan("拉杆箱", expand=True)
        self.model.complete.assert_not_awaited()

    async def test_purpose_only_is_explained_title_bound_and_never_learned(self):
        self.model.complete.return_value = {"content":json.dumps({"category":"", "purpose_category":"猫砂盆",
                                                                "aliases":["猫厕所"]})}
        self.repo.alias_evidence.return_value = {"猫厕所": (["x","y"], 2)}
        plan = await self.engine.plan("想给猫咪找个上厕所用的东西", expand=True)
        self.assertTrue(plan.inferred)
        self.assertIsNotNone(plan.score(item("大号猫厕所")))
        self.assertIsNone(plan.score(item("猫粮", description_reference="搭配猫厕所")))
        self.assertFalse((await self.engine.plan("想要 X7 上厕所用的东西", expand=True)).inferred)
        self.repo.save_aliases.assert_not_awaited()

    async def test_learned_name_does_not_override_an_explicit_accessory(self):
        self.repo.known_aliases.return_value = [("拉杆箱","行李箱")]
        plan = await self.engine.plan("行李箱保护套")
        self.assertIsNotNone(plan.score(item("透明行李箱保护套")))
        self.assertIsNone(plan.score(item("拉杆箱")))
        self.assertFalse(plan.aliases)

    async def test_model_mislabelled_purpose_cannot_turn_into_a_required_spec(self):
        self.model.complete.return_value = {"content":json.dumps({"category":"拉杆箱",
            "qualifiers":["出差用","20寸"], "aliases":["行李箱"]})}
        self.repo.alias_evidence.return_value = {"行李箱": (["one"], 0)}
        plan = await self.engine.plan("出差用的20寸拉杆箱", expand=True)
        self.assertEqual(plan.score(item("20寸行李箱")), 0)
        self.assertEqual(plan.score(item("20寸行李箱 出差")), 1)
        self.assertIsNone(plan.score(item("24寸行李箱 出差")))

    async def test_cache_is_bounded_to_suggestions_and_never_substitutes_evidence(self):
        self.model.complete.return_value = response("拉杆箱", "行李箱")
        self.repo.alias_evidence.return_value = {"行李箱": (["1","2"], 2)}
        a, b = await asyncio.gather(*(self.engine.plan("拉杆箱", expand=True) for _ in range(2)))
        self.assertEqual(a.learned, b.learned)
        self.assertEqual(a.learned, ("行李箱",))
        self.repo.alias_evidence.return_value = {}
        self.assertFalse((await self.engine.plan("拉杆箱", expand=True)).aliases)
        self.model.complete.assert_awaited_once()
        self.assertEqual(json.loads(self.model.complete.await_args.args[0][1]["content"]), {"keywords":"拉杆箱"})

    async def test_outages_and_wrong_category_do_not_broaden_constraints(self):
        self.model.complete.side_effect = [
            ModelUnavailable(), {"content": "not json"}, response("雨伞", "遮阳伞"), response("拉杆箱","旅行箱")]
        self.repo.alias_evidence.return_value = {"旅行箱": (["x"], 0)}
        self.engine.provider.embed.side_effect = SourceError("offline")
        for q in ("背包", "电热毯", "书架", "20寸拉杆箱"):
            plan = await self.engine.plan(q, expand=True)
            self.assertFalse(plan.aliases)
            self.assertIsNotNone(plan.score(item(q)))
            self.assertIsNone(plan.score(item("20寸旅行箱 遮阳伞")))
        self.assertTrue(plan.notice)
        self.repo.save_aliases.assert_not_awaited()

    async def test_research_and_draft_share_logic_without_extra_model_calls(self):
        self.repo.alias_evidence.return_value = {"行李箱": (["x"], 0)}
        self.repo.products = AsyncMock(return_value={"items": [
            item("20 寸 行李箱", sample_id="x"), item("120寸行李箱", sample_id="other")]})
        self.repo.search_knowledge = AsyncMock(return_value=[])
        semantic = SimpleNamespace(aliases=self.engine, provider=bge(), semantic_ids=AsyncMock(return_value=[]))
        plan = await local_plan(semantic, {"category":"拉杆箱", "aliases":["行李箱"], "qualifiers":["20寸"]},
                                ["拉杆箱","行李箱"], ["出差"])
        self.assertIsNotNone(plan.score(item("20寸 行李箱")))
        self.assertIsNotNone(plan.score(item("20寸 拉杆箱")))
        self.assertIsNone(plan.score(item("120寸 行李箱")))
        result = await retrieve_copy_context(self.repo, semantic, ["拉杆箱","20寸"], suggestions=["行李箱"])
        self.assertEqual([p["sample_id"] for p in result["products"]], ["x"])
        self.model.complete.assert_not_awaited()


@unittest.skipUnless(os.getenv("FISHHELPER_TEST_DATABASE_URL"), "requires isolated PostgreSQL")
class LearnedAliasDatabaseTests(unittest.TestCase):
    def test_only_latest_distinct_titles_support_learning_and_reverse_lookup(self):
        asyncio.run(self.check_snapshots(), loop_factory=asyncio.SelectorEventLoop)

    async def check_snapshots(self):
        async with AsyncConnectionPool(os.environ["FISHHELPER_TEST_DATABASE_URL"], min_size=1, open=False) as pool:
            repo = Repository(pool)
            await repo.initialize()
            now = datetime.now(timezone.utc)
            key = uuid4().hex[:8]
            def listing(i, title, version=0, kind="prepared_page"):
                return Sample(sample_id=f"{key}-{i}-{version}", platform="xianyu", listing_id=f"{key}-{i}",
                              title=title, description_reference=title, tags=[], image_reference_notes=[],
                              specs={}, observed_at=now+timedelta(seconds=version),
                              source_ref="fishhelper://test", source_kind=kind)
            await repo.save_snapshots([
                listing(1, "20寸拉杆箱 行李箱"), listing(1, "20寸行李箱 拉杆箱", 1),
                listing(2, "20寸行李箱，拉杆箱"), listing(3, "20寸行李箱"),
                listing(4, "120寸行李箱"), listing(5, "20寸行李箱保护套"),
                listing(6, "拉杆箱 行李箱 演示数据", kind="synthetic_fixture")])
            semantic = SemanticSearch(repo, bge())
            await semantic.initialize()
            async def resolve():
                return await semantic.aliases.plan("20寸拉杆箱", category="拉杆箱", suggestions=["行李箱"])
            plan = await resolve()
            self.assertFalse(plan.learned)
            matches = await semantic.listings("20寸拉杆箱", plan=plan)
            self.assertEqual({s["listing_id"] for s in matches["items"]}, {f"{key}-{i}" for i in [1,2,3]})
            await repo.save_snapshots([listing(7, "银色行李箱 24寸拉杆箱")])
            self.assertEqual((await resolve()).learned, ("行李箱",))
            offline = SemanticSearch(repo)
            self.assertEqual((await offline.listings("行李箱"))["learned_aliases"], ("拉杆箱",))
            await repo.save_snapshots([listing(7, "银色钱包", 1)])
            self.assertFalse((await offline.listings("行李箱"))["learned_aliases"])
            self.assertFalse((await resolve()).learned)
