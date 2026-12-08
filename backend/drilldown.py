"""智能下钻：拿库内论文的参考文献标题去 arXiv 找原文，确认后再下载入库。

流程（每一步都可解释）：
1. 从解析缓存里取这篇论文的参考文献条目（优先"核心引用"）
2. 用 `ti:"标题"` 在 arXiv 检索，取前 3 条
3. 归一化标题后做模糊匹配，相似度 ≥ 阈值才算命中；**匹配不上就报"未找到"，
   绝不硬凑**（这是"无幻觉"在下钻环节的延伸）
4. 命中项交给用户确认，确认后走现有的 download + index 管线入库

网络只在 `search_by_title` 里发生，`fetcher` 可注入，离线测试不碰 arXiv。
"""

from __future__ import annotations

import difflib
import re
import xml.etree.ElementTree as ET
from typing import Awaitable, Callable

import httpx

from citation_graph import normalize_title

ARXIV_API = "https://export.arxiv.org/api/query"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}

DEFAULT_THRESHOLD = 0.86
DEFAULT_LIMIT = 3
MAX_REFS_PER_REQUEST = 8

Fetcher = Callable[[str, dict], Awaitable[str]]


class DrillDownError(RuntimeError):
    pass


async def _default_fetcher(url: str, params: dict) -> str:
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "ResearchPilot/0.6"}) as client:
        response = await client.get(url, params=params)
    response.raise_for_status()
    return response.text


def title_similarity(left: str, right: str) -> float:
    """归一化后的标题相似度（0–1）。"""
    a, b = normalize_title(left), normalize_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return round(difflib.SequenceMatcher(None, a, b).ratio(), 3)


def clean_query_title(title: str) -> str:
    """去掉编号前缀与过长的作者串，只留标题本体。"""
    text = re.sub(r"^\s*\[?\d+[\].)]\s*", "", title or "")
    text = re.sub(r"[\"“”]", "", text)
    text = " ".join(text.split())
    return text[:180]


def parse_search_results(xml_text: str) -> list[dict]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise DrillDownError(f"arXiv 响应不是合法 XML：{exc}") from exc

    results: list[dict] = []
    for entry in root.findall("atom:entry", ATOM_NS):
        raw_id = entry.findtext("atom:id", default="", namespaces=ATOM_NS) or ""
        arxiv_id = raw_id.rstrip("/").split("/abs/")[-1]
        if not arxiv_id:
            continue
        title = " ".join((entry.findtext("atom:title", default="", namespaces=ATOM_NS) or "").split())
        published = entry.findtext("atom:published", default="", namespaces=ATOM_NS) or ""
        results.append({
            "arxiv_id": arxiv_id,
            "title": title,
            "published": published,
        })
    return results


async def search_by_title(title: str, fetcher: Fetcher | None = None,
                          limit: int = DEFAULT_LIMIT) -> list[dict]:
    """按标题检索 arXiv，返回带相似度的候选（含未命中最低分）。"""
    query_title = clean_query_title(title)
    if len(query_title) < 8:
        return []

    params = {
        "search_query": f'ti:"{query_title}"',
        "sortBy": "relevance",
        "sortOrder": "descending",
        "max_results": max(1, min(int(limit), 10)),
    }
    fetch = fetcher or _default_fetcher
    try:
        xml_text = await fetch(ARXIV_API, params)
    except Exception as exc:  # noqa: BLE001
        raise DrillDownError(f"arXiv 检索失败：{exc}") from exc

    candidates = parse_search_results(xml_text)
    for candidate in candidates:
        candidate["similarity"] = title_similarity(query_title, candidate["title"])
    candidates.sort(key=lambda item: item["similarity"], reverse=True)
    return candidates


async def match_references(references: list[dict], fetcher: Fetcher | None = None,
                           threshold: float = DEFAULT_THRESHOLD,
                           limit: int = MAX_REFS_PER_REQUEST) -> list[dict]:
    """逐条匹配参考文献：命中给候选，未命中明确标 not_found。"""
    results: list[dict] = []

    for reference in references[:limit]:
        title = clean_query_title(reference.get("label") or reference.get("raw") or "")
        entry = {
            "number": reference.get("number"),
            "title": title,
            "year": reference.get("year"),
            "arxiv_id": reference.get("arxiv_id"),
            "status": "not_found",
            "candidates": [],
        }

        # 参考文献里已经带 arXiv 编号的，不需要再检索
        if reference.get("arxiv_id"):
            entry["status"] = "known"
            entry["candidates"] = [{
                "arxiv_id": reference["arxiv_id"],
                "title": title,
                "similarity": 1.0,
                "published": "",
            }]
            results.append(entry)
            continue

        if len(title) < 8:
            entry["reason"] = "标题太短，无法可靠检索"
            results.append(entry)
            continue

        candidates = await search_by_title(title, fetcher=fetcher, limit=DEFAULT_LIMIT)
        best = candidates[0] if candidates else None
        entry["candidates"] = candidates[:DEFAULT_LIMIT]

        if best and best["similarity"] >= threshold:
            entry["status"] = "matched"
            entry["best"] = best
        else:
            entry["status"] = "not_found"
            entry["reason"] = (
                f"最高相似度 {best['similarity']:.2f}，低于阈值 {threshold:.2f}"
                if best else "arXiv 上没有搜到"
            )
        results.append(entry)

    return results
