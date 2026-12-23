"""Future Work 抽取与"是否已被解决"判定的离线测试。

不联网、不调模型：idea 抽取走确定性回退，相似度用可控的假 embedding。
"""

from __future__ import annotations

import asyncio

import future_work
import main

UNITS = {
    "paper-a.pdf": [
        {"text": "7 Conclusion", "section": "7 Conclusion", "page": 9},
        {"text": "In future work, we plan to extend our method to multilingual settings and "
                 "longer documents. Another direction is to reduce inference cost.",
         "section": "7 Conclusion", "page": 9},
        {"text": "We also leave the study of sparse attention patterns for future research.",
         "section": "7 Conclusion", "page": 9},
    ],
    "paper-b.pdf": [
        {"text": "5 Discussion", "section": "5 Discussion", "page": 6},
        {"text": "Extending this approach to multilingual settings remains an open question.",
         "section": "5 Discussion", "page": 6},
    ],
}


def fake_embed_factory(groups):
    """按关键词把文本映射到固定向量，便于断言相似度关系（异步，和 main.embed_texts 一致）。"""
    async def embed(texts):
        vectors = []
        for text in texts:
            lowered = text.lower()
            vectors.append([
                1.0 if "multilingual" in lowered else 0.0,
                1.0 if "inference cost" in lowered else 0.0,
                0.5,
            ])
        return vectors
    return embed


def test_collect_candidates_finds_future_work_sentences():
    candidates = future_work.collect_candidates(UNITS["paper-a.pdf"], "paper-a.pdf", 2020)
    quotes = " ".join(item["quote"] for item in candidates)
    assert "In future work" in quotes
    assert all(item["paper"] == "paper-a.pdf" for item in candidates)
    assert all(item["year"] == 2020 for item in candidates)


def test_collect_candidates_skips_unrelated_sections():
    units = [{"text": "We evaluated on three datasets with standard splits.", "section": "4 Experiments", "page": 4}]
    assert future_work.collect_candidates(units, "x.pdf", 2021) == []


def test_split_and_section_detection():
    assert future_work.is_future_section("7 Conclusion and Future Work")
    assert future_work.is_future_section("未来工作与展望")
    assert not future_work.is_future_section("3 Method")
    assert future_work.split_sentences("A. B. C") == ["A.", "B.", "C"]


def test_build_future_work_deterministic():
    embed = fake_embed_factory(None)
    years = {"paper-a.pdf": 2020, "paper-b.pdf": 2022}
    payload = asyncio.run(future_work.build_future_work(UNITS, years, embed))

    assert payload["count"] >= 2
    assert payload["method"] == "deterministic"
    assert "当前文献库" in payload["note"]

    statuses = {item["status"] for item in payload["ideas"]}
    assert statuses <= {"open", "partial", "solved_candidate"}

    # 多语言那条在 paper-b 里出现 → 应被合并，mentions ≥ 2
    merged = [item for item in payload["ideas"] if item["mentions"] >= 2]
    assert merged, "跨论文相似 idea 应合并"
    assert "paper-b.pdf" in merged[0]["sources"]


def test_status_marks_later_evidence():
    units = {
        "old.pdf": [{"text": "In future work we plan to study multilingual transfer.",
                     "section": "6 Conclusion", "page": 5}],
        "new.pdf": [{"text": "We study multilingual transfer extensively and show it works.",
                     "section": "1 Introduction", "page": 1}],
    }
    years = {"old.pdf": 2019, "new.pdf": 2023}
    payload = asyncio.run(future_work.build_future_work(units, years, fake_embed_factory(None)))

    idea = payload["ideas"][0]
    assert idea["status"] in {"solved_candidate", "partial"}
    assert idea["evidence"], "判定有后续证据时必须给出证据"
    assert idea["evidence"][0]["paper"] == "new.pdf"


def test_no_candidates_message():
    payload = asyncio.run(future_work.build_future_work(
        {"x.pdf": [{"text": "We train on eight GPUs.", "section": "4 Experiments", "page": 4}]},
        {"x.pdf": 2020},
        fake_embed_factory(None),
    ))
    assert payload["count"] == 0
    assert "没有找到" in payload["message"]


def test_extract_with_model_rejects_fabricated_quote():
    candidates = [{"quote": "In future work we plan to study X.", "paper": "a.pdf", "year": 2020,
                   "page": 3, "section": "Conclusion"}]

    async def fake_generate(prompt: str):
        return ('[{"idea": "研究 X", "quote": "In future work we plan to study Y."},'
                ' {"idea": "研究 X 的真实版本", "quote": "we plan to study X"}]', "stub")

    verified = asyncio.run(future_work.extract_with_model(candidates, fake_generate))
    assert len(verified) == 1
    assert verified[0]["quote"] == "we plan to study X"


def test_endpoint_requires_units(client, monkeypatch):
    def no_units(filenames):
        return []

    monkeypatch.setattr(main, "load_units", no_units)
    response = client.post("/graph/future-work", json={"filenames": []})
    assert response.status_code == 400
    assert "入库" in response.json()["detail"]


def test_endpoint_returns_ideas(client, monkeypatch):
    async def detect():
        return {"backend": "hash"}

    monkeypatch.setattr(main.embedding, "detect", detect)

    units = []
    for filename, items in UNITS.items():
        for unit in items:
            units.append({**unit, "filename": filename})
    monkeypatch.setattr(main, "load_units", lambda filenames: units)

    monkeypatch.setattr(main, "embed_texts", fake_embed_factory(None))

    response = client.post("/graph/future-work", json={"filenames": ["paper-a.pdf"]})
    assert response.status_code == 200
    body = response.json()
    assert body["count"] >= 1
    assert body["method"] == "deterministic"
    assert body["ideas"][0]["quote"]
