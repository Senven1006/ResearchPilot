"""arXiv 追踪：按分类拉最新论文，解析成 feed 条目。

数据来源是 arXiv 的 Atom API（`export.arxiv.org/api/query`）：
- `search_query=cat:cs.CL OR cat:cs.LG`
- `sortBy=submittedDate&sortOrder=descending`

设计要点：
- 只做"抓取 + 解析"，打分与存储分别交给 feed.py / db.py
- `fetcher` 可注入：离线测试直接塞 XML，不碰网络
- 从摘要与 comment 里用正则找 GitHub 链接（服务器在国内，只做一次 HEAD 太贵，先只标"疑似有代码"）
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Awaitable, Callable

import httpx

ARXIV_API = "https://export.arxiv.org/api/query"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
GITHUB_RE = re.compile(r"https?://(?:www\.)?github\.com/[\w.-]+/[\w.-]+", re.I)

Fetcher = Callable[[str, dict], Awaitable[str]]


class ArxivError(RuntimeError):
    """抓取或解析失败。"""


async def _default_fetcher(url: str, params: dict) -> str:
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "ResearchPilot/0.6"}) as client:
        response = await client.get(url, params=params)
    response.raise_for_status()
    return response.text


def build_query(categories: list[str]) -> str:
    categories = [item.strip() for item in categories if item and item.strip()]
    if not categories:
        raise ArxivError("至少要给一个 arXiv 分类，例如 cs.CL")
    return " OR ".join(f"cat:{item}" for item in categories)


def find_github(text: str) -> str:
    match = GITHUB_RE.search(text or "")
    return match.group(0).rstrip(".,;)") if match else ""


def parse_feed(xml_text: str) -> list[dict]:
    """把 Atom 响应解析成条目列表；字段与 db.feed_items 对齐。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ArxivError(f"arXiv 响应不是合法 XML：{exc}") from exc

    items: list[dict] = []
    for entry in root.findall("atom:entry", ATOM_NS):
        raw_id = entry.findtext("atom:id", default="", namespaces=ATOM_NS) or ""
        arxiv_id = raw_id.rstrip("/").split("/abs/")[-1]
        if not arxiv_id:
            continue

        title = " ".join((entry.findtext("atom:title", default="", namespaces=ATOM_NS) or "").split())
        abstract = " ".join((entry.findtext("atom:summary", default="", namespaces=ATOM_NS) or "").split())
        comment = " ".join(
            (entry.findtext("arxiv:comment", default="", namespaces=ATOM_NS) or "").split()
        )
        authors = [
            (node.findtext("atom:name", default="", namespaces=ATOM_NS) or "").strip()
            for node in entry.findall("atom:author", ATOM_NS)
        ]
        categories = [
            node.get("term", "") for node in entry.findall("atom:category", ATOM_NS)
        ]

        items.append({
            "arxiv_id": arxiv_id,
            "title": title,
            "abstract": abstract,
            "authors": ", ".join(name for name in authors if name),
            "categories": ", ".join(term for term in categories if term),
            "published": entry.findtext("atom:published", default="", namespaces=ATOM_NS) or "",
            "updated": entry.findtext("atom:updated", default="", namespaces=ATOM_NS) or "",
            "comment": comment,
            "github_url": find_github(f"{abstract} {comment}"),
        })
    return items


async def fetch_recent(categories: list[str], max_results: int = 40,
                       fetcher: Fetcher | None = None) -> list[dict]:
    """拉取指定分类下最新的论文（默认按提交时间倒序）。"""
    params = {
        "search_query": build_query(categories),
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "max_results": max(1, min(int(max_results), 200)),
    }
    fetch = fetcher or _default_fetcher
    try:
        xml_text = await fetch(ARXIV_API, params)
    except Exception as exc:  # noqa: BLE001  网络异常统一转成 ArxivError
        raise ArxivError(f"arXiv 抓取失败：{exc}") from exc
    return parse_feed(xml_text)


async def fetch_by_query(query: str, max_results: int = 40,
                         fetcher: Fetcher | None = None) -> list[dict]:
    """按关键词检索（all:xxx），用于用户主动找某个方向的新论文。"""
    query = (query or "").strip()
    if not query:
        raise ArxivError("关键词不能为空")
    params = {
        "search_query": f"all:{query}",
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "max_results": max(1, min(int(max_results), 200)),
    }
    fetch = fetcher or _default_fetcher
    try:
        xml_text = await fetch(ARXIV_API, params)
    except Exception as exc:  # noqa: BLE001
        raise ArxivError(f"arXiv 检索失败：{exc}") from exc
    return parse_feed(xml_text)


GITHUB_REPO_RE = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)", re.I)


async def verify_github_repo(url: str) -> dict:
    """核实 GitHub 仓库是否真的存在（API 200=verified，404=not_found，失败=unverified）。

    只做"仓库可访问"这一步，不代表代码能复现；界面文案会如实区分。
    """
    match = GITHUB_REPO_RE.search(url or "")
    if not match:
        return {"status": "unverified", "stars": 0}
    owner = match.group(1)
    repo = match.group(2).removesuffix(".git")
    api = f"https://api.github.com/repos/{owner}/{repo}"
    try:
        async with httpx.AsyncClient(
            timeout=8,
            headers={"User-Agent": "ResearchPilot/0.6", "Accept": "application/vnd.github+json"},
        ) as client:
            response = await client.get(api)
        if response.status_code == 200:
            data = response.json()
            return {"status": "verified", "stars": int(data.get("stargazers_count") or 0)}
        if response.status_code == 404:
            return {"status": "not_found", "stars": 0}
        return {"status": "unverified", "stars": 0}
    except Exception:  # noqa: BLE001  网络不可达时不阻塞刷新
        return {"status": "unverified", "stars": 0}
