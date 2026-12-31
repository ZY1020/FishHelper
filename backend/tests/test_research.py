import asyncio
import json
import os
import sys
import time
import unittest
from datetime import date
from dataclasses import replace
from uuid import uuid4
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi.testclient import TestClient

from fishhelper.app import Settings, create_app, search_links
from fishhelper.crawler import SITES, crawl
from fishhelper.browser_search import listing, permitted_page
from fishhelper.attributes import Extraction, verify
from fishhelper.contracts import IntentBrief, Sample
from fishhelper.deepseek import DeepSeek
from fishhelper.repository import PACKAGE
from fishhelper.research import assess, resolve_window
from fishhelper.sources import GatewaySource, JsonLdSource, collect


class CandidateRulesTest(unittest.TestCase):
    def test_platform_search_links(self):
        report = {"search_keywords": {"1688": ["吹风机"], "xianyu": ["吹风机"]}}
        links = search_links({"status": "completed", "interrupt": None, "report": report})
        self.assertEqual(links["1688"], [{"term": "吹风机", "url":
            "https://s.1688.com/selloffer/offer_search.htm?keywords=%B4%B5%B7%E7%BB%FA"}])
        self.assertEqual(links["xianyu"][0]["url"], "https://www.goofish.com/search?q=%E5%90%B9%E9%A3%8E%E6%9C%BA")
        plan = {"kind": "browser", "platforms": ["1688", "xianyu"], "term": "吹风机"}
        self.assertEqual(search_links({"status": "waiting", "interrupt": plan}), links)
        recovery = {"source_coverage": [{"platform": "1688", "status": "not_read"}],
                    "intent": {"search_terms": ["吹风机"]}}
        self.assertEqual(search_links({"status": "completed", "interrupt": None, "report": recovery}),
                         {"1688": links["1688"]})
        term = "HD08 吹风机 + 护发&速干 #1/2 50%"
        query = urlsplit(SITES["1688"].search_url(term)).query
        self.assertEqual(parse_qs(query, encoding="gbk", errors="strict"), {"keywords": [term]})

    def test_rendered_public_card(self):
        row = listing("xianyu", ("123", "https://www.goofish.com/item?id=123"),
                      "羊毛围巾 #冬季\n¥39.9\n35人想要", ["https://images.example/scarf.jpg"])
        self.assertEqual(row.tags, ["冬季"])
        self.assertEqual(str(row.sample_price_yuan), "39.9")
        split = listing("xianyu", ("123", "https://www.goofish.com/item?id=123"),
                        "针织围巾\n¥\n49\n.90\n46人想要", [])
        self.assertEqual(str(split.sample_price_yuan), "49.90")
        self.assertEqual(split.description_reference, "针织围巾\n¥\n49\n.90\n46人想要")
        self.assertIsNone(row.sales)
        self.assertTrue(permitted_page("1688", "https://s.1688.com/selloffer/offer_search.htm?keywords=test"))
        self.assertFalse(permitted_page("xianyu", "https://www.goofish.com/login"))
        self.assertFalse(permitted_page("xianyu", "https://www.goofish.com.example/search"))

    def test_dynamic_labels_in_model_field_list(self):
        intent = IntentBrief.model_validate({"category": "风扇", "search_terms": ["风扇"],
                                             "requested_fields": ["品牌", "档位", "price", "档位"],
                                             "extra_fields": ["线长", "图片"]})
        self.assertEqual(intent.requested_fields, ["brand", "price", "images"])
        self.assertEqual(intent.extra_fields, ["档位", "线长"])

    def test_evidence_rejects_unquoted_values_and_unrequested_fields(self):
        sample = Sample.model_validate(json.loads((PACKAGE / "fixtures/scarves.json").read_text(encoding="utf8"))[0])
        verify(sample, ["风格", "质保"], Extraction.model_validate({"items": [
            {"field": "风格", "value": "纯色", "quote": "纯色长款"},
            {"field": "销量", "value": "长款", "quote": "纯色长款"},
            {"field": "质保", "value": "1年", "quote": "质保1年"},
        ]}))
        self.assertEqual(list(sample.findings), ["风格"])

    def test_market_window_uses_calendar_months(self):
        intent = IntentBrief(category="围巾", search_terms=["围巾"], goal="market_research",
                             lookback_months=3, requested_fields=["brand", "sales", "specs"])
        window = resolve_window(intent, date(2026, 5, 31))
        self.assertEqual(window.model_dump(mode="json"), {"start": "2026-02-28", "end": "2026-05-31"})

    def test_unknown_margin_and_installation_stay_visible(self):
        samples = [Sample.model_validate(item) for item in json.loads(
            (PACKAGE / "fixtures" / "dorm-storage.json").read_text(encoding="utf-8"),
        )]
        intent = IntentBrief(category="宿舍收纳", search_terms=["宿舍收纳"],
                             requires_no_drill=True, sale_price_min=30, sale_price_max=60, gross_margin_min="0.25")
        candidates = {sample.sample_id: assess(sample, intent) for sample in samples}
        self.assertIsNone(candidates["rack-drill-01"])
        self.assertIsNone(candidates["desk-cabinet-01"])
        self.assertEqual(len(candidates["rack-unknown-01"].gaps), 2)
        self.assertIsNone(candidates["desk-basket-01"].estimated_gross_margin)
        desk_only = intent.model_copy(update={"required_locations": ["桌边"]})
        self.assertIsNone(assess(next(sample for sample in samples if sample.sample_id == "bed-basket-01"), desk_only))

    def test_packaging_and_minimum_order_qualify_margin(self):
        def fixtures(filename):
            return [Sample.model_validate(item) for item in json.loads((PACKAGE / "fixtures" / filename).read_text(encoding="utf-8"))]

        competitor, *_ = fixtures("dorm-storage.json")
        suppliers = fixtures("dorm-suppliers.json")
        intent = IntentBrief(category="桌边收纳", search_terms=["桌边收纳"], fulfillment_cost_yuan=5,
                             purchase_quantity=1, gross_margin_min="0.25")
        blocked = assess(competitor, intent, suppliers)
        self.assertIsNone(blocked.estimated_gross_margin)
        self.assertEqual([item.sample.sample_id for item in blocked.supplier_matches], ["supply-basket-01"])
        allowed = assess(competitor, intent.model_copy(update={"purchase_quantity": 2}), suppliers)
        self.assertEqual(str(allowed.supplier_matches[0].estimated_total_cost_yuan), "20.50")
        self.assertEqual(str(allowed.estimated_gross_margin), "0.4862")


class AuthorizedPageTest(unittest.IsolatedAsyncioTestCase):
    async def test_crawl_stops_at_robots(self):
        def respond(request):
            self.assertEqual(request.url.path, "/robots.txt")
            return httpx.Response(200, text="User-agent: *\nDisallow: /search")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            rows, info = await crawl(client, "xianyu", ["围巾"])
        self.assertFalse(rows)
        self.assertIn("robots.txt", info["issues"][0])
        self.assertEqual(info["requests"], 1)

    async def test_static_pages_and_partial_result(self):
        def respond(request):
            self.assertNotIn("Cookie", request.headers)
            self.assertNotIn("Authorization", request.headers)
            self.assertEqual(request.url.host, "www.goofish.com")
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            if request.url.path == "/search":
                if request.url.params.get("page"):
                    return httpx.Response(200, text='<a href="/item?id=10">重复</a><a href="/item?id=11">详情</a>')
                return httpx.Response(200, text='<a href="/item?id=10&ref=test">详情</a><a href="https://example.org/item?id=88">站外</a><a rel="next" href="?page=2">下一页</a>',
                                      headers={"Set-Cookie": "a=123"})
            if request.url.params["id"] == "10":
                return httpx.Response(200, text='<meta property="og:title" content="围巾"><meta name="description" content="羊毛围巾"><meta name="keywords" content="羊毛,保暖">')
            return httpx.Response(429)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), cookies={"test": "none"}) as client:
            rows, info = await crawl(client, "xianyu", ["围巾"])
        self.assertEqual(info["status"], "partial")
        self.assertEqual(info["pages"], 2)
        self.assertEqual(info["links"], 2)
        self.assertEqual(rows[0].tags, ["羊毛", "保暖"])
        self.assertEqual(rows[0].source_ref, "https://www.goofish.com/item?id=10")
        self.assertIn("429", info["issues"][0])

    async def test_gateway_receives_research_window_and_returns_sales_evidence(self):
        window = {"start": "2026-09-28", "end": "2026-12-28"}
        scope = {"date_range": window, "fields": ["brand", "sales", "specs"]}

        def respond(request):
            self.assertEqual(json.loads(request.content)["research_scope"], scope)
            if request.url.path == "/search":
                return httpx.Response(200, json={"listing_ids": ["scarf-1"]})
            return httpx.Response(200, json={"listing": {"listing_id": "scarf-1",
                "source_url": "https://detail.1688.com/offer/1.html", "observed_at": "2026-12-28T00:00:00Z",
                "title": "围巾测试样本", "description_reference": "围巾规格示例", "brand": "测试品牌",
                "sales": {"window": window, "units": 12, "displayed_text": "累计 80 件"}}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            samples, status = await collect(GatewaySource("1688", "https://connector.example", None), client, ["围巾"], scope)
        self.assertEqual(status, "ok")
        self.assertEqual(samples[0].brand, "测试品牌")
        self.assertEqual(samples[0].sales.units, 12)
        self.assertEqual(samples[0].sales.displayed_text, "累计 80 件")

    async def test_structured_page_collects_only_approved_product_links(self):
        def respond(request):
            if request.url.path == "/search":
                value = {"@type": "ItemList", "itemListElement": [
                    {"item": {"url": "/offer/verified-demo"}}, {"item": {"url": "https://elsewhere.example/item"}},
                ]}
            else:
                self.assertEqual(request.url.path, "/offer/verified-demo")
                value = {"@type": "Product", "name": "桌边菜篮", "description": "样例详情",
                         "offers": {"price": "8.9", "priceCurrency": "CNY"}, "image": ["https://image.example/demo.jpg"]}
            return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(value)}</script>')

        source = JsonLdSource("1688", "https://www.1688.com/search?q={query}", ("www.1688.com",))
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            samples, status = await collect(source, client, ["桌边收纳"])
        self.assertEqual(status, "ok")
        self.assertEqual([str(item.source_ref) for item in samples], ["https://www.1688.com/offer/verified-demo"])
        self.assertEqual(str(samples[0].sample_price_yuan), "8.9")


@unittest.skipUnless(os.getenv("FISHHELPER_TEST_DATABASE_URL"), "requires an isolated PostgreSQL database")
class ResearchIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(os.environ["FISHHELPER_TEST_DATABASE_URL"], "test-token-long-enough-for-local", "test-key")
        self.headers = {"Authorization": f"Bearer {self.settings.api_token}"}

    def mock_deepseek(self, request):
        self.assertEqual(request.url.host, "api.deepseek.com")
        body = json.loads(request.content)
        messages = body["messages"]
        data = json.loads(messages[1]["content"])
        if data.get("query", "").startswith("核对扩展字段"):
            answer = {"category": "风扇", "search_terms": [data["query"].split()[-1]], "goal": "market_research",
                      "platforms": ["1688"], "extra_fields": ["档位", "赠品", "电池容量"]}
        elif "fields" in data:
            answer = {"items": [{"field": "赠品", "value": "收纳袋", "quote": "赠送收纳袋"}]}
        elif data.get("intent", {}).get("category") == "风扇":
            answer = {"ranked_sample_ids": [s["sample_id"] for s in data["eligible_samples"]]}
        elif "query" in data:
            answer = {
                "category": "宿舍收纳", "search_terms": ["桌边收纳"], "sale_price_min": 30,
                "sale_price_max": 60, "requires_no_drill": True, "gross_margin_min": "0.25",
                "clarification_question": None if data["clarification"] else "需要免打孔吗？",
            }
            if data["query"] == "售价30-50之间":
                del answer["sale_price_min"], answer["sale_price_max"]
        elif messages[-1]["role"] != "tool":
            self.assertEqual(body["tools"][0]["function"]["name"], "search_samples")
            return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [{
                "id": "call_local_samples", "type": "function",
                "function": {"name": "search_samples", "arguments": '{"terms":["床边收纳"]}'},
            }]}}]})
        else:
            self.assertEqual(messages[-1]["tool_call_id"], "call_local_samples")
            self.assertIn("bed-basket-01", json.loads(messages[-1]["content"])["new_sample_ids"])
            answer = {"ranked_sample_ids": ["bed-basket-01", "imaginary", "desk-basket-01"]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    def client(self):
        model = DeepSeek(httpx.AsyncClient(transport=httpx.MockTransport(self.mock_deepseek)), "test-key", "deepseek-flash")
        options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
        return TestClient(create_app(self.settings, model_override=model), base_url="http://127.0.0.1:8765",
                          backend_options=options)

    def rpc(self, client, method, params):
        response = client.post("/mcp", headers={**self.headers, "Accept": "application/json, text/event-stream",
                                               "MCP-Protocol-Version": "2025-11-25"},
                               json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertNotIn("error", payload)
        result = payload["result"]
        self.assertFalse(result.get("isError"), result)
        structured = result.get("structuredContent")
        if structured is None:
            return json.loads(result["content"][0]["text"]) if "content" in result else result
        return structured["result"] if set(structured) == {"result"} else structured

    def poll(self, client, task_id):
        for _ in range(50):
            response = client.get(f"/api/research/{task_id}", headers=self.headers)
            self.assertEqual(response.status_code, 200)
            task = response.json()
            if task["status"] not in {"queued", "running"}:
                return task
            time.sleep(0.2)
        self.fail("task remained in progress")

    def test_copy_draft_and_hermes(self):
        key = uuid4().hex[:12]
        def copy_model(request):
            body = json.loads(request.content)
            prompt = json.loads(body["messages"][1]["content"])
            if "listing_examples" in prompt:
                self.assertEqual(len(prompt["listing_examples"]), 1)
                self.assertIn(key, prompt["listing_examples"][0]["title"])
                self.assertTrue(prompt["writing_guidance"])
                result = {"title":"秋冬围巾", "body":"通勤配大衣，周末配针织衫。", "tags":["围巾"]}
            else:
                result = {"category":"围巾", "keywords":[key]}
            return httpx.Response(200, json={"choices":[{"message":{"content":json.dumps(result)}}]})

        self.mock_deepseek = copy_model
        with self.client() as client:
            path = "/api/copy/draft"
            payload = {"query":"为 "+key+" 围巾写文案"}
            self.assertEqual(client.post(path,json=payload).status_code,401)
            self.assertEqual(client.post(path,json={"query":"  "},headers=self.headers).status_code,422)
            item = {"platform":"xianyu", "title":key+" 围巾", "description_reference":"秋冬围巾"}
            sid = client.post("/api/listings",json=item,headers=self.headers).json()["snapshot_id"]
            result = client.post(path,json=payload,headers=self.headers).json()
            self.assertEqual(result["products"][0]["sample_id"], sid)
            self.assertEqual(result["terms"], ["围巾",key])
            selected = self.rpc(client,"tools/call",{"name":"compose_listing_copy",
                                "arguments":{**payload,"sample_id":sid}})
            self.assertTrue(selected["selected"])
            self.assertEqual(selected["body"],result["body"])
            self.assertEqual(client.post(path,json={**payload,"sample_id":"bad"},headers=self.headers).status_code,422)

    def test_browser_search_task(self):
        async def open_search(client, platform, term, direct):
            if term == "围巾":
                return [], {"platform": platform, "rendered": True, "status": "not_read",
                            "sample_count": 0, "issues": ["平台拒绝自动浏览器访问"]}
            self.assertEqual((platform, term), ("1688", "风扇"))
            row = listing("1688", ("105", "https://detail.1688.com/offer/105.html"),
                          "风扇\n赠送收纳袋\n已售30件", [])
            return [row], {"platform": platform, "rendered": True, "pages": 1, "links": 1,
                            "status": "crawled", "sample_count": 1}

        with patch("fishhelper.research.render_search", new=open_search), self.client() as client:
            args = {"query": "核对扩展字段 风扇", "request_id": str(uuid4()), "source_mode": "live",
                    "crawl_platforms": ["xianyu", "1688"], "render_search": True}
            task_id = client.post("/api/research", headers=self.headers, json=args).json()["id"]
            done = self.poll(client, task_id)
            self.assertEqual(done["status"], "completed", done)
            self.assertTrue(done["source_coverage"][0]["rendered"])
            [item] = client.get(f"/api/research/{task_id}/report", headers=self.headers).json()["candidates"]
            self.assertEqual(item["sample"]["source_kind"], "rendered_page")
            self.assertEqual(item["sample"]["sales"]["displayed_text"], "已售30件")
            self.assertEqual(client.post("/api/research", headers=self.headers,
                             json={**args, "render_search": False}).status_code, 409)
            blocked = {**args, "request_id": str(uuid4()), "query": "核对扩展字段 围巾"}
            blocked_id = client.post("/api/research", headers=self.headers, json=blocked).json()["id"]
            done = self.poll(client, blocked_id)
            self.assertEqual(done["status"], "completed", done)
            self.assertEqual(done["candidate_count"], 0)
            self.assertIn("拒绝", done["source_coverage"][0]["issues"][0])
            recent = {t["id"]: t for t in client.get("/api/research", headers=self.headers).json()}
            self.assertTrue(recent[blocked_id]["unread"])
            self.assertFalse(recent[task_id]["unread"])
            self.assertEqual(recent[task_id]["result_count"], 1)

    def test_crawler_graph_persists_only_fresh_pages(self):
        def handler(request):
            if request.url.host == "api.deepseek.com":
                return self.mock_deepseek(request)
            if request.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nAllow: /")
            if request.url.host == "s.1688.com":
                return httpx.Response(200, text='<a href="https://detail.1688.com/offer/10000.html">风扇</a>')
            self.assertEqual(request.url.host, "detail.1688.com")
            return httpx.Response(200, text='<script type="application/ld+json">{"@type":"Product","name":"风扇","description":"赠送收纳袋","material":"铝"}</script>')
        options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
        with TestClient(create_app(self.settings, http_transport=httpx.MockTransport(handler)),
                        base_url="http://127.0.0.1:8765", backend_options=options) as client:
            args = {"query": "核对扩展字段 风扇", "request_id": str(uuid4()), "source_mode": "live",
                    "crawl_platforms": ["1688"]}
            task_id = client.post("/api/research", headers=self.headers, json=args).json()["id"]
            done = self.poll(client, task_id)
            self.assertEqual(done["status"], "completed", done)
            self.assertEqual(done["source_coverage"][0]["status"], "crawled")
            report = client.get(f"/api/research/{task_id}/report", headers=self.headers).json()
            [candidate] = report["candidates"]
            self.assertEqual(candidate["sample"]["source_kind"], "public_page")
            self.assertEqual(candidate["sample"]["specs"]["材质"], "铝")
            self.assertEqual(candidate["sample"]["findings"]["赠品"]["value"], "收纳袋")

    def test_browser_batch_is_scoped_and_resumable(self):
        key = uuid4().hex
        args = {"query": "核对扩展字段 " + key, "request_id": str(uuid4()), "source_mode": "live",
                "browser_platforms": ["xianyu", "1688"]}
        with self.client() as client:
            task_id = client.post("/api/research", headers=self.headers, json=args).json()["id"]
            task = self.poll(client, task_id)
            self.assertEqual(task["interrupt"]["platforms"], ["1688"])
            self.assertEqual(task["interrupt"]["term"], key)
            path = f"/api/research/{task_id}"
            token = task["interrupt"]["id"]
            detect = {"interrupt_id": token, "action": "detect"}
            self.assertEqual(client.post(path+"/window", json=detect).status_code, 401)
            self.assertEqual(client.post(path+"/window", headers=self.headers, json=detect).json(),
                             {"open": False, "pages": []})
            for extra, status in [({"interrupt_id": "stale"}, 409),
                                  ({"action": "open", "platform": "xianyu"}, 422),
                                  ({"action": "open", "platform": "1688", "url": "https://example.org/"}, 422),
                                  ({"action": "collect", "platform": "1688"}, 422)]:
                self.assertEqual(client.post(path+"/window", headers=self.headers,
                                             json={**detect, **extra}).status_code, status)
            self.assertEqual(client.post(path + "/clarification", headers=self.headers,
                             json={"interrupt_id": token, "answer": "继续"}).status_code, 409)
            listing = {"listing_id": "1122", "title": "风扇 " + key, "description_reference": "赠送收纳袋",
                       "observed_at": "2026-12-28T10:00:00Z", "source_url": "https://example.org/offer/1122.html",
                       "sales": {"displayed_text": "已售80件"}, "sample_price_yuan": "39.90"}
            reply = {"interrupt_id": token, "answer": {"1688": {"listings": [listing, listing]}}}
            self.assertEqual(client.post(path+"/browser", json=reply, headers=self.headers).status_code, 422)
            listing["source_url"] = "https://detail.1688.com/offer/1122.html"
            self.assertEqual(client.post(path+"/browser", json=reply, headers=self.headers).status_code, 202)
            finished = self.poll(client, task_id)
            self.assertEqual(finished["status"], "completed", finished)
            report = client.get(path+"/report", headers=self.headers).json()
            self.assertEqual(report["source_coverage"][0]["sample_count"], 1)
            self.assertEqual(report["source_coverage"][0]["status"], "submitted")
            [candidate] = report["candidates"]
            self.assertEqual(candidate["sample"]["source_kind"], "browser")
            self.assertEqual(candidate["sample"]["findings"]["赠品"]["value"], "收纳袋")
            self.assertEqual(candidate["sample"]["sales"]["displayed_text"], "已售80件")
            self.assertEqual(client.post(path+"/window", headers=self.headers, json=detect).status_code, 409)

    def test_prepared_page_review_via_mcp(self):
        with self.client() as client:
            args = {"query": "核对扩展字段 风扇", "source_mode": "live", "browser_platforms": ["1688"]}
            task = self.rpc(client, "tools/call", {"name": "start_research", "arguments": args})
            task = self.poll(client, task["id"])
            self.assertEqual(task["status"], "waiting")
            self.assertEqual(task["interrupt"]["term"], "风扇")
            path = "/api/research/" + task["id"]
            token = task["interrupt"]["id"]
            listing_id = str(uuid4().int)[:24]
            listing = {"listing_id": listing_id, "title": "风扇", "description_reference": "风扇，赠送收纳袋",
                       "observed_at": "2026-12-28T10:00:00Z", "source_url": f"https://detail.1688.com/offer/{listing_id}.html"}
            batch = {"listings": [listing], "page_listing_ids": ["888"]}
            reply = {"interrupt_id": token, "answer": {"1688": batch}}
            self.assertEqual(client.post(path+"/browser", json=reply, headers=self.headers).status_code, 422)
            batch["page_listing_ids"] = [listing_id]
            self.assertEqual(client.post(path+"/browser", json=reply, headers=self.headers).status_code, 202)
            self.assertEqual(self.poll(client, task["id"])["status"], "completed")
            [entry] = client.get(path+"/evidence", headers=self.headers).json()["products"]
            self.assertEqual(entry["competitor"]["source_kind"], "prepared_page")
            self.assertEqual(entry["competitor"]["source_ref"], listing["source_url"])
            sid = entry["competitor"]["snapshot_id"]
            urls = ["https://img.alicdn.com/offer1.jpg", "https://img.alicdn.com/offer2.jpg"]
            with patch("fishhelper.prepared_window.PreparedWindows.run") as fetch:
                self.assertEqual(client.post(path+"/gallery", headers=self.headers,
                                             json={"sample_id":"another"}).status_code, 409)
                self.assertEqual(client.post(path+"/gallery", headers=self.headers,
                                             json={"sample_id":sid, "url":"https://example.org"}).status_code, 422)
                fetch.assert_not_called()
                fetch.return_value = {"open": True}
                self.assertEqual(client.post(path+"/gallery", headers=self.headers,
                                             json={"sample_id":sid, "action":"open"}).json(), {"open": True})
                self.assertEqual(fetch.call_args.args[2].platform, "1688")
                self.assertEqual(fetch.call_args.args[2].action, "open")
                self.assertNotIn("saved_url", fetch.call_args.args[1])
                fetch.return_value = {"image_reference_urls": urls}
                self.assertEqual(client.post(path+"/gallery", headers=self.headers,
                                             json={"sample_id":sid}).status_code, 200)
                self.assertEqual(fetch.call_args.args[1]["saved_url"], listing["source_url"])
                fetch.return_value = {"image_reference_urls": [], "issue":"无相册"}
                self.assertEqual(client.post(path+"/gallery", headers=self.headers,
                                             json={"sample_id":sid}).status_code, 409)
                self.assertEqual(client.post(path+"/gallery", headers=self.headers,
                                             json={"sample_id":sid, "action":"close"}).json(), {"open": False})
            sample = client.get(path+"/report", headers=self.headers).json()["candidates"][0]["sample"]
            self.assertEqual(sample["image_reference_urls"], urls)
            saved = client.get("/api/listings", params={"query": "风扇 "+listing_id}, headers=self.headers).json()
            [target] = saved["items"]
            self.assertEqual(target["sample_id"], sid)
            self.assertEqual(target["image_reference_urls"], urls)
            self.assertEqual(target["findings"]["赠品"]["value"], "收纳袋")
            [entry] = client.get(path+"/evidence", headers=self.headers).json()["products"]
            self.assertEqual(entry["competitor"]["image_origin"], "detail_gallery")
            self.assertEqual([i["url"] for i in entry["competitor"]["image_references"]], urls)

    def test_alias_scene_and_qualifiers_without_embedding_provider(self):
        key = uuid4().hex
        with self.client() as client:
            for title in ["Calvin Klein 围巾 冬季 礼盒装", "CK 围脖", "BLACK 围巾", "CK 手套"]:
                row = {"title": title+" "+key, "platform":"xianyu", "description_reference": title}
                self.assertEqual(client.post("/api/listings", json=row, headers=self.headers).status_code, 201)

            def lookup(query):
                return client.get("/api/listings", params={"query":key+" "+query}, headers=self.headers).json()

            result = lookup("CK 送礼围脖")
            self.assertEqual(result["total"], 2)
            self.assertEqual(result["categories"], ["围巾"])
            self.assertEqual(result["scenes"], ["送礼"])
            self.assertIn("礼盒装", result["items"][0]["title"])
            self.assertEqual(lookup("CK 礼盒装围巾")["total"], 1)
            self.assertEqual(lookup("CK 羊绒围脖")["total"], 0)
            self.assertEqual(lookup("上班路上脖子冷")["total"], 3)

    def test_live_manual_attributes_and_isolation(self):
        key = uuid4().hex
        with self.client() as client:
            item = {"title": "小风扇 " + key, "platform": "1688", "attributes": {"档位": "三档"},
                    "description_reference": "赠送收纳袋"}
            self.assertEqual(client.post("/api/listings", json=item).status_code, 401)
            self.assertEqual(client.post("/api/listings", headers=self.headers, json=item).status_code, 201)
            self.assertEqual(client.get("/api/listings").status_code, 401)
            fresh = client.get("/api/listings", params={"query":key+" 收纳袋"}, headers=self.headers).json()
            self.assertEqual(fresh["total"], 1)
            self.assertEqual(fresh["items"][0]["description_reference"], "赠送收纳袋")
            self.assertIsNone(fresh["items"][0]["task_id"])
            self.assertEqual(fresh["items"][0]["findings"], {})
            self.assertEqual(client.get("/api/listings", params={"offset":-1}, headers=self.headers).status_code, 422)
            for mode in ("live", "demo"):
                args = {"query": "核对扩展字段 " + key, "request_id": str(uuid4()), "source_mode": mode}
                task_id = client.post("/api/research", headers=self.headers, json=args).json()["id"]
                self.assertEqual(self.poll(client, task_id)["status"], "completed")
                data = client.get(f"/api/research/{task_id}/evidence", headers=self.headers).json()
                if mode == "demo":
                    self.assertFalse(data["products"])
                    continue
                self.assertEqual(data["field_coverage"], {"档位": 1, "赠品": 1, "电池容量": 0})
                self.assertEqual(data["products"][0]["competitor"]["findings"]["赠品"]["quote"], "赠送收纳袋")
                self.assertEqual(len(client.get("/api/findings", params={"query": key}, headers=self.headers).json()), 2)
                found = client.get("/api/listings", params={"query":key+" 三档"}, headers=self.headers).json()
                self.assertEqual(found["total"], 1)
                self.assertEqual(found["items"][0]["task_id"], task_id)
                self.assertEqual(found["items"][0]["findings"]["档位"]["value"], "三档")
                facts = self.rpc(client, "tools/call", {"name": "search_knowledge",
                                 "arguments": {"query": key, "product_facts": True}})
                self.assertEqual({f["field_name"] for f in facts}, {"赠品", "档位"})

    def test_price_only_waits_for_product_and_keeps_preferences(self):
        with self.client() as client:
            args = {"query": "售价30-50之间", "request_id": str(uuid4())}
            task_id = client.post("/api/research", headers=self.headers, json=args).json()["id"]
            for reply in ("重点看材质和尺寸", "桌边收纳"):
                task = self.poll(client, task_id)
                self.assertEqual(task["status"], "waiting")
                self.assertEqual(task["intent"]["sale_price_min"], "30")
                self.assertEqual(task["intent"]["sale_price_max"], "50")
                self.assertFalse(task["search_calls"])
                answer = {"interrupt_id": task["interrupt"]["id"], "answer": reply}
                self.assertEqual(client.post(f"/api/research/{task_id}/clarification", headers=self.headers,
                                             json=answer).status_code, 202)
            self.assertEqual(self.poll(client, task_id)["status"], "completed")
            report = client.get(f"/api/research/{task_id}/report", headers=self.headers).json()
            self.assertEqual(report["clarification"], "重点看材质和尺寸；桌边收纳")
            self.assertEqual(report["intent"]["sale_price_max"], "50")
            self.assertIn("specs", report["intent"]["requested_fields"])

    def test_mcp_start_postgres_restart_and_report(self):
        args = {"query": "找 30 到 60 元宿舍收纳，毛利率至少 25%", "request_id": str(uuid4())}
        with self.client() as client:
            self.assertEqual(client.get("/api/knowledge").status_code, 401)
            tools = self.rpc(client, "tools/list", {})["tools"]
            self.assertIn("start_research", {tool["name"] for tool in tools})
            task = self.rpc(client, "tools/call", {"name": "start_research", "arguments": args})
            self.assertIn("id", task, task)
            task_id = task["id"]
            self.assertEqual(client.post("/api/research", headers=self.headers, json=args).json()["id"], task_id)
            waiting = self.poll(client, task_id)
            self.assertEqual(waiting["status"], "waiting", waiting)
        with self.client() as client:
            answer = {"interrupt_id": waiting["interrupt"]["id"], "answer": "需要免打孔"}
            path = f"/api/research/{task_id}/clarification"
            self.assertEqual(client.post(path, headers=self.headers, json=answer).status_code, 202)
            self.assertEqual(client.post(path, headers=self.headers, json=answer).status_code, 202)
            finished = self.poll(client, task_id)
            self.assertEqual(finished["status"], "completed", finished)
            from_mcp = self.rpc(client, "tools/call", {"name": "get_report", "arguments": {"task_id": task_id}})["report"]
            report = client.get(f"/api/research/{task_id}/report", headers=self.headers).json()
            self.assertEqual(from_mcp, report)
            self.assertEqual(report["search_tool_calls"], 2)
            self.assertEqual(report["candidates"][0]["sample"]["sample_id"], "bed-basket-01")
            self.assertTrue(all(row["sample"]["source_ref"].startswith("fishhelper://fixtures/") for row in report["candidates"]))
            self.assertNotIn("imaginary", [row["sample"]["sample_id"] for row in report["candidates"]])
            knowledge = client.get("/api/knowledge", params={"query": "吹风机"}, headers=self.headers).json()
            self.assertEqual(knowledge[0]["section"], "标题与使用场景")
            self.assertTrue(all(item["version"] == 2 for item in knowledge))
            self.assertEqual(knowledge[0]["source_ref"], "fishhelper://fixtures/hair-dryer-copy-example")

    def test_gateway_pairing_semantic_knowledge_and_evidence(self):
        token = uuid4().hex
        platforms = {"xianyu": "www.goofish.com", "1688": "detail.1688.com"}
        source_id = {platform: f"{platform}-{token}" for platform in platforms}

        def provider(request):
            body = json.loads(request.content)
            if request.url.path == "/v1/embeddings":
                return httpx.Response(200, json={"model": body["model"], "data": [
                    {"index": index, "embedding": [1, 0, 0] if "颜色 SKU" in text or "定价一样" in text else [0, 1, 0]}
                    for index, text in enumerate(body["input"])
                ]})
            if request.url.host == "api.deepseek.com":
                data = json.loads(body["messages"][1]["content"])
                answer = {"ranked_sample_ids": [item["sample_id"] for item in data["eligible_samples"] if token in item["title"]]} if "intent" in data else {
                    "category": "桌边收纳", "search_terms": [token], "required_locations": ["桌边"],
                    "sale_price_min": "30", "sale_price_max": "60", "requires_no_drill": True,
                    "purchase_quantity": 2, "fulfillment_cost_yuan": "5.00", "gross_margin_min": "0.25",
                    "extra_fields": ["包装方式"],
                }
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})
            platform = body["platform"]
            self.assertEqual(body["research_scope"]["extra_fields"], ["包装方式"])
            if request.url.path == "/search":
                return httpx.Response(200, json={"listing_ids": [source_id[platform]]})
            self.assertEqual(body["listing_id"], source_id[platform])
            return httpx.Response(200, json={"listing": {
                "listing_id": source_id[platform], "source_url": f"https://{platforms[platform]}/item/{token}",
                "observed_at": "2026-12-28T00:00:00Z", "title": f"桌边收纳篮 {token}",
                "description_reference": "免打孔夹式收纳", "tags": ["桌边收纳"], "no_drill": True,
                "attributes": {"包装方式": "独立盒装"},
                "sample_price_yuan": "39.90" if platform == "xianyu" else "13.00",
                "comparable_specs": {"product_type": f"桌边夹式收纳篮 {token}", "size_mm": [300, 100, 100],
                                     "clamp_range_mm": [10, 40], "units_per_pack": 1},
                "offer": {"min_order_packs": 2, "inbound_shipping_per_pack_yuan": "2.50"} if platform == "1688" else None,
                "image_reference_urls": ["https://images.example/demo.png"],
            }})

        settings = replace(self.settings, source_mode="live", embedding_url="https://embeddings.example/v1/embeddings",
                           embedding_model=f"test-{token}", embedding_dimensions=3,
                           sources=tuple(GatewaySource(platform, "https://connector.example", None) for platform in platforms))
        options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
        with TestClient(create_app(settings, http_transport=httpx.MockTransport(provider)),
                        base_url="http://127.0.0.1:8765", backend_options=options) as client:
            task = self.rpc(client, "tools/call", {"name": "start_research", "arguments": {"query": "验收双平台搜索"}})
            task_id = task["id"]
            self.assertEqual(self.poll(client, task_id)["status"], "completed")
            task_url = f"/api/research/{task_id}"
            report = client.get(f"{task_url}/report", headers=self.headers).json()
            self.assertEqual(report["source_mode"], "live")
            self.assertEqual({source["platform"]: source["status"] for source in report["source_coverage"]},
                             {"xianyu": "ok", "1688": "ok"})
            [candidate] = report["candidates"]
            self.assertEqual(candidate["sample"]["listing_id"], source_id["xianyu"])
            [offer] = candidate["supplier_matches"]
            self.assertEqual(offer["sample"]["listing_id"], source_id["1688"])
            self.assertEqual(offer["estimated_gross_margin"], "0.4862")
            evidence = client.get(f"{task_url}/evidence", headers=self.headers).json()
            [product] = evidence["products"]
            self.assertEqual(product["suppliers"][0]["listing"]["findings"]["包装方式"]["value"], "独立盒装")
            self.assertEqual(product["competitor"]["snapshot_id"], candidate["sample"]["sample_id"])
            self.assertEqual(product["competitor"]["matched_terms"], [token])
            self.assertEqual(product["suppliers"][0]["listing"]["image_references"],
                             [{"url": "https://images.example/demo.png", "usage": "reference"}])
            self.assertEqual(self.rpc(client, "tools/call", {"name": "get_product_evidence", "arguments": {"task_id": task_id}}), evidence)
            for _ in range(40):
                result = client.get("/api/knowledge", params={"query": "定价一样怎么排"}, headers=self.headers).json()
                if result:
                    self.assertEqual(result[0]["section"], "颜色 SKU 与价格")
                    break
                time.sleep(0.25)
            else:
                self.fail("semantic index did not recall the SKU knowledge chunk")
