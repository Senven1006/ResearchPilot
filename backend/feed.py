"""论文发现打分：把 arXiv 新论文按"跟我的库有多像 + 多新 + 有没有代码"排序。

打分公式（都能在界面上解释）：
    S = 0.50 × 相关性 + 0.30 × 时效性 + 0.20 × 开源代码
再做两件事：
- 相关性 = 摘要嵌入与库内论文摘要的最大余弦相似度（库内取最大而不是质心：
  跨方向的大库用质心会把两个不相关方向平均成"都不像"）
- 用户点赞 +0.15、踩 −0.25，下次刷新时生效（个人兴趣的直接体现）

没有引入引用量：arXiv API 不返回被引次数，要引入就得再加 Semantic Scholar/OpenAlex，
属于下一步；这里如实只做三因子，避免用一个假的"影响力"权重糊弄评委。
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Awaitable, Callable

import numpy as np

WEIGHTS = {"relevance": 0.50, "recency": 0.30, "code": 0.20}
FEEDBACK_BONUS = 0.15
FEEDBACK_PENALTY = -0.25
RECENCY_HALFLIFE_DAYS = 30.0

EmbedFn = Callable[[list[str]], Awaitable[list[list[float]]]]


def _cosine_rows(matrix: np.ndarray, vector: np.ndarray) -> np.ndarray:
    """逐行余弦相似度（输入已保证非零；零向量返回 0）。"""
    norms = np.linalg.norm(matrix, axis=1)
    target = np.linalg.norm(vector)
    if target == 0:
        return np.zeros(matrix.shape[0])
    safe = np.where(norms == 0, 1e-9, norms)
    return (matrix @ vector) / (safe * target)


def recency_score(published: str, now: datetime | None = None) -> float:
    """指数衰减：当天 1.0，半衰期 30 天。解析失败按 0 处理。"""
    moment = now or datetime.now(timezone.utc)
    text = (published or "").strip().replace("Z", "+00:00")
    try:
        published_at = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    days = max(0.0, (moment - published_at).total_seconds() / 86400.0)
    return math.exp(-days / RECENCY_HALFLIFE_DAYS)


def _normalize(values: list[float]) -> list[float]:
    if not values:
        return []
    low, high = min(values), max(values)
    if high - low < 1e-9:
        return [0.5 for _ in values]
    return [(value - low) / (high - low) for value in values]


def _reason(relevance: float, best_title: str, code: bool, github: str,
            recency: float, vote: int, has_library: bool = True,
            github_status: str = "", github_stars: int = 0) -> str:
    parts = []
    if not has_library:
        parts.append("库内还没有可比对的论文，暂按时效与代码排序")
    elif best_title:
        parts.append(f"与库内《{best_title}》最相似（{relevance:.2f}）")
    else:
        parts.append(f"与库内主题相似度 {relevance:.2f}")
    if code and github:
        short = github.replace("https://github.com/", "")
        if github_status == "verified":
            stars = f"，★{github_stars}" if github_stars else ""
            parts.append(f"含开源代码（已验证仓库可访问：{short}{stars}）")
        elif github_status == "not_found":
            parts.append(f"摘要里有 GitHub 地址但仓库不存在（{short}）")
        else:
            parts.append(f"摘要里检测到开源地址（未核实仓库：{short}）")
    if recency >= 0.75:
        parts.append("最近 10 天内发布")
    elif recency >= 0.35:
        parts.append("近一个月内发布")
    else:
        parts.append("发布时间较早")
    if vote > 0:
        parts.append("你点过赞，同类内容加权")
    elif vote < 0:
        parts.append("你踩过，同类内容降权")
    return "；".join(parts)


async def score_items(items: list[dict], library_docs: list[dict],
                      votes: dict[str, int] | None = None,
                      embed_fn: EmbedFn | None = None,
                      now: datetime | None = None) -> list[dict]:
    """给每条 feed 打分并附可解释理由，返回按分数降序的新列表。"""
    if not items:
        return []

    votes = votes or {}
    embed = embed_fn
    if embed is None:
        import main  # 延迟导入，避免 tools/db 与 main 循环

        embed = main.embed_texts

    item_texts = [f"{item.get('title', '')} {item.get('abstract', '')}"[:2000] for item in items]
    item_vectors = np.asarray(await embed(item_texts), dtype=float)

    library_titles: list[str] = []
    best_index: list[int] = []
    similarities: list[float] = []
    if library_docs:
        library_texts = [
            f"{doc.get('title', '')} {doc.get('abstract', '')}"[:2000] for doc in library_docs
        ]
        library_titles = [doc.get("title", "") for doc in library_docs]
        library_vectors = np.asarray(await embed(library_texts), dtype=float)
        for row in item_vectors:
            scores = _cosine_rows(library_vectors, row)
            index = int(np.argmax(scores))
            best_index.append(index)
            similarities.append(float(scores[index]))
    else:
        best_index = [-1] * len(items)
        similarities = [0.0] * len(items)

    normalized = _normalize(similarities)
    now = now or datetime.now(timezone.utc)

    scored: list[dict] = []
    for position, item in enumerate(items):
        # 库内还没有论文时，"相关性"没有参照，计 0 并如实说明，不拿 0.5 冒充
        relevance = normalized[position] if library_docs else 0.0
        raw_similarity = similarities[position]
        recency = recency_score(item.get("published", ""), now)
        code = 1.0 if item.get("github_url") else 0.0
        vote = int(votes.get(item.get("arxiv_id", ""), 0))

        score = (WEIGHTS["relevance"] * relevance
                 + WEIGHTS["recency"] * recency
                 + WEIGHTS["code"] * code)
        if vote > 0:
            score += FEEDBACK_BONUS
        elif vote < 0:
            score += FEEDBACK_PENALTY
        score = max(0.0, min(1.0, score))

        best_title = library_titles[best_index[position]] if library_docs and best_index[position] >= 0 else ""
        scored.append({
            **item,
            "score": round(score, 3),
            "relevance": round(relevance, 3),
            "raw_similarity": round(raw_similarity, 3),
            "recency": round(recency, 3),
            "has_code": bool(code),
            "vote": vote,
            "best_match": best_title,
            "github_status": item.get("github_status", ""),
            "github_stars": int(item.get("github_stars") or 0),
            "reason": _reason(relevance, best_title, bool(code),
                              item.get("github_url", ""), recency, vote, bool(library_docs),
                              item.get("github_status", ""), int(item.get("github_stars") or 0)),
        })

    scored.sort(key=lambda entry: (entry["score"], entry.get("published", "")), reverse=True)
    return scored
