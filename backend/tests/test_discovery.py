"""模块四（论文发现）的离线测试：存储、抓取解析、打分、引用含金量、下钻。

全部不联网：arXiv 的 HTTP 层用注入的 fetcher 替换成固定 XML；
异步函数用 asyncio.run 驱动，不依赖 pytest-asyncio。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import arxiv_tracker
import citation_quality
import db
import drilldown
import feed
import main

ATOM_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2401.0000{i}v1</id>
    <title>Paper number {i}: Sparse Attention for Long Context</title>
    <summary>We study sparse attention with open code at https://github.com/lab/paper{i}.</summary>
    <published>2024-01-0{i}T00:00:00Z</published>
    <updated>2024-01-0{i}T00:00:00Z</updated>
    <author><name>Author {i}</name></author>
    <category term="cs.CL" />
    <arxiv:comment>Code: https://github.com/lab/paper{i}</arxiv:comment>
  </entry>
</feed>
"""

SEARCH_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/1409.0473v7</id>
    <title>Neural machine translation by jointly learning to align and translate</title>
    <published>2014-09-01T00:00:00Z</published>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/9999.99999v1</id>
    <title>A completely unrelated paper about protein folding</title>
    <published>2024-01-01T00:00:00Z</published>
  </entry>
</feed>
"""


def atom_feed(count: int = 3) -> str:
    head = ATOM_TEMPLATE.split("<entry>")[0]
    body = ATOM_TEMPLATE.split("<entry>")[1].split("</entry>")[0]
    entries = "".join(f"<entry>{body.format(i=index)}</entry>" for index in range(1, count + 1))
    return head + entries + "</feed>"


@pytest.fixture()
def feed_db(tmp_path: Path):
    db.configure(tmp_path / "feed.db")
    db.init_db()
    yield db
    db.clear()


@pytest.fixture()
def parsed_with_refs(tmp_path: Path):
    directory = tmp_path / "parsed"
    directory.mkdir()
    payload = {
        "schema": "researchpilot.structure/1",
        "filename": "1706.03762v7.pdf",
        "sha256": "f" * 64,
        "page_count": 15,
        "meta": {"title": "Attention Is All You Need"},
        "references": {
            "detected": True,
            "count": 3,
            "entries": [
                {"id": "ref-1", "raw": "Layer normalization. arXiv:1607.06450, 2016.", "year": 2016},
                {"id": "ref-2", "raw": "Neural machine translation by jointly learning to align and translate. arXiv:1409.0473, 2014.", "year": 2014},
                {"id": "ref-3", "raw": "Some journal paper without an id. In Proc. of ACL, 2019.", "year": 2019},
            ],
        },
        "stats": {},
        "sections": [],
    }
    (directory / f"{'f' * 64}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return directory


def test_db_roundtrip_and_votes(feed_db):
    items = [
        {"arxiv_id": "2401.00001", "title": "A", "abstract": "x", "published": "2024-01-01T00:00:00Z"},
        {"arxiv_id": "2401.00002", "title": "B", "abstract": "y", "published": "2024-01-02T00:00:00Z"},
    ]
    assert db.upsert_items(items) == 2
    assert db.upsert_items(items) == 2, "重复写入应更新而不是报错"
    assert db.stats()["items"] == 2

    db.set_vote("2401.00001", 1)
    db.set_vote("2401.00002", -1)
    assert db.votes() == {"2401.00001": 1, "2401.00002": -1}

    db.set_vote("2401.00001", 0)
    assert "2401.00001" not in db.votes()


def test_arxiv_tracker_parses_feed():
    items = arxiv_tracker.parse_feed(atom_feed(2))
    assert len(items) == 2
    first = items[0]
    assert first["arxiv_id"] == "2401.00001v1"
    assert first["title"].startswith("Paper number 1")
    assert first["github_url"] == "https://github.com/lab/paper1"
    assert first["categories"] == "cs.CL"


def test_fetch_recent_uses_injected_fetcher():
    captured = {}

    async def fake_fetch(url: str, params: dict) -> str:
        captured.update(params)
        return atom_feed(3)

    items = asyncio.run(arxiv_tracker.fetch_recent(["cs.CL", "cs.LG"], max_results=3, fetcher=fake_fetch))
    assert len(items) == 3
    assert "cat:cs.CL" in captured["search_query"]
    assert captured["sortBy"] == "submittedDate"


def test_fetch_rejects_empty_categories():
    with pytest.raises(arxiv_tracker.ArxivError):
        asyncio.run(arxiv_tracker.fetch_recent([], fetcher=lambda *_: None))


def test_recency_score_decays():
    now = datetime(2024, 2, 1, tzinfo=timezone.utc)
    assert feed.recency_score("2024-02-01T00:00:00Z", now) == pytest.approx(1.0, abs=0.01)
    month = feed.recency_score("2024-01-02T00:00:00Z", now)
    assert 0.3 < month < 0.4
    assert feed.recency_score("not-a-date", now) == 0.0


def test_score_items_explains_and_ranks():
    async def fake_embed(texts):
        vectors = []
        for text in texts:
            lowered = text.lower()
            vectors.append([
                1.0 if "attention" in lowered else 0.0,
                1.0 if "protein" in lowered else 0.0,
                1.0,
            ])
        return vectors

    items = [
        {"arxiv_id": "2401.00001", "title": "Sparse attention", "abstract": "attention",
         "published": "2024-01-31T00:00:00Z", "github_url": "https://github.com/lab/x"},
        {"arxiv_id": "2401.00002", "title": "Protein folding", "abstract": "protein",
         "published": "2023-06-01T00:00:00Z", "github_url": ""},
    ]
    library = [{"title": "Attention Is All You Need", "abstract": "attention"}]

    scored = asyncio.run(feed.score_items(
        items, library, votes={"2401.00002": 1}, embed_fn=fake_embed,
        now=datetime(2024, 2, 1, tzinfo=timezone.utc),
    ))
    assert scored[0]["arxiv_id"] == "2401.00001"
    assert scored[0]["has_code"] is True
    assert "与库内《Attention Is All You Need》最相似" in scored[0]["reason"]
    assert scored[1]["vote"] == 1


def test_score_items_without_library():
    async def fake_embed(texts):
        return [[1.0, 0.0] for _ in texts]

    items = [{"arxiv_id": "2401.00001", "title": "T", "abstract": "A", "published": "2024-01-01T00:00:00Z"}]
    scored = asyncio.run(feed.score_items(items, [], embed_fn=fake_embed))
    assert scored[0]["best_match"] == ""
    assert "库内还没有可比对的论文" in scored[0]["reason"]
    assert scored[0]["relevance"] == 0.0


def test_citation_quality_labels():
    units = [
        {"text": "We use layer normalization [1] in every block.", "section": "3 Model Architecture", "page": 3},
        {"text": "Prior work studies attention [2] and more [1, 2, 3].", "section": "2 Background", "page": 2},
        {"text": "Following Bahdanau et al. [2], we adopt the alignment model.", "section": "4 Experiments", "page": 6},
    ]
    references = [{"id": "ref-1"}, {"id": "ref-2"}, {"id": "ref-3"}]
    report = citation_quality.reference_quality(units, references)

    items = {item["number"]: item for item in report["items"]}
    assert items[1]["level"] == "core"
    assert items[1]["occurrences"] == 2
    assert items[3]["level"] == "perfunctory"
    assert items[3]["signals"]["group"] >= 1
    assert report["counts"]["core"] >= 1
    assert report["note"]


def test_citation_quality_uncited():
    report = citation_quality.reference_quality([], [{"id": "ref-1"}])
    assert report["items"][0]["level"] == "uncited"
    assert report["counts"]["uncited"] == 1


def test_parse_marker_ranges():
    assert citation_quality.parse_marker("[1]") == [1]
    assert citation_quality.parse_marker("[2,3]") == [2, 3]
    assert citation_quality.parse_marker("[1–3]") == [1, 2, 3]
    assert citation_quality.parse_marker("no marker") == []


def test_drilldown_matches_only_above_threshold():
    async def fake_fetch(url: str, params: dict) -> str:
        return SEARCH_TEMPLATE

    references = [
        {"number": 1, "label": "Neural machine translation by jointly learning to align and translate.", "year": 2014},
        {"number": 2, "label": "Some journal paper without an id.", "year": 2019},
        {"number": 3, "label": "Known paper", "arxiv_id": "1607.06450"},
    ]
    results = asyncio.run(drilldown.match_references(references, fetcher=fake_fetch, threshold=0.86))

    statuses = {item["number"]: item["status"] for item in results}
    assert statuses[1] == "matched"
    assert results[0]["best"]["arxiv_id"].startswith("1409.0473")
    assert statuses[2] == "not_found"
    assert "低于阈值" in results[1]["reason"] or "没有搜到" in results[1]["reason"]
    assert statuses[3] == "known"


def test_drilldown_query_is_cleaned():
    captured = {}

    async def fake_fetch(url: str, params: dict) -> str:
        captured.update(params)
        return SEARCH_TEMPLATE

    asyncio.run(drilldown.search_by_title('[7] "Attention Is All You Need"', fetcher=fake_fetch))
    assert captured["search_query"] == 'ti:"Attention Is All You Need"'


def test_feed_refresh_endpoint_stores_and_scores(client, feed_db, monkeypatch):
    async def fake_fetch(categories, max_results):
        return arxiv_tracker.parse_feed(atom_feed(3))

    monkeypatch.setattr(arxiv_tracker, "fetch_recent", fake_fetch)

    response = client.post("/feed/refresh", json={"categories": ["cs.CL"], "max_results": 3})
    assert response.status_code == 200
    assert response.json()["stored"] == 3

    listing = client.get("/feed?limit=10").json()
    assert listing["count"] == 3
    assert listing["items"][0]["score"] >= listing["items"][-1]["score"]
    assert listing["weights"]["relevance"] == 0.5

    vote = client.post("/feed/2401.00001v1/vote", json={"vote": 1})
    assert vote.status_code == 200
    assert vote.json()["stats"]["upvotes"] == 1

    missing = client.post("/feed/does-not-exist/vote", json={"vote": 1})
    assert missing.status_code == 404


def test_feed_refresh_reports_arxiv_error(client, feed_db, monkeypatch):
    async def broken(categories, max_results):
        raise arxiv_tracker.ArxivError("arXiv 抓取失败：timeout")

    monkeypatch.setattr(arxiv_tracker, "fetch_recent", broken)
    response = client.post("/feed/refresh", json={"max_results": 5})
    assert response.status_code == 400
    assert "timeout" in response.json()["detail"]


def test_reference_quality_endpoint(client, parsed_with_refs, monkeypatch):
    monkeypatch.setattr(main, "PARSED_DIR", parsed_with_refs)

    units = [
        {"text": "We use layer normalization [1] and attention [2] here.", "section": "3 Model", "page": 3},
    ]
    monkeypatch.setattr(main, "load_units", lambda filenames: units)

    response = client.get("/papers/reference-quality", params={"filename": "1706.03762v7.pdf"})
    assert response.status_code == 200
    body = response.json()
    assert body["reference_count"] == 3
    assert body["items"][0]["occurrences"] == 1
    assert body["items"][2]["level"] == "uncited"

    missing = client.get("/papers/reference-quality", params={"filename": "nope.pdf"})
    assert missing.status_code == 400


def test_drilldown_endpoint_uses_references(client, parsed_with_refs, monkeypatch):
    monkeypatch.setattr(main, "PARSED_DIR", parsed_with_refs)
    monkeypatch.setattr(main, "load_units", lambda filenames: [
        {"text": "We adopt attention [2] and normalization [1].", "section": "4 Experiments", "page": 5},
    ])

    async def fake_match(references, limit=5, **kwargs):
        return [
            {"number": item["number"], "title": item["label"], "status": "matched",
             "candidates": [{"arxiv_id": "1409.0473", "title": item["label"], "similarity": 0.95}]}
            for item in references
        ]

    monkeypatch.setattr(main.drilldown, "match_references", fake_match)

    response = client.post("/papers/drilldown", json={"filename": "1706.03762v7.pdf", "max_refs": 3})
    assert response.status_code == 200
    body = response.json()
    assert body["considered"] == 3
    assert all(item["status"] == "matched" for item in body["results"])


def test_drilldown_import_rejects_bad_id(client):
    response = client.post("/papers/drilldown/import", json={"arxiv_id": "not-an-id"})
    assert response.status_code == 400

def test_feed_refresh_verifies_github_and_reports_status(client, feed_db, monkeypatch):
    async def fake_fetch(categories, max_results):
        return arxiv_tracker.parse_feed(atom_feed(2))

    async def fake_verify(url):
        return {"status": "verified", "stars": 7}

    monkeypatch.setattr(arxiv_tracker, "fetch_recent", fake_fetch)
    monkeypatch.setattr(arxiv_tracker, "verify_github_repo", fake_verify)

    response = client.post("/feed/refresh", json={"categories": ["cs.CL"], "max_results": 3})
    assert response.status_code == 200

    listing = client.get("/feed?limit=10").json()
    item = listing["items"][0]
    assert item["github_status"] == "verified"
    assert item["github_stars"] == 7
    assert "已验证仓库可访问" in item["reason"]
    assert "auto_refresh" in listing
    assert listing["auto_refresh"]["categories"] == ["cs.CL", "cs.LG"]


def test_refresh_feed_once_can_be_used_by_scheduler(feed_db, monkeypatch):
    async def fake_fetch(categories, max_results, fetcher=None):
        return arxiv_tracker.parse_feed(atom_feed(1))

    async def fake_verify(url):
        return {"status": "not_found", "stars": 0}

    monkeypatch.setattr(arxiv_tracker, "fetch_recent", fake_fetch)
    monkeypatch.setattr(arxiv_tracker, "verify_github_repo", fake_verify)

    result = asyncio.run(main.refresh_feed_once(categories=["cs.CL"], max_results=3))
    assert result == {"fetched": 1, "stored": 1}
    assert main.db.stats()["items"] == 1
    item = main.db.list_items(1)[0]
    assert item["github_status"] == "not_found"


def test_tool_discover_papers_reads_feed(client, feed_db, monkeypatch):
    async def fake_fetch(categories, max_results):
        return arxiv_tracker.parse_feed(atom_feed(2))

    async def fake_verify(url):
        return {"status": "verified", "stars": 5}

    monkeypatch.setattr(arxiv_tracker, "fetch_recent", fake_fetch)
    monkeypatch.setattr(arxiv_tracker, "verify_github_repo", fake_verify)

    assert client.post("/feed/refresh", json={"max_results": 3}).status_code == 200
    response = client.post("/tools/discover_papers", json={"arguments": {"limit": 2}})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["count"] >= 1
    assert result["items"][0]["reason"]
    assert result["weights"]


def test_tool_reference_quality_and_drilldown(client, parsed_with_refs, monkeypatch):
    monkeypatch.setattr(main, "PARSED_DIR", parsed_with_refs)
    monkeypatch.setattr(main, "load_units", lambda filenames: [
        {"text": "We use layer normalization [1] and attention [2] here.", "section": "3 Model", "page": 3},
    ])

    quality = client.post("/tools/reference_quality",
                          json={"arguments": {"filename": "1706.03762v7.pdf", "limit": 2}})
    assert quality.status_code == 200, quality.text
    payload = quality.json()["result"]
    assert payload["counts"]["core"] >= 1
    assert len(payload["items"]) == 2

    async def fake_match(references, limit=5, **kwargs):
        return [
            {"number": item["number"], "title": item["label"], "status": "matched",
             "candidates": [{"arxiv_id": "1409.0473", "title": item["label"], "similarity": 0.95}]}
            for item in references
        ]

    monkeypatch.setattr(main.drilldown, "match_references", fake_match)
    drill = client.post("/tools/drilldown_search",
                        json={"arguments": {"filename": "1706.03762v7.pdf", "max_refs": 2}})
    assert drill.status_code == 200, drill.text
    assert drill.json()["result"]["considered"] == 2
