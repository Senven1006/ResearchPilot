"""Future Work 抽取与"是否已被后续研究解决"的判定。

分三步，前两步不依赖模型：
1. **定位**：用标题树找到 Future Work / Conclusion / Discussion / Limitations 节
   （中英文都认），没有这些节就退化为全文句式兜底。
2. **抽取**：按线索词（"in future work"、"we plan to"、"remains open"、"未来工作"、
   "有待"…）切出候选句，一句一个候选 idea；模型可用时再做结构化归纳，
   但 **quote 必须是原文的逐字子串**，子串校验不过就丢弃（防幻觉）。
3. **判定**：把 idea 与"发表年份更晚的库内论文"做相似度比对，给出
   已解决候选 / 部分解决 / 仍未解决 三档；每档都附证据句与页码，便于复核。

这里刻意不宣称"已解决"是结论：没有人工标注时，相似度只能给出**候选**，
所以标签统一带"疑似"，并在响应里写明判定方式。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

FUTURE_SECTION_RE = re.compile(
    r"future\s*work|future\s*direction|future\s*research|conclusion|discussion|limitation|"
    r"未来工作|未来方向|进一步研究|展望|结论|讨论|局限",
    re.I,
)
# 强信号章节：整节都在谈未来工作，句子命中线索词即可收
STRONG_SECTION_RE = re.compile(
    r"future\s*work|future\s*direction|future\s*research|未来工作|未来方向|展望|进一步研究",
    re.I,
)
# 只有这些线索词才算"未来工作"句子（Discussion 里谈历史的句子不该被收进来）
CUE_RE = re.compile(
    r"in\s+future|future\s+work|future\s+research|future\s+direction|next\s+step|"
    r"we\s+plan\s+to|we\s+leave|remains?\s+open|open\s+question|worth\s+exploring|follow[- ]?up|"
    r"further\s+(?:study|work|research)|we\s+intend\s+to|"
    r"未来|后续研究|有待|尚未|进一步(?:研究|探索|工作)|值得(?:探索|研究)",
    re.I,
)
SENTENCE_RE = re.compile(r"(?<=[。！？.!?])\s*|\n+")

MIN_IDEA_CHARS = 24
MAX_IDEA_CHARS = 320
MAX_PER_PAPER = 6
MERGE_THRESHOLD = 0.82
SOLVED_THRESHOLD = 0.76
PARTIAL_THRESHOLD = 0.55


@dataclass
class Idea:
    text: str
    quote: str
    paper: str
    year: int | None
    page: int | None
    section: str
    sources: list[str] = field(default_factory=list)
    mentions: int = 1
    status: str = "open"
    status_reason: str = ""
    evidence: list[dict] = field(default_factory=list)


def is_future_section(section: str) -> bool:
    return bool(FUTURE_SECTION_RE.search(section or ""))


def split_sentences(text: str) -> list[str]:
    return [piece.strip() for piece in SENTENCE_RE.split(text or "") if piece.strip()]


def collect_candidates(units: list[dict], filename: str,
                       year: int | None = None) -> list[dict]:
    """从一篇论文的检索单元里切出候选句（带页码与章节）。

    只收**命中未来工作线索词**的句子；句子必须"看起来像一句正常的话"
    （以字母或中文开头、词数 ≥ 6），避免把参考文献碎片、公式残片收进来。
    """
    candidates: list[dict] = []
    seen: set[str] = set()

    for unit in units:
        text = unit.get("text") or ""
        section = str(unit.get("section") or "")
        page = unit.get("page")

        for sentence in split_sentences(text):
            sentence = sentence.strip(" ，,;；")
            if not (MIN_IDEA_CHARS <= len(sentence) <= MAX_IDEA_CHARS):
                continue
            if not CUE_RE.search(sentence):
                continue
            if not re.match(r"[A-Za-z\u4e00-\u9fff]", sentence):
                continue
            words = re.findall(r"[A-Za-z']+", sentence)
            cjk = len(re.findall(r"[\u4e00-\u9fff]", sentence))
            if len(words) < 6 and cjk < 12:
                continue
            key = sentence[:80]
            if key in seen:
                continue
            seen.add(key)
            candidates.append({
                "quote": sentence,
                "paper": filename,
                "year": year,
                "page": page if isinstance(page, int) else None,
                "section": section,
                "strong_section": bool(STRONG_SECTION_RE.search(section)),
            })
            if len(candidates) >= MAX_PER_PAPER:
                return candidates
    return candidates


def dedupe_within_paper(candidates: list[dict]) -> list[dict]:
    """同一篇论文里高度相似的候选只留一条（前缀重合）。"""
    kept: list[dict] = []
    for candidate in candidates:
        quote = candidate["quote"]
        if any(quote[:60] == item["quote"][:60] for item in kept):
            continue
        kept.append(candidate)
    return kept


async def extract_with_model(candidates: list[dict], generate) -> list[dict]:
    """用模型把候选句归纳成 idea；quote 必须能在原文里逐字找到，否则丢弃。"""
    if not generate or not candidates:
        return []

    listing = "\n".join(
        f"{index}. [{item['paper']} 第 {item['page']} 页] {item['quote']}"
        for index, item in enumerate(candidates, start=1)
    )
    prompt = (
        "下面是一批论文里与未来工作相关的原句。请把它们归纳成不超过 8 条研究 idea。\n"
        "规则：\n"
        "1. 只输出 JSON 数组，形如 [{\"idea\": \"一句话概括\", \"quote\": \"原文逐字片段\"}]；\n"
        "2. quote 必须是下列原句的**逐字子串**，不得改写、不得拼接；\n"
        "3. idea 用中文，不超过 40 字，不要写论文标题。\n\n"
        f"原句：\n{listing}\n\n请输出 JSON："
    )
    try:
        text, _ = await generate(prompt)
    except Exception:  # noqa: BLE001  模型失败就回退到确定性结果
        return []

    import json

    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S)
    start, end = cleaned.find("["), cleaned.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        parsed = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []

    verified: list[dict] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        idea = str(entry.get("idea") or "").strip()
        quote = str(entry.get("quote") or "").strip()
        if not idea or not quote:
            continue
        # quote 必须是某条候选句的子串（逐字校验）
        source = next((item for item in candidates if quote in item["quote"]), None)
        if source is None:
            continue
        verified.append({**source, "idea": idea, "quote": quote})
    return verified


def _cosine(a: list[float], b: list[float]) -> float:
    import math

    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


async def merge_ideas(ideas: list[dict], embed_fn) -> list[Idea]:
    """跨论文合并相似 idea，记录"被几篇论文提到"。"""
    if not ideas:
        return []

    texts = [idea.get("idea") or idea["quote"] for idea in ideas]
    vectors = await embed_fn(texts)

    merged: list[Idea] = []
    kept_vectors: list[list[float]] = []

    for position, idea in enumerate(ideas):
        target = None
        for index, kept_vector in enumerate(kept_vectors):
            if _cosine(vectors[position], kept_vector) >= MERGE_THRESHOLD:
                target = merged[index]
                break

        if target is None:
            merged.append(Idea(
                text=texts[position],
                quote=idea.get("quote", ""),
                paper=idea.get("paper", ""),
                year=idea.get("year"),
                page=idea.get("page"),
                section=idea.get("section", ""),
                sources=[idea.get("paper", "")],
                mentions=1,
            ))
            kept_vectors.append(vectors[position])
        else:
            target.mentions += 1
            if idea.get("paper") and idea["paper"] not in target.sources:
                target.sources.append(idea["paper"])

    return merged


def _tokens(text: str) -> set[str]:
    return {token for token in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", (text or "").lower()) if len(token) > 3}


async def assess_status(merged: list[Idea], library_units: dict[str, list[dict]],
                        library_years: dict[str, int | None], embed_fn) -> None:
    """把 idea 与"更晚发表的论文"比对，给出 疑似已解决 / 疑似部分解决 / 仍未解决。

    为了不让 embedding 调用量爆炸，先用词面重合把候选单元筛到几百条再算相似度。
    """
    if not merged:
        return

    idea_tokens: set[str] = set()
    for item in merged:
        idea_tokens |= _tokens(item.text)

    pool: list[tuple[str, int | None, dict]] = []
    for filename, units in library_units.items():
        year = library_years.get(filename)
        for unit in units:
            text = unit.get("text") or ""
            if len(idea_tokens & _tokens(text)) >= 2:
                pool.append((filename, year, unit))

    if not pool:
        for filename, units in library_units.items():
            for unit in units[:10]:
                pool.append((filename, library_years.get(filename), unit))
    pool = pool[:800]
    if not pool:
        return

    unit_texts = [(unit.get("text") or "")[:1200] for _, _, unit in pool]
    unit_vectors = await embed_fn(unit_texts)
    idea_vectors = await embed_fn([item.text for item in merged])

    for index, item in enumerate(merged):
        idea_tokens = _tokens(item.text)
        best = None
        for position, (filename, year, unit) in enumerate(pool):
            if filename == item.paper:
                continue
            if item.year and year and year <= item.year:
                continue
            cosine = _cosine(idea_vectors[index], unit_vectors[position])
            unit_tokens = _tokens(unit.get("text") or "")
            shared = idea_tokens & unit_tokens
            # 词面覆盖：idea 的关键词有多少出现在这条后续证据里（≥3 个才算数）
            coverage = len(shared) / len(idea_tokens) if idea_tokens else 0.0
            if len(shared) < 3:
                coverage = 0.0
            score = max(cosine, coverage * 0.95)
            if best is None or score > best[0]:
                best = (score, filename, year, unit, cosine, coverage)
        if best is None:
            item.status = "open"
            item.status_reason = "库里没有更晚的论文可比对"
            continue

        score, filename, year, unit, cosine, coverage = best
        detail = f"相似度 {cosine:.2f} / 词面覆盖 {coverage:.2f}"
        if score >= SOLVED_THRESHOLD:
            item.status = "solved_candidate"
            item.status_reason = f"与《{filename}》{detail}，疑似已有工作处理"
        elif score >= PARTIAL_THRESHOLD:
            item.status = "partial"
            item.status_reason = f"与《{filename}》{detail}，可能部分解决"
        else:
            item.status = "open"
            item.status_reason = f"最相近的后续论文{detail}"

        if score >= PARTIAL_THRESHOLD:
            item.evidence = [{
                "paper": filename,
                "year": year,
                "page": unit.get("page"),
                "quote": (unit.get("text") or "")[:240],
                "similarity": round(cosine, 3),
                "coverage": round(coverage, 3),
            }]


def to_payload(merged: list[Idea], model_used: bool) -> dict:
    ordered = sorted(merged, key=lambda item: (-item.mentions, -(item.year or 0)))
    return {
        "ideas": [
            {
                "idea": item.text,
                "quote": item.quote,
                "paper": item.paper,
                "year": item.year,
                "page": item.page,
                "section": item.section,
                "sources": item.sources,
                "mentions": item.mentions,
                "status": item.status,
                "status_label": STATUS_LABELS.get(item.status, item.status),
                "status_reason": item.status_reason,
                "evidence": item.evidence,
            }
            for item in ordered
        ],
        "count": len(ordered),
        "method": "llm+verbatim-check" if model_used else "deterministic",
        "note": "状态仅基于当前文献库内更晚论文的文本比对给出（相似度/关键词覆盖），不代表领域全部最新进展；每条都附原文引文与页码，可人工复核。",
    }


STATUS_LABELS = {
    "solved_candidate": "存在较强的后续解决证据",
    "partial": "发现部分相关后续工作",
    "open": "当前文献库未发现解决证据",
}


async def build_future_work(units_by_paper: dict[str, list[dict]],
                            library_years: dict[str, int | None],
                            embed_fn,
                            generate=None,
                            use_model: bool = False) -> dict:
    """完整流水线：定位 → 抽取 → 合并 → 判定，返回可直接渲染的 payload。"""
    candidates: list[dict] = []
    for filename, units in units_by_paper.items():
        candidates.extend(dedupe_within_paper(
            collect_candidates(units, filename, library_years.get(filename))
        ))

    if not candidates:
        return to_payload([], False) | {
            "message": "没有找到 Future Work / Conclusion 等章节里的候选句；"
                       "可能是解析缓存里没有这些小节，或论文没有写未来工作。",
        }

    structured: list[dict] = []
    if use_model and generate is not None:
        structured = await extract_with_model(candidates, generate)

    ideas = structured or [
        {
            "idea": candidate["quote"][:120],
            "quote": candidate["quote"],
            "paper": candidate["paper"],
            "year": candidate["year"],
            "page": candidate["page"],
            "section": candidate["section"],
        }
        for candidate in candidates
    ]

    merged = await merge_ideas(ideas, embed_fn)
    await assess_status(merged, units_by_paper, library_years, embed_fn)
    payload = to_payload(merged, bool(structured))
    payload["candidate_count"] = len(candidates)
    return payload
