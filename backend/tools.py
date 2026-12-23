"""带 JSON Schema 的工具注册表，以及"模型自选调用工具"的有界循环。

设计目标：把已有的检索（qa/main）、引用图谱（citation_graph）、arXiv 元数据抓取
封装成**模型可以直接调用**的工具，并让调用过程可观测（每一步都留痕）。

- `TOOL_SPECS`：每个工具的 JSON Schema（type/properties/required/additionalProperties）
- `invoke(name, arguments)`：统一执行入口，返回 ok/result/elapsed_ms/error
- `run_agent(question, ...)`：用 DeepSeek 走"返回 JSON 决定调哪个工具"的协议，
  最多 max_steps 步，每步的结果作为观察喂回；解析失败按最终答案处理
"""

from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

MAX_OBSERVATION_CHARS = 1600
DEFAULT_MAX_STEPS = 4
MAX_STEPS_LIMIT = 6
ARXIV_NS = {"atom": "http://www.w3.org/2005/Atom"}


class ToolError(Exception):
    """工具参数或执行错误（会被翻译成 400/422 返回给调用方）。"""


# ------------------------------------------------------------------ Schema


def _schema(properties: dict[str, dict], required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


TOOL_SPECS: list[dict] = [
    {
        "name": "search_library",
        "description": "在已入库论文里做混合检索（向量+BM25+锚点加权），返回带页码/章节的证据片段。",
        "parameters": _schema(
            {
                "query": {"type": "string", "description": "检索问题，中英文均可"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 4},
                "filename": {"type": "string", "description": "只在这一篇论文里检索（可选）"},
            },
            ["query"],
        ),
    },
    {
        "name": "list_papers",
        "description": "列出库内论文及其元信息（标题、年份、arXiv 编号、页数、章节数、参考文献条数）。",
        "parameters": _schema({}),
    },
    {
        "name": "citation_graph",
        "description": "看库内引用图谱：边数、库内互引、共被引强对，以及按 PageRank/入度/共被引加权的基石论文。",
        "parameters": _schema(
            {"top_n": {"type": "integer", "minimum": 3, "maximum": 30, "default": 10}}
        ),
    },
    {
        "name": "find_citation_path",
        "description": "在引用图上找两篇论文之间的最短引用路径（谁影响了谁、隔了几跳）。",
        "parameters": _schema(
            {
                "source": {"type": "string", "description": "起点论文标题或 arXiv 编号"},
                "target": {"type": "string", "description": "终点论文标题或 arXiv 编号"},
            },
            ["source", "target"],
        ),
    },
    {
        "name": "lookup_arxiv",
        "description": "按 arXiv 编号查元信息（标题、作者、年份、摘要），用于核对库外文献。",
        "parameters": _schema(
            {"arxiv_id": {"type": "string", "pattern": r"^\d{4}\.\d{4,5}$"}},
            ["arxiv_id"],
        ),
    },
    {
        "name": "verify_answer",
        "description": "对一段答案做断言级核验：重新检索证据，逐句给出支持度与四态结论。",
        "parameters": _schema(
            {
                "answer": {"type": "string", "description": "待核验的答案文本"},
                "query": {"type": "string", "description": "生成该答案时的问题"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 8, "default": 4},
            },
            ["answer", "query"],
        ),
    },
    {
        "name": "library_references",
        "description": "按写作主题从库内论文挑参考文献并装配成 [R1]..[Rn] 白名单块（无幻觉写作的取文献环节）。",
        "parameters": _schema(
            {
                "idea": {"type": "string", "description": "写作主题 / idea"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
            },
            ["idea"],
        ),
    },
    {
        "name": "discover_papers",
        "description": "读「找新论文」feed：最近抓取的 arXiv 论文按相关性/时效/开源代码打分的推荐与理由（含 GitHub 核实状态、引用质量线索）。",
        "parameters": _schema(
            {"limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5}}
        ),
    },
    {
        "name": "reference_quality",
        "description": "看某篇库内论文的参考文献含金量：核心/一般/应付式/未被正文引用四档、分数、首次引用原句与页码。",
        "parameters": _schema(
            {
                "filename": {"type": "string", "description": "库内论文文件名"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 40, "default": 10},
            },
            ["filename"],
        ),
    },
    {
        "name": "drilldown_search",
        "description": "拿某篇论文的核心参考文献标题去 arXiv 检索原文：返回命中 / 已有编号 / 未找到，供进一步确认入库。",
        "parameters": _schema(
            {
                "filename": {"type": "string", "description": "库内论文文件名"},
                "max_refs": {"type": "integer", "minimum": 1, "maximum": 8, "default": 3},
            },
            ["filename"],
        ),
    },
    {
        "name": "future_work",
        "description": "抽取库内论文的 Future Work，并与更晚论文比对：较强解决证据 / 部分相关后续 / 当前文献库未发现解决证据。",
        "parameters": _schema(
            {
                "use_model": {"type": "boolean", "description": "是否让模型归纳候选句（默认 false，确定性抽取更快）", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 15, "default": 8},
            }
        ),
    },
]

SPEC_BY_NAME = {spec["name"]: spec for spec in TOOL_SPECS}


# ------------------------------------------------------------------ 工具实现


def _main():
    """延迟导入，避免与 main 形成循环依赖。"""
    import main

    return main


async def tool_search_library(query: str, top_k: int = 4, filename: str | None = None) -> dict:
    main = _main()
    query = (query or "").strip()
    if not query:
        raise ToolError("query 不能为空。")

    filenames = [filename] if filename else None
    retrieved = await main.hybrid_retrieve(query, filenames, top_k=max(1, min(int(top_k), 10)))
    units = retrieved.get("units") or []

    evidence = []
    for index, unit in enumerate(units, start=1):
        evidence.append({
            "id": index,
            "title": unit.get("title") or "",
            "filename": unit.get("filename") or "",
            "anchor_type": unit.get("anchor_type") or "paragraph",
            "section": unit.get("section") or "",
            "page": unit.get("page"),
            "ref": unit.get("ref") or "",
            "text": (unit.get("text") or "")[:800],
        })
    return {
        "query": query,
        "evidence": evidence,
        "vector_count": retrieved.get("vector_count"),
        "lexical_count": retrieved.get("lexical_count"),
        "intents": retrieved.get("intents"),
    }


async def tool_list_papers() -> dict:
    main = _main()
    import citation_graph

    papers = citation_graph.load_papers(main.PARSED_DIR)
    return {
        "count": len(papers),
        "papers": [
            {
                "filename": paper.filename,
                "title": paper.title,
                "year": paper.year,
                "arxiv_id": paper.arxiv_id,
                "pages": paper.page_count,
                "references": len(paper.references),
                "references_with_arxiv": sum(1 for item in paper.references if item.get("arxiv_id")),
            }
            for paper in papers
        ],
    }


async def tool_citation_graph(top_n: int = 10) -> dict:
    main = _main()
    import citation_graph

    papers = citation_graph.load_papers(main.PARSED_DIR)
    graph = citation_graph.build_graph(papers)
    analysis = citation_graph.analyze(graph, top_n=max(3, min(int(top_n), 30)))
    return {
        "stats": analysis["stats"],
        "foundational_criterion": analysis.get("foundational_criterion"),
        "foundational": analysis["foundational"],
        "co_citation": analysis["co_citation"],
        "weights": citation_graph.FOUNDATIONAL_WEIGHTS,
    }


def _resolve_node(graph, needle: str) -> str:
    needle = (needle or "").strip()
    if not needle:
        raise ToolError("source/target 不能为空。")

    if needle in graph:
        return needle
    lowered = needle.lower()
    for node, attrs in graph.nodes(data=True):
        for field in ("title", "label", "arxiv_id", "filename"):
            value = str(attrs.get(field) or "")
            if value and (lowered in value.lower() or value.lower() in lowered):
                return node
    raise ToolError(f"图里找不到与「{needle}」匹配的论文。")


async def tool_find_citation_path(source: str, target: str) -> dict:
    main = _main()
    import citation_graph
    import networkx as nx

    papers = citation_graph.load_papers(main.PARSED_DIR)
    graph = citation_graph.build_graph(papers)
    if graph.number_of_nodes() == 0:
        raise ToolError("库内还没有可用于建图的论文。")

    left = _resolve_node(graph, source)
    right = _resolve_node(graph, target)
    undirected = graph.to_undirected()

    if left == right:
        return {"source": source, "target": target, "path": [graph.nodes[left].get("label")],
                "hops": 0, "note": "起点与终点是同一篇论文。"}

    try:
        path = nx.shortest_path(undirected, left, right)
    except nx.NetworkXNoPath:
        return {"source": source, "target": target, "path": None, "hops": None,
                "note": "两篇论文在当前引用图上不连通。"}

    return {
        "source": source,
        "target": target,
        "hops": len(path) - 1,
        "path": [graph.nodes[node].get("label") or node for node in path],
    }


def _arxiv_cache_path(arxiv_id: str) -> Path:
    main = _main()
    return main.DATA_DIR / "cache" / "arxiv" / f"{arxiv_id}.json"


async def _fetch_arxiv_xml(arxiv_id: str) -> str:
    url = "https://export.arxiv.org/api/query"
    async with httpx.AsyncClient(timeout=25, headers={"User-Agent": "ResearchPilot/0.6"}) as client:
        response = await client.get(url, params={"id_list": arxiv_id, "max_results": 1})
    response.raise_for_status()
    return response.text


def parse_arxiv_entry(xml_text: str) -> dict:
    """解析 arXiv Atom 响应，抽出标题/作者/年份/摘要。"""
    root = ET.fromstring(xml_text)
    entry = root.find("atom:entry", ARXIV_NS)
    if entry is None:
        raise ToolError("arXiv 响应里没有 entry（编号可能不存在）。")

    title = " ".join((entry.findtext("atom:title", default="", namespaces=ARXIV_NS) or "").split())
    summary = " ".join((entry.findtext("atom:summary", default="", namespaces=ARXIV_NS) or "").split())
    published = entry.findtext("atom:published", default="", namespaces=ARXIV_NS) or ""
    authors = [
        " ".join((node.findtext("atom:name", default="", namespaces=ARXIV_NS) or "").split())
        for node in entry.findall("atom:author", ARXIV_NS)
    ]
    return {
        "title": title,
        "authors": [name for name in authors if name][:8],
        "year": int(published[:4]) if published[:4].isdigit() else None,
        "published": published,
        "abstract": summary[:1200],
        "arxiv_id": (entry.findtext("atom:id", default="", namespaces=ARXIV_NS) or "").rstrip("/").split("/")[-1],
    }


async def tool_lookup_arxiv(arxiv_id: str) -> dict:
    if not re.fullmatch(r"\d{4}\.\d{4,5}", arxiv_id or ""):
        raise ToolError("arxiv_id 形如 1706.03762。")

    cache = _arxiv_cache_path(arxiv_id)
    if cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            cached["cached"] = True
            return cached
        except (OSError, json.JSONDecodeError):
            pass

    try:
        xml_text = await _fetch_arxiv_xml(arxiv_id)
        payload = parse_arxiv_entry(xml_text)
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001  网络/解析失败给出可读错误
        raise ToolError(f"arXiv 查询失败：{exc}") from exc

    payload["cached"] = False
    payload["source"] = "export.arxiv.org"
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return payload


async def tool_verify_answer(answer: str, query: str, top_k: int = 4) -> dict:
    main = _main()
    import embedding
    import qa

    answer = (answer or "").strip()
    query = (query or "").strip()
    if not answer:
        raise ToolError("answer 不能为空。")
    if not query:
        raise ToolError("query 不能为空（核验需要重新检索证据）。")

    retrieved = await main.hybrid_retrieve(query, None, top_k=max(1, min(int(top_k), 8)))
    units = retrieved.get("units") or []
    evidence_texts = {index: unit.get("text") or "" for index, unit in enumerate(units, start=1)}
    locations = {
        index: f"{unit.get('section') or ''} · 第 {unit.get('page')} 页"
        for index, unit in enumerate(units, start=1)
    }

    info = await embedding.detect()
    semantic = info.get("backend") == "ollama"

    report = await qa.verify_claims(
        answer, evidence_texts, main.embed_texts,
        evidence_locations=locations, semantic=semantic,
    )
    return {
        "mode": "semantic" if semantic else "numeric_only",
        "evidence_count": len(units),
        "verification": report,
    }


async def tool_library_references(idea: str, top_k: int = 3) -> dict:
    """写作环节的"取文献"：从库内论文挑参考文献并装配成 [R1]..[Rn] 白名单块。

    只做检索与装配，不调用模型——生成留给 Agent 主循环，避免工具内部再嵌套一次生成。
    """
    main = _main()
    import writing

    idea = (idea or "").strip()
    if len(idea) < 4:
        raise ToolError("idea 至少 4 个字符。")

    top_k = max(1, min(int(top_k), 10))
    retrieved = await main.hybrid_retrieve(idea, None, top_k=max(top_k * 3, 8))
    units = retrieved.get("units") or []

    references: list[dict] = []
    seen: set[str] = set()
    for unit in units:
        name = unit.get("filename")
        if not name or name in seen:
            continue
        seen.add(name)
        references.append(main.library_reference(unit, len(references) + 1))
        if len(references) >= top_k:
            break

    if not references:
        raise ToolError("库内没有与 idea 相关的论文，无法生成参考文献白名单。")

    return {
        "idea": idea,
        "references": references,
        "reference_block": writing.build_reference_block(references),
        "rule": "写作时只能引用这些编号；越界编号会被写作接口的校验拦下。",
    }


async def tool_discover_papers(limit: int = 5) -> dict:
    """读 feed：复用「找新论文」的推荐打分与理由，不重复实现。"""
    main = _main()
    try:
        payload = await main.feed_list(limit=max(1, min(int(limit), 20)))
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"读取推荐失败：{getattr(exc, 'detail', None) or exc}") from exc

    items = payload.get("items") or []
    return {
        "count": payload.get("count", len(items)),
        "items": [
            {
                "arxiv_id": item.get("arxiv_id"),
                "title": item.get("title"),
                "score": item.get("score"),
                "reason": item.get("reason"),
                "github_url": item.get("github_url") or "",
                "github_status": item.get("github_status") or "",
                "published": item.get("published") or "",
            }
            for item in items[:max(1, min(int(limit), 20))]
        ],
        "weights": payload.get("weights"),
        "auto_refresh": payload.get("auto_refresh"),
        "note": payload.get("note"),
    }


async def tool_reference_quality(filename: str, limit: int = 10) -> dict:
    """引用含金量：复用 /papers/reference-quality 的计算。"""
    main = _main()
    filename = (filename or "").strip()
    if not filename:
        raise ToolError("filename 不能为空。")
    try:
        payload = await main.paper_reference_quality(filename=filename)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"引用质量查询失败：{getattr(exc, 'detail', None) or exc}") from exc

    items = payload.get("items") or payload.get("references") or []
    keep = max(1, min(int(limit), 40))
    return {
        "filename": filename,
        "counts": payload.get("counts") or payload.get("summary"),
        "items": items[:keep],
        "note": payload.get("note") or "四档标签由确定性规则统计，附最早引用原句与页码。",
    }


async def tool_drilldown_search(filename: str, max_refs: int = 3) -> dict:
    """按参考文献标题检索 arXiv：复用 /papers/drilldown。"""
    main = _main()
    filename = (filename or "").strip()
    if not filename:
        raise ToolError("filename 不能为空。")
    try:
        payload = await main.paper_drilldown(
            main.DrillDownRequest(filename=filename, max_refs=max(1, min(int(max_refs), 8)))
        )
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"下钻检索失败：{getattr(exc, 'detail', None) or exc}") from exc
    return payload


async def tool_future_work(use_model: bool = False, limit: int = 8) -> dict:
    """Future Work：复用 /graph/future-work（默认确定性抽取，可选模型归纳）。"""
    main = _main()
    try:
        payload = await main.graph_future_work(
            main.FutureWorkRequest(filenames=[], use_model=bool(use_model))
        )
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Future Work 分析失败：{getattr(exc, 'detail', None) or exc}") from exc

    ideas = payload.get("ideas") or []
    keep = max(1, min(int(limit), 15))
    return {
        "count": payload.get("count", len(ideas)),
        "method": payload.get("method"),
        "ideas": ideas[:keep],
        "note": payload.get("note"),
    }


HANDLERS: dict[str, Callable[..., Awaitable[dict]]] = {
    "search_library": tool_search_library,
    "list_papers": tool_list_papers,
    "citation_graph": tool_citation_graph,
    "find_citation_path": tool_find_citation_path,
    "lookup_arxiv": tool_lookup_arxiv,
    "verify_answer": tool_verify_answer,
    "library_references": tool_library_references,
    "discover_papers": tool_discover_papers,
    "reference_quality": tool_reference_quality,
    "drilldown_search": tool_drilldown_search,
    "future_work": tool_future_work,
}


def list_tools() -> list[dict]:
    return [dict(spec) for spec in TOOL_SPECS]


async def invoke(name: str, arguments: dict | None = None) -> dict:
    """执行一个工具，返回统一的 ok/result/elapsed_ms 结构。"""
    handler = HANDLERS.get(name)
    if handler is None:
        raise ToolError(f"未知工具：{name}")

    arguments = arguments or {}
    spec = SPEC_BY_NAME[name]
    allowed = set(spec["parameters"]["properties"])
    unknown = set(arguments) - allowed
    if unknown:
        raise ToolError(f"{name} 不支持参数：{', '.join(sorted(unknown))}")
    for field in spec["parameters"].get("required", []):
        if arguments.get(field) in (None, ""):
            raise ToolError(f"{name} 缺少必填参数：{field}")

    started = time.perf_counter()
    result = await handler(**arguments)
    return {
        "ok": True,
        "tool": name,
        "arguments": arguments,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "result": result,
    }


# ------------------------------------------------------------------ Agent 循环

AGENT_SYSTEM_PROMPT = """你是 ResearchPilot 的科研助手，可以使用下面的工具来回答用户问题。

工具清单（JSON Schema）：
{tools}

调用规则：
1. 只能用清单里的工具；需要外部信息时先调用工具，不要凭空作答。
2. 每一步只输出一个 JSON 对象，二选一：
   - 调用工具：{{"tool": "工具名", "arguments": {{...}}, "plan_step": 1}}
   - 给出最终答案：{{"answer": "中文回答，含 [证据 N] 或论文标题引用"}}
3. 不要输出 JSON 以外的任何文字，不要嵌套代码块。
4. 证据不足时直接说"现有证据不足"，不要编造。
5. 同一工具不要用相同参数重复调用；观察已经够回答时，立刻给出 answer。
6. 剩余步数见下方"本轮状态"，预算用完前必须收尾。
7. 调用工具时必须带 plan_step（0 不是合法值，对应"研究计划"里的第几步，从 1 开始）；执行轨迹会按这个编号归到计划的某一步。

已经执行过的步骤与观察：
{history}
"""


def _parse_action(text: str) -> dict | None:
    """从模型输出里抠出第一个 JSON 对象（容忍代码块与前后废话）。"""
    if not text:
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S)

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(cleaned[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _history_text(steps: list[dict]) -> str:
    if not steps:
        return "（还没有执行任何工具）"
    lines = []
    for index, step in enumerate(steps, start=1):
        observation = json.dumps(step.get("observation"), ensure_ascii=False)
        if len(observation) > MAX_OBSERVATION_CHARS:
            observation = observation[:MAX_OBSERVATION_CHARS] + "…（已截断）"
        lines.append(f"{index}. 调用 {step['tool']}({json.dumps(step['arguments'], ensure_ascii=False)}) "
                     f"→ {observation}")
    return "\n".join(lines)


def _repeated_call(steps: list[dict], tool_name: str, arguments: dict) -> bool:
    """同一工具 + 同样参数连续出现两次，说明模型在原地打转。"""
    if not steps:
        return False
    last = steps[-1]
    return last["tool"] == tool_name and last["arguments"] == arguments


async def _final_answer_without_tools(main, question: str, steps: list[dict],
                                      tools_text: str, resolved_model: str) -> tuple[str, str]:
    """步数用尽后补一次"只能回答"的调用，避免把半截观察当答案交出去。"""
    prompt = AGENT_SYSTEM_PROMPT.format(tools=tools_text, history=_history_text(steps))
    prompt += (
        f"\n\n本轮状态：工具预算已用完（共 {len(steps)} 步）。"
        f"\n用户问题：{question}\n"
        "现在禁止再调用工具，只能基于上面的观察给出最终答案，"
        "输出 {\"answer\": \"...\"}；证据不足就明说不足。"
    )
    text, model = await main.generate_answer(prompt, resolved_model)
    action = _parse_action(text)
    if action and isinstance(action.get("answer"), str):
        return action["answer"].strip(), model
    return text.strip(), model


PLAN_SYSTEM_PROMPT = """你是科研任务规划器。根据用户问题与可用工具，先给出 3-6 步的执行计划。
只输出 JSON，格式为：{{"plan": [{{"task": "一句话任务", "status": "pending"}}, ...]}}
规则：
1. 每步一句话中文，不超过 20 字；
2. 不要输出 JSON 以外的任何文字；
3. 计划要覆盖"先查资料再作答"，最后一步一般是整理答案。

可用工具：{tool_names}
用户问题：{question}
"""

DEFAULT_PLAN = [
    "理解问题与库内已有资料",
    "按需调用工具检索或分析",
    "整理答案并核对证据",
]


def _plan_text(plan: list[dict]) -> str:
    return "\n".join(
        f"{index}. [{item.get('status', 'pending')}] {item.get('task', '')}"
        for index, item in enumerate(plan, start=1)
    )


async def _make_plan(main, question: str, tools_text: str, resolved_model: str,
                     max_steps: int = 6) -> list[dict]:
    """调用模型生成任务计划；失败/格式不对时退回三步默认计划。"""
    limit = max(1, min(int(max_steps), MAX_STEPS_LIMIT))
    tool_names = "、".join(spec["name"] for spec in list_tools())
    prompt = PLAN_SYSTEM_PROMPT.format(tool_names=tool_names, question=question)
    try:
        text, _ = await main.generate_answer(prompt, resolved_model)
    except Exception:  # noqa: BLE001  规划失败不阻塞主循环
        text = ""
    action = _parse_action(text)
    entries = action.get("plan") if isinstance(action, dict) else None
    plan: list[dict] = []
    if isinstance(entries, list):
        for entry in entries[:limit]:
            if isinstance(entry, dict):
                task = str(entry.get("task") or entry.get("step") or "").strip()
            else:
                task = str(entry).strip()
            if task:
                plan.append({"task": task[:60], "status": "pending"})
    if not plan:
        plan = [{"task": item, "status": "pending"} for item in DEFAULT_PLAN]
    return plan


REVISE_SYSTEM_PROMPT = """你是科研任务的重规划器。前面的计划有一步执行失败了，请根据失败原因调整"接下来还要做"的步骤。
只输出 JSON，格式为：{{"plan": [{{"task": "一句话任务", "status": "pending"}}, ...]}}
规则：
1. 只写接下来要做的步骤（1-4 步），不要重复已完成的步骤；
2. 每步一句话中文，不超过 20 字；
3. 不要输出 JSON 以外的任何文字。

当前计划：
{plan}
失败步骤：第 {step_no} 步「{task}」，调用 {tool}
失败原因：{error}
已执行步骤：
{history}
用户问题：{question}
"""


async def _revise_plan(main, question: str, plan: list[dict], failure: dict,
                       history: list[dict], resolved_model: str,
                       max_steps: int) -> list[dict]:
    """工具失败后让模型调整"后续"计划；失败则保持原计划（已标 failed）。"""
    failed_index = int(failure.get("plan_step") or 1)
    prompt = REVISE_SYSTEM_PROMPT.format(
        plan=_plan_text(plan),
        step_no=failed_index,
        task=failure.get("plan_task") or "",
        tool=failure.get("tool") or "",
        error=json.dumps(failure.get("observation"), ensure_ascii=False)[:600],
        history=_history_text(history),
        question=question,
    )
    try:
        text, _ = await main.generate_answer(prompt, resolved_model)
    except Exception:  # noqa: BLE001
        return plan

    action = _parse_action(text)
    entries = action.get("plan") if isinstance(action, dict) else None
    tasks: list[str] = []
    if isinstance(entries, list):
        for entry in entries[:max_steps]:
            if isinstance(entry, dict):
                task = str(entry.get("task") or entry.get("step") or "").strip()
            else:
                task = str(entry).strip()
            if task:
                tasks.append(task[:60])
    if not tasks:
        return plan

    # 保留到失败步骤（含）为止的历史状态，用模型给的新步骤替换尚未开始的尾部
    base = [dict(item) for item in plan[:failed_index]]
    room = max(0, max_steps - len(base))
    if room <= 0:
        return plan
    base.extend({"task": task, "status": "pending"} for task in tasks[:room])
    return base


def _claim_plan_step(plan: list[dict], requested) -> int:
    """把一次工具调用归到计划的某一步，并推进状态。

    - 模型给了合法 plan_step 就用它（已完成的步会被跳过，避免重复记）；
    - 没给或越界就落到最早的未完成步，保证轨迹始终能对应到计划；
    - 进入更后的步骤时，之前的 in_progress 视为完成。
    """
    candidate = None
    try:
        value = int(requested)
        if 1 <= value <= len(plan):
            candidate = value
    except (TypeError, ValueError):
        candidate = None

    if candidate is None or plan[candidate - 1].get("status") in {"done", "failed"}:
        # 模型没给编号时：优先推进到下一个还没开始的步骤，保证多步计划都会被走到
        candidate = next(
            (index for index, item in enumerate(plan, start=1)
             if item.get("status") == "pending"),
            None,
        ) or next(
            (index for index, item in enumerate(plan, start=1)
             if item.get("status") not in {"done", "failed"}),
            1,
        )

    for item in plan:
        if item.get("status") == "in_progress":
            item["status"] = "done"
    plan[candidate - 1]["status"] = "in_progress"
    return candidate


async def run_agent(question: str, max_steps: int = DEFAULT_MAX_STEPS,
                    model: str = "", on_event=None) -> dict:
    """模型自选工具的有界循环：最多 max_steps 步，每步留痕。

    on_event：可选异步回调，依次收到 {"type": "plan"} / {"type": "step"} /
    {"type": "final"}，供 SSE 流式接口实时推送（不传则行为不变）。
    """
    main = _main()

    question = (question or "").strip()
    if not question:
        raise ToolError("question 不能为空。")

    async def emit(kind: str, **payload) -> None:
        if on_event is None:
            return
        try:
            await on_event({"type": kind, **payload})
        except Exception:  # noqa: BLE001  推送失败不影响执行
            pass

    max_steps = max(1, min(int(max_steps), MAX_STEPS_LIMIT))
    # 空字符串表示"自动"：交给 resolve_model 决定用本地还是在线模型（与 /papers/ask 一致）
    resolved_model = await main.resolve_model(model)
    steps: list[dict] = []
    tools_text = json.dumps(list_tools(), ensure_ascii=False, indent=1)
    stopped = "max_steps"
    final_answer = ""
    used_model = ""

    # 先让模型拆任务（Task Planning），计划随响应返回、也喂给每一步
    plan = await _make_plan(main, question, tools_text, resolved_model, max_steps)
    await emit("plan", plan=[dict(item) for item in plan])

    for remaining in range(max_steps, 0, -1):
        prompt = AGENT_SYSTEM_PROMPT.format(tools=tools_text, history=_history_text(steps))
        prompt += f"\n\n研究计划：\n{_plan_text(plan)}\n"
        prompt += f"\n本轮状态：本轮还剩 {remaining} 次工具调用机会。\n用户问题：{question}\n"
        prompt += "\n请给出下一步的 JSON："

        text, used_model = await main.generate_answer(prompt, resolved_model)
        action = _parse_action(text)

        if action is None:
            final_answer = text.strip()
            stopped = "model_text"
            break

        if "answer" in action and not action.get("tool"):
            final_answer = str(action["answer"]).strip()
            stopped = "answered"
            break

        tool_name = action.get("tool")
        if not tool_name:
            final_answer = text.strip()
            stopped = "model_text"
            break

        arguments = action.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}

        plan_step = _claim_plan_step(plan, action.get("plan_step"))
        plan_task = plan[plan_step - 1].get("task", "")
        # 工具执行前先推送 in_progress，前端才能看到"正在执行哪一步"
        await emit("plan", plan=[dict(item) for item in plan])

        if _repeated_call(steps, tool_name, arguments):
            # 原地打转：先提醒一次，仍重复就直接收尾，别浪费步数
            skipped = {
                "tool": tool_name,
                "arguments": arguments,
                "ok": False,
                "plan_step": plan_step,
                "plan_task": plan_task,
                "observation": {"error": "与上一步完全相同，已跳过执行"},
            }
            steps.append(skipped)
            plan[plan_step - 1]["status"] = "failed"
            await emit("step", step=skipped, index=len(steps))
            await emit("plan", plan=[dict(item) for item in plan])
            final_answer, used_model = await _final_answer_without_tools(
                main, question, steps, tools_text, resolved_model
            )
            stopped = "answered_after_repeat"
            break

        try:
            outcome = await invoke(tool_name, arguments)
            observation = outcome["result"]
            ok = True
        except ToolError as exc:
            observation = {"error": str(exc)}
            ok = False
        except Exception as exc:  # noqa: BLE001  工具异常不能打断循环
            observation = {"error": f"{type(exc).__name__}: {exc}"}
            ok = False

        step = {
            "tool": tool_name,
            "arguments": arguments,
            "ok": ok,
            "plan_step": plan_step,
            "plan_task": plan_task,
            "observation": observation,
        }
        steps.append(step)
        # 成功 → 立刻标 done；失败 → 标 failed，并让模型根据失败原因调整后续计划
        plan[plan_step - 1]["status"] = "done" if ok else "failed"
        await emit("step", step=step, index=len(steps))
        await emit("plan", plan=[dict(item) for item in plan])
        if not ok and remaining > 1:
            revised = await _revise_plan(
                main, question, plan, step, steps, resolved_model, max_steps,
            )
            if revised is not plan:
                plan = revised
                await emit("plan", plan=[dict(item) for item in plan])

    if not final_answer and steps:
        # 预算用尽仍没给答案：补一次"只能回答"的调用，而不是把半截观察当答案
        final_answer, used_model = await _final_answer_without_tools(
            main, question, steps, tools_text, resolved_model
        )
        stopped = "answered_after_budget"

    if final_answer:
        for item in plan:
            if item.get("status") == "in_progress":
                item["status"] = "done"

    result = {
        "question": question,
        "answer": final_answer,
        "plan": plan,
        "steps": steps,
        "tools_used": [step["tool"] for step in steps],
        "stopped_reason": stopped,
        "model": used_model,
        "max_steps": max_steps,
    }
    await emit("final", result=result)
    return result
