"""离线课堂。使用项目调研图、内存检查点、本地样本和预设的模型回复。"""
import argparse
import asyncio
import json
from pathlib import Path
import site
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
if (ROOT / "data/agent-deps").is_dir():
    site.addsitedir(str(ROOT / "data/agent-deps"))
sys.path.insert(0, str(ROOT / "backend"))

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from fishhelper.contracts import Sample
from fishhelper.research import build_research_graph
from fishhelper.semantic import reciprocal_rank


class FixtureRepo:
    def __init__(self):
        path = ROOT / "backend/fishhelper/fixtures/dorm-storage.json"
        self.rows = [Sample.model_validate(row) for row in json.loads(path.read_text(encoding="utf-8"))]

    async def samples(self, ids=None, *, mode="demo"):
        assert mode == "demo"
        return [row for row in self.rows if ids is None or row.sample_id in ids]


class ScriptedModel:
    """预设模型的决定。项目代码负责实际的校验、调度和筛选。"""
    def __init__(self, case):
        self.case = case
        self.reviews = 0

    async def complete(self, messages, *, allow_search=False):
        data = json.loads(messages[1]["content"])
        if "eligible_samples" not in data:
            assert "免打孔" in data["clarification"]
            return {"content": json.dumps({
                "category": "宿舍收纳", "search_terms": ["桌边收纳"], "platforms": ["xianyu"],
                "goal": "market_research", "requires_no_drill": True,
            })}
        self.reviews += 1
        ids = [s["sample_id"] for s in data["eligible_samples"]]
        if messages[-1]["role"] == "tool":
            observation = json.loads(messages[-1]["content"])
            print("    工具返回", observation.get("error", observation.get("new_sample_ids")))
        print("    进入评审", ids, "允许补搜", allow_search)
        if allow_search and (self.reviews == 1 or self.case == "budget"):
            term = "床边收纳" if self.reviews == 1 else "门后收纳"
            if self.case == "repeat":
                term = "桌边收纳"
            args = {"terms": [] if self.case == "invalid" else [term], "platform": "xianyu"}
            return {"tool_calls": [{"id": f"demo-{self.reviews}", "type": "function",
                                    "function": {"name": "search_samples", "arguments": json.dumps(args, ensure_ascii=False)}}]}
        if self.case == "bad-ranking":
            return {"content": "invalid JSON"}
        # 故意加入不存在的商品，观察最终报告如何校验 ID。
        return {"content": json.dumps({"ranked_sample_ids": ["imaginary", *ids]})}


async def trace(case):
    graph = build_research_graph(FixtureRepo(), ScriptedModel(case), InMemorySaver(), client=None,
                                 semantic=None, sources={}, source_mode="demo")
    task = str(uuid4())
    config = {"configurable": {"thread_id": task}, "recursion_limit": 20}

    async def run(value):
        async for update in graph.astream(value, config=config, stream_mode="updates"):
            for node, delta in update.items():
                if node == "__interrupt__":
                    print("暂停", delta[0].value["question"])
                elif node == "interpret":
                    intent = delta["intent"]
                    print("interpret", intent["category"] or "品类待确认", "价格", intent.get("sale_price_min"), intent.get("sale_price_max"))
                elif node == "search":
                    print("search", delta["last_tool_result"])
                elif node == "review" and delta.get("last_tool_call"):
                    print("review 请求工具", delta["last_tool_call"]["function"])
                elif node == "review":
                    print("review 排序", delta.get("ranked_sample_ids"))
                else:
                    print(node)

    print("离线演练", case, "· 只使用本地样本和预设回复")
    await run({"task_id": task, "query": "售价30-60之间", "source_mode": "demo"})
    paused = await graph.aget_state(config)
    event, = paused.interrupts
    answer = "宿舍收纳，桌边床边都可以，要求免打孔"
    print("恢复同一任务", answer)
    await run(Command(resume={event.id: answer}))
    final = await graph.aget_state(config)
    report = final.values["report"]
    ids = [c["sample"]["sample_id"] for c in report["candidates"]]
    print("报告 | 搜索轮数", report["search_tool_calls"], "| 评审前", report["reviewed_sample_count"], "| 最终", len(ids))
    for candidate in report["candidates"]:
        row = candidate["sample"]
        print("   ", row["sample_id"], row["title"], row["sample_price_yuan"], candidate["status"], candidate["gaps"])
    for note in report["notes"]:
        print("提示", note)
    assert not final.next and "imaginary" not in ids and "desk-hook-01" not in ids
    assert report["search_tool_calls"] == {"budget": 3, "invalid": 1}.get(case, 2)
    assert len(ids) == {"budget": 6, "invalid": 3, "repeat": 3}.get(case, 5)


def rank_demo(k):
    lexical = ["甲", "乙", "丙"]
    semantic = ["丁", "乙", "甲"]
    fused = reciprocal_rank(lexical, semantic)
    print("独立的 RRF 算例，使用虚构的两份排名。此处 K 只控制融合后的截取数。")
    print("关键词", lexical, "向量", semantic)
    for row in fused:
        score = sum(1 / (60 + ranking.index(row) + 1) for ranking in (lexical, semantic) if row in ranking)
        print(row, f"{score:.7f}")
    print(f"Top {k}", fused[:k])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=["normal", "repeat", "invalid", "budget", "bad-ranking"], default="normal")
    parser.add_argument("--top-k", type=int, choices=range(1, 5), help="单独演示 RRF 排名")
    args = parser.parse_args()
    if args.top_k:
        rank_demo(args.top_k)
    else:
        asyncio.run(trace(args.case))
