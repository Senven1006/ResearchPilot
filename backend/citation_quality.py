"""引用含金量：一条参考文献到底是"真用了"还是"凑数"。

全部用确定性特征，可复核、可解释：
- 正文出现次数（同一个编号在正文里被引用几次）
- 出现在哪些章节：方法 / 实验是强信号，Introduction / Related Work 是弱信号
- 是否只出现在 `[1–7]` 这种成串引用里（凑数的典型写法）
- 引用所在句子是否含 "we use / follow / based on / outperform / 采用 / 对比" 等线索词
- 是否出现在参考文献列表之外的表格/实验描述里

输出每条文献一个 0–1 分数 + 核心 / 一般 / 应付式 / 未被正文引用 四档标签，
并附上最早一条引用它的原句与页码，方便在界面上直接核对。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MARKER_RE = re.compile(r"\[\s*(\d+(?:\s*[-,–—]\s*\d+)*)\s*\]")
RANGE_RE = re.compile(r"(\d+)\s*[-,–—]\s*(\d+)")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？.!?])\s+")

STRONG_SECTIONS = re.compile(
    r"method|approach|model|architecture|experiment|result|evaluation|ablation|"
    r"方法|模型|架构|实验|结果|评估|对比实验",
    re.I,
)
WEAK_SECTIONS = re.compile(
    r"introduction|related|background|motivation|preliminar|"
    r"引言|相关|背景|动机",
    re.I,
)
CUE_WORDS = re.compile(
    r"we\s+(?:use|used|follow|adopt|extend|build|compare|train)|following|based\s+on|"
    r"outperform|better\s+than|compared\s+(?:with|to)|improve[sd]?\s+upon|"
    r"采用|沿用|基于|对比|优于|改进|借鉴",
    re.I,
)

GROUP_THRESHOLD = 3  # 一个 [1,2,3] 里 ≥3 个编号算"成串引用"


@dataclass
class ReferenceUse:
    number: int
    occurrences: int = 0
    strong_sections: int = 0
    weak_sections: int = 0
    neutral_sections: int = 0
    group_mentions: int = 0
    cue_mentions: int = 0
    pages: set[int] = field(default_factory=set)
    sections: set[str] = field(default_factory=set)
    evidence: str = ""
    evidence_page: int | None = None


def parse_marker(text: str) -> list[int]:
    """把 `[1]`、`[2,3]`、`[1–7]` 展开成编号列表。"""
    numbers: list[int] = []
    for raw in MARKER_RE.findall(text or ""):
        for part in raw.split(","):
            part = part.strip()
            match = RANGE_RE.fullmatch(part)
            if match:
                start, end = int(match.group(1)), int(match.group(2))
                if start <= end and end - start <= 60:
                    numbers.extend(range(start, end + 1))
                continue
            if part.isdigit():
                numbers.append(int(part))
    return numbers


def _section_kind(section: str) -> str:
    if STRONG_SECTIONS.search(section or ""):
        return "strong"
    if WEAK_SECTIONS.search(section or ""):
        return "weak"
    return "neutral"


def _snippet(text: str, position: int, width: int = 90) -> str:
    start = max(0, position - width)
    end = min(len(text), position + width)
    return " ".join(text[start:end].split())


def analyze_units(units: list[dict], reference_count: int) -> dict:
    """从正文单元里统计每条参考文献的使用强度。

    units: [{text, section, page, anchor_type}]，应排除参考文献区本身。
    """
    uses: dict[int, ReferenceUse] = {}

    for unit in units:
        text = unit.get("text") or ""
        section = str(unit.get("section") or "")
        page = unit.get("page")
        page_number = int(page) if isinstance(page, int) else None
        if unit.get("anchor_type") == "reference":
            continue

        for match in MARKER_RE.finditer(text):
            numbers = parse_marker(match.group(0))
            if not numbers:
                continue
            kind = _section_kind(section)
            is_group = len(set(numbers)) >= GROUP_THRESHOLD
            window = text[max(0, match.start() - 120):match.end() + 120]
            has_cue = bool(CUE_WORDS.search(window))

            for number in sorted(set(numbers)):
                if number < 1 or number > reference_count:
                    continue
                use = uses.setdefault(number, ReferenceUse(number=number))
                use.occurrences += 1
                if kind == "strong":
                    use.strong_sections += 1
                elif kind == "weak":
                    use.weak_sections += 1
                else:
                    use.neutral_sections += 1
                if is_group:
                    use.group_mentions += 1
                if has_cue:
                    use.cue_mentions += 1
                if section:
                    use.sections.add(section)
                if page_number:
                    use.pages.add(page_number)
                    if not use.evidence:
                        use.evidence = _snippet(text, match.start())
                        use.evidence_page = page_number

    return {"uses": uses, "reference_count": reference_count}


def score_reference(use: ReferenceUse | None) -> dict:
    """把统计量折成 0–1 分与四档标签。"""
    if use is None or use.occurrences == 0:
        return {
            "score": 0.0,
            "label": "未被正文引用",
            "level": "uncited",
            "occurrences": 0,
            "evidence": "",
            "evidence_page": None,
            "sections": [],
            "signals": {"strong": 0, "weak": 0, "neutral": 0, "group": 0, "cue": 0},
        }

    raw = (use.strong_sections * 2.0
           + use.neutral_sections * 1.0
           + use.weak_sections * 0.5
           + use.cue_mentions * 1.0
           - use.group_mentions * 0.5)
    raw = max(0.0, raw)
    # 用"引用强度"做饱和映射：一次方法节引用 ≈ 0.4，方法+实验各一次 ≈ 0.67，再多接近 1
    score = round(raw / (raw + 1.5), 3)

    if score >= 0.62:
        label, level = "核心引用", "core"
    elif score >= 0.34:
        label, level = "一般引用", "normal"
    else:
        label, level = "应付式引用", "perfunctory"

    return {
        "score": score,
        "label": label,
        "level": level,
        "occurrences": use.occurrences,
        "evidence": use.evidence,
        "evidence_page": use.evidence_page,
        "sections": sorted(use.sections)[:6],
        "signals": {
            "strong": use.strong_sections,
            "weak": use.weak_sections,
            "neutral": use.neutral_sections,
            "group": use.group_mentions,
            "cue": use.cue_mentions,
        },
    }


def reference_quality(units: list[dict], references: list[dict]) -> dict:
    """把引用统计与文献条目合并成接口返回结构。"""
    analysis = analyze_units(units, len(references))
    uses = analysis["uses"]

    items = []
    for index, reference in enumerate(references, start=1):
        scored = score_reference(uses.get(index))
        items.append({
            "number": index,
            "ref_id": reference.get("id"),
            "label": reference.get("label") or reference.get("raw", "")[:120],
            "year": reference.get("year"),
            "arxiv_id": reference.get("arxiv_id"),
            **scored,
        })

    counts = {
        "core": sum(1 for item in items if item["level"] == "core"),
        "normal": sum(1 for item in items if item["level"] == "normal"),
        "perfunctory": sum(1 for item in items if item["level"] == "perfunctory"),
        "uncited": sum(1 for item in items if item["level"] == "uncited"),
    }
    total = len(items) or 1

    return {
        "reference_count": len(items),
        "counts": counts,
        "core_ratio": round(counts["core"] / total, 3),
        "items": items,
        "note": "分数由正文引用次数、章节类型、成串引用与线索词确定性计算；"
                "未在正文出现的条目单独标为「未被正文引用」。",
    }
