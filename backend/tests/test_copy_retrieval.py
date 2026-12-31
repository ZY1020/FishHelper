"""Draft retrieval tests use local fixtures and mocked embedding rankings only."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fishhelper.copy_retrieval import retrieve_copy_context
from fishhelper.product_query import product_query


def listing(key, title="针织围巾", **fields):
    return {"sample_id": key, "source_kind": "prepared_page", "title": title,
            "source_ref": "https://www.goofish.com/item?id=123", "description_reference": title,
            "findings": {}, **fields}


def guide(section, **fields):
    return {"item_id": "listing-copy-example:2:"+section, "version": 2, "section": section,
            "guidance": "标题包含可核实的品名。", "title": "闲鱼吹风机商品文案结构",
            "example_notes": "教学样例的吹风机有两种颜色。", "review_status": "structure_reviewed",
            "source_ref": "fishhelper://example", **fields}


class CopyRetrievalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(
            products=AsyncMock(return_value={"items": []}),
            search_knowledge=AsyncMock(return_value=[
                guide("标题与使用场景"), guide("参数卖点与安全认证"),
                guide("货源与库存", review_status="unreviewed"), guide("发货与配送"),
            ]),
            knowledge_by_ids=AsyncMock(return_value=[]))
        self.semantic = SimpleNamespace(provider=object(), semantic_ids=AsyncMock(return_value=[]))

    async def test_keyword_only_excludes_demo_and_unrelated_examples(self):
        self.semantic.provider = None
        self.repo.products.return_value = {"items": [
            listing("demo", source_kind="synthetic_fixture"), listing("unrelated", "风扇"),
            *(listing(str(i), task_id="private") for i in range(6))]}
        result = await retrieve_copy_context(self.repo, self.semantic, [" 围巾 ", "围巾"])
        self.assertEqual([p["sample_id"] for p in result["products"]], ["0", "1", "2", "3"])
        self.assertNotIn("task_id", result["products"][0])
        self.assertEqual([g["section"] for g in result["references"]], ["标题与使用场景", "发货与配送"])
        self.assertEqual(result["references"][0]["document_id"], "listing-copy-example")
        self.assertNotIn("吹风机", str(result["references"]))
        self.assertFalse(result["vector_used"])
        self.semantic.semantic_ids.assert_not_awaited()

    async def test_vector_filter_and_qualifier(self):
        async def recall(kind, text, *, platform, limit):
            return ["others", "extra", "wrong_brand"] if platform == "1688" else []

        self.semantic.semantic_ids.side_effect = recall
        self.repo.products.return_value = {"items": [listing("current", "CK 围巾")]}
        with patch("fishhelper.copy_retrieval._current_products", return_value=[
            listing("others", "CK 风扇"), listing("extra", "CK winter 围 巾"),
            listing("wrong_brand", "BLACK 围巾"),
        ]):
            result = await retrieve_copy_context(self.repo, self.semantic, ["围巾", "ck"])
        self.assertEqual({p["sample_id"] for p in result["products"]}, {"current", "extra"})
        self.assertTrue(result["vector_used"])

    async def test_vector_outage_preserves_keyword_evidence(self):
        self.semantic.semantic_ids.side_effect = TimeoutError()
        self.repo.products.return_value = {"items": [listing("a", findings={"面料":{"value":"棉麻"}})]}
        with self.assertLogs("fishhelper.copy_retrieval", level="WARNING"):
            result = await retrieve_copy_context(self.repo, self.semantic, ["围巾", "棉麻"])
        self.assertEqual(result["products"][0]["findings"]["面料"]["value"], "棉麻")
        self.assertFalse(result["vector_used"])

    async def test_pinned_product_is_exclusive_and_rejects_stale_ids(self):
        self.semantic.semantic_ids.return_value = ["listing-copy-example:2:发货与配送"]
        with patch("fishhelper.copy_retrieval._current_products", return_value=[listing("one")]) as select:
            result = await retrieve_copy_context(self.repo, self.semantic, [], sample_id="one")
            select.assert_awaited_once_with(self.repo, ["one"])
            self.assertEqual(result["products"], [listing("one")])
            self.assertTrue(result["vector_used"])
            self.repo.products.assert_not_awaited()
            select.return_value = []
            with self.assertRaisesRegex(ValueError, "重新搜索"):
                await retrieve_copy_context(self.repo, self.semantic, ["围巾"], sample_id="stale")
            self.repo.products.assert_not_awaited()

    async def test_empty_terms_do_not_scan_all_products(self):
        result = await retrieve_copy_context(self.repo, self.semantic, [" "])
        self.assertFalse(result["products"])
        self.repo.products.assert_not_awaited()

    async def test_aliases_and_scenes_can_change_the_writing_sources(self):
        self.repo.products.return_value = {"items":[listing("plain", "CK 围巾"), listing("wrong","BLACK 围脖")]}
        self.semantic.semantic_ids.side_effect = lambda k, q, **kw: ["winter", "fan"] if k=="market" else []
        with patch("fishhelper.copy_retrieval._current_products", return_value=[
                listing("winter","CK 冬季御寒围巾"), listing("fan","CK 通勤风扇")]):
            result = await retrieve_copy_context(self.repo, self.semantic, ["围脖","CK"], scenes=["秋冬","保暖"])
        self.assertEqual([p["sample_id"] for p in result["products"]], ["winter","plain"])
        self.assertTrue(result["vector_used"])
        self.assertIn("保暖",self.repo.products.await_args.args[0])

    def test_intent_and_evidence(self):
        plan = product_query("冬天上班路上脖子冷")
        self.assertEqual(plan.categories, ("围巾",))
        self.assertIn("通勤",plan.scenes)
        self.assertIsNone(plan.score(listing("a","冬季手套")))
        self.assertIsNotNone(plan.score(listing("a","纯色围脖")))
        dryer = product_query("HD08 吹风筒")
        self.assertIsNotNone(dryer.score(listing("a","HD08 电吹风")))
        self.assertIsNone(dryer.score(listing("a","HD080 吹风机")))
        self.assertIsNone(product_query("羊绒围脖").score(listing("a","羊毛围巾")))
        self.assertIsNone(product_query("CK 围巾").score(listing("a","BLACK 围脖")))
        self.assertIsNone(product_query(".*").score(listing("a")))
