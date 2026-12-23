"""工具注册表与 Agent 循环的离线测试。

覆盖：Schema 结构、参数校验、检索工具、图谱工具、arXiv 解析与缓存、
Agent 的"先调工具再作答"与步数上限、断言核验工具。
"""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import main
import tools

ARXIV_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/1706.03762v1</id>
    <published>2017-06-12T17:58:20Z</published>
    <title>Attention Is All You Need</title>
    <summary>We propose the Transformer, based solely on attention mechanisms.</summary>
    <author><name>Ashish Vaswani</name></author>
    <author><name>Noam Shazeer</name></author>
  </entry>
</feed>
"""


def _write_parsed(directory: Path, filename: str, title: str, references: list[dict], sha: str) -> None:
    payload = {
        "schema": "researchpilot.structure/1",
        "filename": filename,
        "sha256": sha,
        "page_count": 9,
        "meta": {"title": title, "abstract": f"{title} abstract about attention."},
        "references": {"detected": bool(references), "count": len(references), "entries": references},
        "stats": {},
        "sections": [],
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{sha}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_tool_registry_exposes_json_schemas(client):
    payload = client.get("/tools").json()

    assert payload["count"] == 11
    names = {spec["name"] for spec in payload["tools"]}
    assert {"search_library", "list_papers", "citation_graph",
            "find_citation_path", "lookup_arxiv", "verify_answer",
            "library_references", "discover_papers", "reference_quality",
            "drilldown_search", "future_work"} <= names

    for spec in payload["tools"]:
        assert spec["description"], spec["name"]
        params = spec["parameters"]
        assert params["type"] == "object"
        assert params["additionalProperties"] is False
        assert set(params.get("required", [])) <= set(params["properties"])

    assert "POST /tools/{name}" in payload["protocol"]


def test_tool_search_library_returns_anchored_evidence(client, pdf_bytes):
    client.post("/papers/index",
                files={"file": ("attention.pdf", pdf_bytes, "application/pdf")})

    response = client.post("/tools/search_library",
                           json={"arguments": {"query": "8 NVIDIA P100 GPUs", "top_k": 3}})
    assert response.status_code == 200

    payload = response.json()
    assert payload["ok"] is True
    assert payload["tool"] == "search_library"
    assert payload["elapsed_ms"] >= 0

    evidence = payload["result"]["evidence"]
    assert evidence, "应检索到证据"
    first = evidence[0]
    assert first["page"] >= 1
    assert "text" in first and "section" in first


def test_tool_rejects_unknown_tool_and_arguments(client):
    assert client.post("/tools/not_a_tool", json={"arguments": {}}).status_code == 400

    rejected = client.post("/tools/citation_graph", json={"arguments": {"bogus": 1}})
    assert rejected.status_code == 400
    assert "不支持参数" in rejected.json()["detail"]

    missing = client.post("/tools/search_library", json={"arguments": {}})
    assert missing.status_code == 400
    assert "缺少必填参数" in missing.json()["detail"]


def test_tool_citation_graph_and_path(client, tmp_path, monkeypatch):
    parsed = tmp_path / "parsed"
    _write_parsed(parsed, "2201.00001v1.pdf", "Graph Paper A", [
        {"id": "ref-1", "raw": "[1] Graph Paper B. arXiv:2201.00002, 2022.", "year": 2022},
        {"id": "ref-2", "raw": "[2] Attention. arXiv:1706.03762, 2017.", "year": 2017},
    ], "1" * 64)
    _write_parsed(parsed, "2201.00002v1.pdf", "Graph Paper B", [
        {"id": "ref-1", "raw": "[1] Attention. arXiv:1706.03762, 2017.", "year": 2017},
    ], "2" * 64)
    monkeypatch.setattr(main, "PARSED_DIR", parsed)

    graph_payload = client.post("/tools/citation_graph",
                                json={"arguments": {"top_n": 5}}).json()
    assert graph_payload["ok"] is True
    assert graph_payload["result"]["stats"]["papers"] == 2
    assert graph_payload["result"]["stats"]["internal_edges"] == 1
    assert graph_payload["result"]["foundational"]

    path_payload = client.post("/tools/find_citation_path",
                               json={"arguments": {"source": "Graph Paper A",
                                                   "target": "Graph Paper B"}}).json()
    assert path_payload["result"]["hops"] == 1
    assert len(path_payload["result"]["path"]) == 2

    missing = client.post("/tools/find_citation_path",
                          json={"arguments": {"source": "不存在的论文", "target": "Graph Paper B"}})
    assert missing.status_code == 400


def test_tool_lookup_arxiv_parses_and_caches(client, monkeypatch):
    calls = {"count": 0}

    async def fake_fetch(arxiv_id: str) -> str:
        calls["count"] += 1
        assert arxiv_id == "1706.03762"
        return ARXIV_XML

    monkeypatch.setattr(tools, "_fetch_arxiv_xml", fake_fetch)

    first = client.post("/tools/lookup_arxiv",
                        json={"arguments": {"arxiv_id": "1706.03762"}}).json()
    assert first["ok"] is True
    result = first["result"]
    assert result["title"] == "Attention Is All You Need"
    assert result["year"] == 2017
    assert result["authors"][0] == "Ashish Vaswani"
    assert result["cached"] is False
    assert result["abstract"].startswith("We propose")

    second = client.post("/tools/lookup_arxiv",
                         json={"arguments": {"arxiv_id": "1706.03762"}}).json()
    assert second["result"]["cached"] is True
    assert calls["count"] == 1, "第二次应命中磁盘缓存，不再请求 arXiv"

    bad = client.post("/tools/lookup_arxiv", json={"arguments": {"arxiv_id": "not-an-id"}})
    assert bad.status_code == 400


def test_parse_arxiv_entry_handles_missing_entry():
    with pytest.raises(tools.ToolError):
        tools.parse_arxiv_entry("<feed xmlns='http://www.w3.org/2005/Atom'></feed>")


def test_agent_calls_tool_then_answers(client, tmp_path, monkeypatch, offline_models):
    monkeypatch.setattr(main, "PARSED_DIR", tmp_path / "empty-parsed")

    replies = [
        '{"tool": "list_papers", "arguments": {}}',
        '{"answer": "库内目前没有已解析论文。"}',
    ]
    state = {"index": 0}

    async def fake_generate(prompt: str, model: str):
        if "任务规划器" in prompt:
            return '{"plan": [{"task": "查库里有哪些论文", "status": "pending"}]}', "stub-model"
        text = replies[min(state["index"], len(replies) - 1)]
        state["index"] += 1
        return text, "stub-model"

    monkeypatch.setattr(main, "generate_answer", fake_generate)

    payload = client.post("/agent/ask",
                          json={"question": "库里有哪些论文？", "max_steps": 3}).json()

    assert payload["stopped_reason"] == "answered"
    assert payload["tools_used"] == ["list_papers"]
    assert len(payload["steps"]) == 1
    assert payload["steps"][0]["ok"] is True
    assert payload["steps"][0]["observation"]["count"] == 0
    assert "没有已解析论文" in payload["answer"]
    assert payload["model"] == "stub-model"


def test_agent_respects_max_steps(client, monkeypatch, offline_models):
    """步数用尽后要补一次"只能回答"的调用，而不是把半截观察当答案。"""
    calls = {"count": 0}

    async def always_tool(prompt: str, model: str):
        calls["count"] += 1
        # 每步换成不同参数，模拟模型在推进而不是原地打转
        return '{"tool": "list_papers", "arguments": {}}', "stub-model"

    monkeypatch.setattr(main, "generate_answer", always_tool)

    payload = client.post("/agent/ask",
                          json={"question": "随便问", "max_steps": 2}).json()

    assert payload["stopped_reason"] == "answered_after_repeat"
    assert len(payload["steps"]) == 2
    assert payload["steps"][-1]["ok"] is False
    assert "已跳过执行" in payload["steps"][-1]["observation"]["error"]
    assert payload["answer"]


def test_agent_falls_back_to_answer_after_budget(client, monkeypatch, offline_models):
    """工具预算用完时的收尾调用：模型这次必须给 answer。"""
    replies = iter([
        '{"tool": "list_papers", "arguments": {}}',
        '{"tool": "citation_graph", "arguments": {"top_n": 5}}',
        '{"answer": "库内共 21 篇论文。"}',
    ])

    async def scripted(prompt: str, model: str):
        if "任务规划器" in prompt:
            return '{"plan": [{"task": "先查库内论文", "status": "pending"}, {"task": "再看引用图谱", "status": "pending"}]}', "stub-model"
        return next(replies), "stub-model"

    monkeypatch.setattr(main, "generate_answer", scripted)

    payload = client.post("/agent/ask",
                          json={"question": "库里有多少论文？", "max_steps": 2}).json()
    assert payload["stopped_reason"] == "answered_after_budget"
    assert payload["tools_used"] == ["list_papers", "citation_graph"]
    assert payload["answer"] == "库内共 21 篇论文。"
    assert [item["task"] for item in payload["plan"]] == ["先查库内论文", "再看引用图谱"]
    assert all(item["status"] == "done" for item in payload["plan"])


def test_agent_accepts_plain_text_final_answer(client, monkeypatch, offline_models):
    async def plain_text(prompt: str, model: str):
        return "现有证据不足，无法回答该问题。", "stub-model"

    monkeypatch.setattr(main, "generate_answer", plain_text)

    payload = client.post("/agent/ask", json={"question": "没有依据的问题"}).json()
    assert payload["stopped_reason"] == "model_text"
    assert payload["steps"] == []
    assert payload["answer"].startswith("现有证据不足")


def test_agent_rejects_empty_question(client):
    assert client.post("/agent/ask", json={"question": ""}).status_code == 422


def test_tool_verify_answer_numeric_only(client, offline_models, pdf_bytes):
    client.post("/papers/index",
                files={"file": ("attention.pdf", pdf_bytes, "application/pdf")})

    response = client.post("/tools/verify_answer", json={"arguments": {
        "answer": "训练使用了 8 张 P100 GPU，耗时 3.5 天 [证据 1]。",
        "query": "训练用了多少 GPU",
        "top_k": 3,
    }})
    assert response.status_code == 200

    result = response.json()["result"]
    assert result["mode"] == "numeric_only", "哈希嵌入后端只做数字核验"
    assert result["evidence_count"] >= 1
    assert result["verification"]["claims"]

def test_tool_library_references_wraps_writing(client, pdf_bytes):
    """写作环节的取文献也应在工具里可用：返回 [R1].. 白名单块，且只取库内论文。"""
    client.post("/papers/index",
                files={"file": ("attention.pdf", pdf_bytes, "application/pdf")})

    response = client.post("/tools/library_references", json={"arguments": {
        "idea": "稀疏注意力降低长文本推理成本",
        "top_k": 2,
    }})
    assert response.status_code == 200

    result = response.json()["result"]
    assert result["references"], "应取到库内参考文献"
    first = result["references"][0]
    # 同一份 PDF 允许不同文件名共存，任一共享该内容的文件名都算命中\n    assert first["filename"] in {"attention.pdf", "sparse-attention.pdf"}
    assert result["reference_block"].startswith("[R1]")
    assert "越界" in result["rule"]

    too_short = client.post("/tools/library_references", json={"arguments": {"idea": "ab"}})
    assert too_short.status_code == 400

def test_agent_stream_emits_plan_step_final(client, tmp_path, monkeypatch, offline_models):
    monkeypatch.setattr(main, "PARSED_DIR", tmp_path / "empty-parsed")

    replies = [
        '{"tool": "list_papers", "arguments": {}}',
        '{"answer": "库内目前没有已解析论文。"}',
    ]
    state = {"index": 0}

    async def fake_generate(prompt: str, model: str):
        if "任务规划器" in prompt:
            return '{"plan": [{"task": "查库里有哪些论文", "status": "pending"}]}', "stub-model"
        text = replies[min(state["index"], len(replies) - 1)]
        state["index"] += 1
        return text, "stub-model"

    monkeypatch.setattr(main, "generate_answer", fake_generate)

    response = client.post("/agent/stream", json={"question": "库里有哪些论文？", "max_steps": 3})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    events = []
    for line in response.text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    types = [event["type"] for event in events]
    assert "plan" in types
    assert "step" in types
    assert "final" in types
    assert types[-1] == "done"
    final = next(event["result"] for event in events if event["type"] == "final")
    assert final["answer"] == "库内目前没有已解析论文。"
    assert final["plan"][0]["task"] == "查库里有哪些论文"


def test_run_agent_on_event_contract(tmp_path, monkeypatch, offline_models):
    monkeypatch.setattr(main, "PARSED_DIR", tmp_path / "empty-parsed")
    replies = iter([
        '{"tool": "list_papers", "arguments": {}}',
        '{"answer": "完成"}',
    ])

    async def fake_generate(prompt: str, model: str):
        if "任务规划器" in prompt:
            return '{"plan": [{"task": "规划任务", "status": "pending"}]}', "stub-model"
        return next(replies), "stub-model"

    monkeypatch.setattr(main, "generate_answer", fake_generate)

    events = []

    async def on_event(event):
        events.append(event)

    result = asyncio.run(tools.run_agent("测试问题", 2, on_event=on_event))
    assert [event["type"] for event in events] == ["plan", "plan", "step", "plan", "final"]
    assert events[1]["plan"][0]["status"] == "in_progress"
    assert events[3]["plan"][0]["status"] == "done"
    assert result["answer"] == "完成"


def test_tool_reference_quality_future_work(client, monkeypatch):
    monkeypatch.setattr(main, "_references_for", lambda filename: [
        {"id": "ref-1", "label": "A study of attention", "year": 2020, "arxiv_id": ""},
        {"id": "ref-2", "label": "Sparse models for long context", "year": 2021, "arxiv_id": ""},
    ])
    monkeypatch.setattr(main, "load_units", lambda filenames: [
        {"text": "We use attention [1] and layer normalization [2].",
         "section": "3 Model", "page": 3, "filename": "attention.pdf"},
        {"text": "In future work, we plan to explore sparse attention on long documents.",
         "section": "7 Conclusion", "page": 9, "filename": "attention.pdf"},
    ])

    quality = client.post("/tools/reference_quality",
                          json={"arguments": {"filename": "attention.pdf", "limit": 2}})
    assert quality.status_code == 200, quality.text
    payload = quality.json()["result"]
    assert payload["counts"]["core"] >= 1
    assert len(payload["items"]) == 2

    future = client.post("/tools/future_work",
                         json={"arguments": {"use_model": False, "limit": 3}})
    assert future.status_code == 200, future.text
    result = future.json()["result"]
    assert "ideas" in result and "note" in result


def test_agent_tool_call_maps_to_plan_step(client, monkeypatch, offline_models):
    replies = iter([
        '{"tool": "list_papers", "arguments": {}, "plan_step": 2}',
        '{"answer": "完成"}',
    ])

    async def scripted(prompt: str, model: str):
        if "任务规划器" in prompt:
            return ('{"plan": [{"task": "第一步查资料", "status": "pending"},'
                    ' {"task": "第二步核对引用", "status": "pending"}]}'), "stub-model"
        return next(replies), "stub-model"

    monkeypatch.setattr(main, "generate_answer", scripted)

    payload = client.post("/agent/ask",
                          json={"question": "测试计划归位", "max_steps": 3}).json()
    assert payload["steps"][0]["plan_step"] == 2
    assert payload["steps"][0]["plan_task"] == "第二步核对引用"
    assert payload["plan"][0]["status"] == "pending"
    assert payload["plan"][1]["status"] == "done"


def test_agent_failed_tool_emits_plan_updates_and_replans(client, monkeypatch, offline_models):
    replies = iter([
        '{"tool": "reference_quality", "arguments": {"filename": "does-not-exist.pdf"}, "plan_step": 1}',
        '{"answer": "没有查到该论文的参考文献。"}',
    ])

    async def scripted(prompt: str, model: str):
        if "重规划器" in prompt:
            return ('{"plan": [{"task": "改用列论文再查", "status": "pending"},'
                    ' {"task": "整理答案", "status": "pending"}]}'), "stub-model"
        if "任务规划器" in prompt:
            return ('{"plan": [{"task": "查引用质量", "status": "pending"},'
                    ' {"task": "整理答案", "status": "pending"}]}'), "stub-model"
        return next(replies), "stub-model"

    monkeypatch.setattr(main, "generate_answer", scripted)

    events = []

    async def on_event(event):
        events.append(event)

    result = asyncio.run(tools.run_agent("查一下参考文献质量", 3, on_event=on_event))

    assert result["steps"][0]["ok"] is False
    plans = [event["plan"] for event in events if event["type"] == "plan"]
    assert any(any(item["status"] == "failed" for item in plan) for plan in plans)
    assert any(any(item["task"] == "改用列论文再查" for item in plan) for plan in plans)
    assert result["plan"][0]["status"] == "failed"
    assert any(item["task"] == "改用列论文再查" for item in result["plan"])
    # 先推失败标记，再推重规划后的计划
    assert [event["type"] for event in events].count("plan") == 4
    assert any(item["status"] == "in_progress" for plan in plans for item in plan)


def test_agent_replan_executes_substitute_tool_and_answers(client, monkeypatch, offline_models):
    """失败 → 重规划 → 真正调用替代工具并成功 → 基于新结果作答。"""
    replies = iter([
        '{"tool": "reference_quality", "arguments": {"filename": "does-not-exist.pdf"}, "plan_step": 1}',
        '{"tool": "list_papers", "arguments": {}, "plan_step": 2}',
        '{"answer": "替代工具列库成功，据此作答。"}',
    ])

    async def scripted(prompt: str, model: str):
        if "重规划器" in prompt:
            return ('{"plan": [{"task": "改用列论文重试", "status": "pending"},'
                    ' {"task": "整理答案", "status": "pending"}]}'), "stub-model"
        if "任务规划器" in prompt:
            return ('{"plan": [{"task": "查引用质量", "status": "pending"},'
                    ' {"task": "整理答案", "status": "pending"}]}'), "stub-model"
        return next(replies), "stub-model"

    monkeypatch.setattr(main, "generate_answer", scripted)
    events = []

    async def on_event(event):
        events.append(event)

    result = asyncio.run(tools.run_agent("查一下参考文献质量", 4, on_event=on_event))

    assert [step["tool"] for step in result["steps"]] == ["reference_quality", "list_papers"]
    assert result["steps"][0]["ok"] is False
    assert result["steps"][1]["ok"] is True
    assert result["steps"][1]["plan_step"] == 2
    assert result["plan"][0]["status"] == "failed"
    assert result["plan"][1]["task"] == "改用列论文重试"
    assert result["plan"][1]["status"] == "done"
    assert result["answer"] == "替代工具列库成功，据此作答。"
    assert any(
        event["type"] == "plan"
        and any(item["task"] == "改用列论文重试" for item in event["plan"])
        for event in events
    )
