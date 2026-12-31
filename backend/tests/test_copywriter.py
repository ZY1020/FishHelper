"""Copywriting uses only local fixtures, local vectors and a stubbed model."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from fishhelper.copywriter import CopyRequest, DraftInputError, build_copy_graph, generate_copy
from fishhelper.deepseek import ModelOutputInvalid
from fishhelper.local_vectors import LocalTextVectors


def output(**fields):
    return {"content":json.dumps(fields, ensure_ascii=False)}


class DraftTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.model = SimpleNamespace(complete=AsyncMock())
        self.semantic = SimpleNamespace(provider=LocalTextVectors())
        self.repo = object()
        self.graph = build_copy_graph(self.repo, self.model, self.semantic)
        self.intent = output(category="围巾", keywords=["某品牌"])
        self.copy = output(title="通勤围巾", body="配一件深色大衣，换个围法就能换种穿搭。", tags=["#围巾","围巾"])
        self.phone = "18" + "0" * 9
        self.context = {"products":[{"sample_id":"x", "title":"冬季围巾", "platform":"xianyu",
                        "description_reference":f"围巾，联系 {self.phone}\n¥\n49\n.90",
                        "source_ref":"https://www.goofish.com/item?id=123"}],
                        "references":[{"section":"标题", "guidance":"围绕商品写标题"}],"vector_used":True}
        self.request = CopyRequest(query="给我构造一份某围巾的文案")
        mocked = patch("fishhelper.copywriter.retrieve_copy_context", return_value=self.context)
        self.retrieve = mocked.start()
        self.addCleanup(mocked.stop)

    async def test_unpinned(self):
        self.model.complete.side_effect = [self.intent,self.copy]
        draft = await generate_copy(self.graph, self.request)
        self.retrieve.assert_awaited_once_with(self.repo, self.semantic, ["围巾"], sample_id=None)
        self.assertEqual(draft["retrieval"],"local_vector")
        self.assertEqual(draft["tags"],["围巾"])
        self.assertTrue(draft["checks"])
        self.assertEqual(draft["products"][0]["source_ref"],self.context["products"][0]["source_ref"])
        payload = self.model.complete.await_args.args[0][1]["content"]
        self.assertIn("冬季围巾",payload)
        self.assertIn("围绕商品写标题",payload)
        for token in (self.phone,"49","https://"):
            self.assertNotIn(token,payload)

    async def test_scene_hints_are_separate_from_brand_requirements(self):
        self.model.complete.side_effect = [output(category="围脖", keywords=["CK","保暖","羊绒"],
                                                  scenes=["送礼","地铁"]), self.copy]
        draft = await generate_copy(self.graph, CopyRequest(query="帮我写 CK 围脖文案，地铁通勤保暖"))
        self.assertEqual(draft["terms"], ["围脖","CK"])
        self.assertIn("通勤", draft["scenes"])
        self.assertIn("保暖", self.retrieve.await_args.kwargs["scenes"])
        self.assertNotIn("送礼", draft["scenes"])

    async def test_invalid_request_or_missing_product(self):
        with self.assertRaises(ValidationError):
            CopyRequest(query=" \n ")
        self.model.complete.return_value = output(category="")
        with self.assertRaisesRegex(DraftInputError, "商品"):
            await generate_copy(self.graph, CopyRequest(query="帮我写一个"))
        self.retrieve.assert_not_awaited()
        self.retrieve.side_effect = ValueError()
        with self.assertRaisesRegex(DraftInputError, "重新"):
            await generate_copy(self.graph, CopyRequest(query="写文案",sample_id="expired"))

    async def test_selected_never_switches_to_related_sku(self):
        self.model.complete.return_value = self.copy
        draft = await generate_copy(self.graph, CopyRequest(query="写文案",sample_id="x"))
        self.model.complete.assert_awaited_once()
        self.assertTrue(draft["selected"])
        with self.assertRaises(DraftInputError):
            await generate_copy(self.graph, CopyRequest(query="写文案",sample_id="other"))

    async def test_failed_guard_repairs_once_and_stops(self):
        for body in ["只要49元包邮","准备上架前会核对清楚尺寸","颜色和材质还没定","长款设计方便垂搭"]:
            self.model.complete.side_effect = [self.intent, output(title="围巾",body=body),self.copy]
            self.assertEqual((await generate_copy(self.graph,self.request))["title"],"通勤围巾")
        self.model.complete.side_effect = [self.intent,output(title="围巾",body="保真"),output(title="围巾",body="保真")]
        with self.assertRaises(ModelOutputInvalid):
            await generate_copy(self.graph,self.request)

    async def test_no_product_is_honest(self):
        self.retrieve.return_value = {"products":[],"references":[],"vector_used":False}
        self.model.complete.side_effect = [self.intent,self.copy]
        result = await generate_copy(self.graph,self.request)
        self.assertEqual(result["products"],[])
        self.assertEqual(result["retrieval"],"keyword")
