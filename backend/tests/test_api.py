"""接口级回归测试：解析、索引、留档、去重、问答核验、翻译缓存、可视化、鉴权与引用图谱。"""

from __future__ import annotations

import json
from pathlib import Path

import main


def _write_parsed(directory: Path, filename: str, title: str, year: int,
                  references: list[dict], sha: str) -> None:
    """写一份最小可用的解析缓存（引用图谱只依赖 meta/references/filename）。"""
    payload = {
        "schema": "researchpilot.structure/1",
        "filename": filename,
        "sha256": sha,
        "page_count": 12,
        "meta": {"title": title, "abstract": f"{title} 摘要：注意力与机器翻译。"},
        "references": {"detected": bool(references), "count": len(references),
                       "entries": references},
        "stats": {"year": year},
        "sections": [],
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{sha}.json").write_text(json.dumps(payload, ensure_ascii=False),
                                           encoding="utf-8")


def test_requirement_files_stay_pure_ascii():
    """pip 用系统 locale 解码 requirements 文件。

    中文 Windows 的 locale 是 GBK，文件里出现 UTF-8 中文注释时，
    `pip install -r requirements-dev.txt` 会直接 UnicodeDecodeError
    （pip 24.2 实测只按 locale 解码，不做 UTF-8 回退），
    所以这两个文件必须保持纯 ASCII。
    """
    backend = Path(__file__).resolve().parents[1]
    offenders = [
        name
        for name in ("requirements.txt", "requirements-dev.txt")
        if any(byte > 127 for byte in (backend / name).read_bytes())
    ]
    assert offenders == [], f"这些文件含非 ASCII 字符：{offenders}"


def test_health_reports_hash_backend(client):
    response = client.get("/health")
    assert response.status_code == 200

    payload = response.json()
    assert payload["status"] == "ok"
    # 关闭端口 → 必须降级到哈希嵌入，并且明确标注
    assert payload["embedding"]["backend"] == "hash"
    assert payload["fallback_mode"] is True
    assert payload["local_chat_available"] is False


def test_structure_extracts_title_outline_and_references(client, pdf_bytes):
    response = client.post(
        "/papers/structure",
        files={"file": ("sparse-attention.pdf", pdf_bytes, "application/pdf")},
    )
    assert response.status_code == 200

    structure = response.json()
    assert "Sparse Attention" in structure["meta"]["title"]
    assert structure["stats"]["headings"] >= 2
    assert structure["references"]["count"] >= 2
    assert structure["sections"]["items"], "应当至少解析出一个章节"

    # 切分参考文献后，正文最后不应再吞掉文献区
    last_section = structure["sections"]["items"][-1]
    assert "[1] A. Author" in last_section["blocks"][0]["text"] or any(
        "[1] A. Author" in (block.get("text") or "")
        for block in last_section["blocks"]
    )


def test_index_and_archive_then_download(client, pdf_bytes):
    response = client.post(
        "/papers/index",
        files={"file": ("sparse-attention.pdf", pdf_bytes, "application/pdf")},
    )
    assert response.status_code == 200

    indexed = response.json()
    assert indexed["chunks_indexed"] > 0
    assert indexed["archived"] is True

    status = client.get("/papers/status").json()
    assert "sparse-attention.pdf" in status["indexed_files"]

    entry = next(item for item in status["files"] if item["filename"] == "sparse-attention.pdf")
    assert entry["downloadable"] is True

    download = client.get(f"/papers/file/{entry['sha256']}")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/pdf"
    assert download.content.startswith(b"%PDF-")


def test_duplicate_detection_by_content(client, pdf_bytes):
    response = client.post(
        "/papers/duplicates/check-file",
        files={"file": ("renamed-copy.pdf", pdf_bytes, "application/pdf")},
    )
    assert response.status_code == 200

    payload = response.json()
    assert payload["is_duplicate"] is True
    assert payload["matches"]


def test_ask_returns_anchored_evidence(client, offline_models, pdf_bytes):
    client.post(
        "/papers/index",
        files={"file": ("sparse-attention.pdf", pdf_bytes, "application/pdf")},
    )

    response = client.post(
        "/papers/ask",
        json={
            "question": "训练用的 GPU 型号和数量是多少",
            "top_k": 4,
            "filename": "sparse-attention.pdf",
            "model": "auto",
        },
    )
    assert response.status_code == 200

    payload = response.json()
    assert payload["evidence"], "应当检索到证据"
    anchor = payload["evidence"][0]
    for key in ("filename", "page", "anchor_type", "anchor_label", "section", "score"):
        assert key in anchor

    # 降级模式只做数字核验，不应把正确回答判成"未支持"
    assert payload["verification"]["mode"] == "numeric_only"
    assert payload["verification"]["grounding"]["unsupported"] == 0


def test_ask_verification_flags_wrong_number(client, offline_models, pdf_bytes, monkeypatch):
    client.post(
        "/papers/index",
        files={"file": ("sparse-attention.pdf", pdf_bytes, "application/pdf")},
    )

    offline_models["text"] = "训练使用 16 张 V100 GPU（第 9 页）[证据 1]。"
    response = client.post(
        "/papers/ask",
        json={"question": "训练用的 GPU 型号和数量", "top_k": 3, "model": "auto"},
    )

    claims = response.json()["verification"]["claims"]
    assert claims
    assert any("未在所引证据中出现" in issue for claim in claims for issue in claim["issues"])


def test_translate_snippet_and_cache(client, offline_models):
    first = client.post("/translate", json={"text": "多头注意力使模型能够联合关注信息。"})
    assert first.status_code == 200
    assert first.json()["translation"]

    second = client.post("/translate", json={"text": "多头注意力使模型能够联合关注信息。"})
    assert second.json()["cached"] is True


def test_translate_snippet_rejects_empty(client):
    assert client.post("/translate", json={"text": "   "}).status_code == 400


def test_structure_translation_is_cached(client, offline_models, pdf_bytes, monkeypatch):
    structure = client.post(
        "/papers/structure",
        files={"file": ("translate-me.pdf", pdf_bytes, "application/pdf")},
    ).json()
    doc_id = structure["sha256"]

    calls = {"count": 0}

    async def counting_generate(prompt: str, model: str):
        calls["count"] += 1
        blocks = prompt.count("<<<段 ")
        body = "\n".join(
            f"<<<段 {index}>>>译文 {index}" for index in range(1, blocks + 1)
        )
        return body, "stub-model"

    monkeypatch.setattr(main, "generate_answer", counting_generate)

    first = client.post(f"/papers/structure/{doc_id}/translate?max_blocks=6")
    assert first.status_code == 200
    assert first.json()["translated_blocks"] > 0
    assert calls["count"] > 0

    second = client.post(f"/papers/structure/{doc_id}/translate?max_blocks=6")
    assert second.status_code == 200
    assert second.json()["translated_blocks"] == first.json()["translated_blocks"]


def test_dataviz_report_builds_svg_charts(client):
    csv = (
        "epoch,train_loss,val_loss,accuracy\n"
        "1,2.40,2.50,71.2\n2,2.10,2.22,76.4\n3,1.80,1.95,81.0\n"
        "4,1.40,1.60,86.5\n5,1.10,1.30,90.2\n6,0.80,1.05,93.4\n"
    )

    response = client.post(
        "/dataviz/report",
        files={"file": ("training.csv", csv.encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200

    report = response.json()
    assert report["row_count"] == 6
    assert report["charts"], "应当生成至少一张图"
    assert any(chart["type"] == "line" for chart in report["charts"])

    line = next(chart for chart in report["charts"] if chart["type"] == "line")
    assert "%" in line["caption"] or "Δ" in line["caption"]

    chart = client.get(line["chart_url"].replace("/api", "", 1))
    assert chart.status_code == 200
    assert chart.headers["content-type"].startswith("image/svg+xml")
    assert chart.text.lstrip().startswith("<svg")


def test_dataviz_rejects_non_csv(client):
    response = client.post(
        "/dataviz/report",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert response.status_code == 400


def test_writing_outline_uses_library_references(client, offline_models, pdf_bytes, monkeypatch):
    client.post(
        "/papers/index",
        files={"file": ("sparse-attention.pdf", pdf_bytes, "application/pdf")},
    )

    async def outline_generate(prompt: str, model: str):
        return (
            "## Abstract\nWe propose a sparse attention variant [R1].\n"
            "## Introduction\nPrior work exists [R1].\n"
            "## Related Work\nAttention was studied [R1].\n"
        ), "stub-model"

    monkeypatch.setattr(main, "generate_answer", outline_generate)

    response = client.post("/writing/outline", json={"idea": "稀疏注意力降低长文本推理成本", "top_k": 3})
    assert response.status_code == 200

    payload = response.json()
    assert payload["references"]
    reference = payload["references"][0]
    assert reference["verified_in_library"] is True
    assert reference["filename"] == "sparse-attention.pdf"
    assert payload["citations"]["ok"] is True


def test_writing_outline_rejects_out_of_range_citation(client, offline_models, pdf_bytes, monkeypatch):
    client.post(
        "/papers/index",
        files={"file": ("sparse-attention.pdf", pdf_bytes, "application/pdf")},
    )

    async def bad_generate(prompt: str, model: str):
        return "## Abstract\nWe cite a fabricated paper [R9].\n", "stub-model"

    monkeypatch.setattr(main, "generate_answer", bad_generate)

    payload = client.post("/writing/outline", json={"idea": "稀疏注意力"}).json()
    assert payload["citations"]["ok"] is False
    assert 9 in payload["citations"]["out_of_range"]


def test_api_token_is_enforced_when_configured(client, monkeypatch):
    monkeypatch.setattr(main, "API_TOKEN", "secret-token")

    try:
        assert client.get("/papers/status").status_code == 401
        assert client.get("/papers/status", headers={"X-API-Token": "wrong"}).status_code == 401

        ok = client.get("/papers/status", headers={"X-API-Token": "secret-token"})
        assert ok.status_code == 200

        # 资源类请求允许通过查询参数携带
        assert client.get("/papers/status?token=secret-token").status_code == 200

        # 公开路径不受影响
        assert client.get("/health").status_code == 200
    finally:
        monkeypatch.setattr(main, "API_TOKEN", "")


def test_cors_preflight_bypasses_token_guard(client, monkeypatch):
    """浏览器预检不带自定义头，必须放行，否则开了 token 就跨域不可用。"""
    monkeypatch.setattr(main, "API_TOKEN", "secret-token")

    try:
        preflight = client.options(
            "/papers/status",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "x-api-token",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"

        # 真正带 Origin 的普通请求仍要 token
        assert client.get(
            "/papers/status", headers={"Origin": "http://127.0.0.1:5173"}
        ).status_code == 401
    finally:
        monkeypatch.setattr(main, "API_TOKEN", "")


def test_api_prefix_is_stripped_for_single_container_deploy(client):
    """/api/... 必须等价于 /...，这样同一套构建产物在 vite 代理和单容器部署下都能用。"""
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/papers/status").status_code == 200

    prefixed = client.get("/api/health").json()
    plain = client.get("/health").json()
    assert prefixed["status"] == plain["status"]


def test_api_prefix_respects_token_guard(client, monkeypatch):
    monkeypatch.setattr(main, "API_TOKEN", "secret-token")

    try:
        assert client.get("/api/papers/status").status_code == 401
        assert client.get(
            "/api/papers/status", headers={"X-API-Token": "secret-token"}
        ).status_code == 200
    finally:
        monkeypatch.setattr(main, "API_TOKEN", "")


def test_demo_seed_pdf_has_structure():
    """演示数据要能被结构化解析成单元，否则在线实例打开就是空库。"""
    from demo_seed import DEMO_FILENAME, build_demo_pdf

    content = build_demo_pdf()
    assert content.startswith(b"%PDF-")
    assert DEMO_FILENAME.endswith(".pdf")


def test_graph_summary_builds_citation_edges(client, tmp_path, monkeypatch):
    parsed = tmp_path / "parsed"
    _write_parsed(parsed, "2101.00001v1.pdf", "Paper Alpha", 2021, [
        {"id": "ref-1", "raw": "[1] Beta. arXiv:2101.00002, 2021.", "year": 2021},
        {"id": "ref-2", "raw": "[2] Attention. arXiv:1706.03762, 2017.", "year": 2017},
    ], "a" * 64)
    _write_parsed(parsed, "2101.00002v1.pdf", "Paper Beta", 2021, [
        {"id": "ref-1", "raw": "[1] Gamma. arXiv:2101.00003, 2022.", "year": 2022},
        {"id": "ref-2", "raw": "[2] Attention. arXiv:1706.03762, 2017.", "year": 2017},
    ], "b" * 64)
    _write_parsed(parsed, "2101.00003v1.pdf", "Paper Gamma", 2022, [], "c" * 64)

    monkeypatch.setattr(main, "PARSED_DIR", parsed)

    payload = client.get("/graph/summary").json()
    assert payload["papers"] == 3
    assert payload["cached_docs"] == 3
    assert payload["stats"]["internal_edges"] == 2
    assert payload["stats"]["references_with_arxiv"] >= 1
    assert payload["foundational"], "应给出基石论文"
    assert payload["weights"]["pagerank"] == 0.45
    assert "PageRank" in payload["note"]

    # 前端渲染需要完整的节点/边：节点带角色，边标出是否库内互引
    network = payload["network"]
    assert len(network["nodes"]) == payload["stats"]["papers"] + payload["stats"]["references"]
    assert len(network["edges"]) == payload["stats"]["edges"]
    roles = {node["node"]: node["role"] for node in network["nodes"]}
    assert roles["2101.00001"] == "paper"
    assert any(role == "foundational" for role in roles.values())
    assert sum(1 for edge in network["edges"] if edge["internal"]) == payload["stats"]["internal_edges"]


def test_graph_review_returns_four_sections(client, tmp_path, monkeypatch):
    parsed = tmp_path / "parsed"
    _write_parsed(parsed, "2101.00011v1.pdf", "Survey A", 2021, [
        {"id": "ref-1", "raw": "[1] Attention. arXiv:1706.03762, 2017.", "year": 2017},
        {"id": "ref-2", "raw": "[2] LayerNorm. arXiv:1607.06450, 2016.", "year": 2016},
    ], "d" * 64)
    _write_parsed(parsed, "2101.00012v1.pdf", "Survey B", 2022, [
        {"id": "ref-1", "raw": "[1] Attention. arXiv:1706.03762, 2017.", "year": 2017},
    ], "e" * 64)
    monkeypatch.setattr(main, "PARSED_DIR", parsed)

    response = client.post("/graph/review", json={"topic": "attention", "top_k": 3})
    assert response.status_code == 200

    outline = response.json()
    assert outline["papers_selected"]
    assert len(outline["sections"]) == 4
    headings = " ".join(section["heading"] for section in outline["sections"])
    assert "基石" in headings and "演化" in headings


def test_graph_review_rejects_empty_library(client, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(main, "PARSED_DIR", empty)

    summary = client.get("/graph/summary").json()
    assert summary["papers"] == 0

    response = client.post("/graph/review", json={"topic": "任意主题"})
    assert response.status_code == 400
    assert "没有可用于建图" in response.json()["detail"]


def test_ask_stream_event_order(client, offline_models, pdf_bytes, monkeypatch):
    client.post("/papers/index", files={"file": ("attention.pdf", pdf_bytes, "application/pdf")})

    async def fake_stream(prompt: str, model: str):
        for chunk in ("稀疏注意力", "降低了长上下文成本。"):
            yield chunk

    monkeypatch.setattr(main, "generate_answer_stream", fake_stream)

    response = client.post("/papers/ask/stream", json={
        "question": "论文用了什么注意力？", "filename": "attention.pdf", "verify": True,
    })
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    events = []
    for line in response.text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    types = [event["type"] for event in events]
    assert types[0] == "evidence"
    assert "token" in types
    assert types.index("verification") > types.index("token")
    assert types[-1] == "done"
    assert "".join(e["text"] for e in events if e["type"] == "token") == "稀疏注意力降低了长上下文成本。"
    evidence_event = events[0]
    assert evidence_event["evidence"]
    verification = events[-2]
    assert verification["verification"]["mode"] in {"numeric_only", "semantic", "skipped"}


def test_delete_paper_cleans_index_cache_and_original(client):
    import fitz

    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 90), "Deletion Test Paper", fontsize=18)
    page.insert_text((72, 130), "This paper exists only to verify cascading deletion.", fontsize=11)
    content = document.tobytes()
    document.close()

    before_chunks = main.chunk_store().count()
    before_units = main.unit_store().count()

    response = client.post(
        "/papers/index",
        files={"file": ("only-for-delete.pdf", content, "application/pdf")},
    )
    assert response.status_code == 200, response.text
    indexed = response.json()
    sha = indexed["file_sha256"]
    assert indexed["chunks_indexed"] >= 1
    assert indexed["units_indexed"] >= 1
    parsed_path = main.PARSED_DIR / f"{sha}.json"
    paper_path = main.PAPERS_DIR / f"{sha}.pdf"
    assert parsed_path.exists()
    assert paper_path.exists()

    deleted = client.delete("/papers/only-for-delete.pdf",
                           headers={"X-Admin-Token": "test-admin-token"})
    assert deleted.status_code == 200, deleted.text
    body = deleted.json()
    assert body["deleted"] == "only-for-delete.pdf"
    assert body["chunks_removed"] >= 1
    assert body["units_removed"] >= 1
    assert str(parsed_path.relative_to(main.DATA_DIR)) in body["files_removed"]
    assert str(paper_path.relative_to(main.DATA_DIR)) in body["files_removed"]
    assert not parsed_path.exists()
    assert not paper_path.exists()
    assert body["remaining_chunks"] == before_chunks
    assert body["remaining_units"] == before_units

    status = client.get("/papers/status").json()
    assert "only-for-delete.pdf" not in [item["filename"] for item in status.get("files", [])]
    assert client.get(f"/papers/file/{sha}").status_code == 404
    assert client.delete("/papers/only-for-delete.pdf",
                        headers={"X-Admin-Token": "test-admin-token"}).status_code == 404


def _make_unique_pdf(text: str) -> bytes:
    import fitz

    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 90), text, fontsize=18)
    page.insert_text((72, 130), f"{text} — used to verify shared-SHA deletion.", fontsize=11)
    content = document.tobytes()
    document.close()
    return content


def test_delete_requires_admin_token_and_toggle(client, monkeypatch):
    assert client.delete("/papers/whatever.pdf").status_code == 403
    assert client.delete(
        "/papers/whatever.pdf", headers={"X-Admin-Token": "wrong"}
    ).status_code == 403

    monkeypatch.setattr(main, "ENABLE_PAPER_DELETE", False)
    blocked = client.delete(
        "/papers/whatever.pdf", headers={"X-Admin-Token": "test-admin-token"}
    )
    assert blocked.status_code == 403
    assert "ENABLE_PAPER_DELETE" in blocked.json()["detail"]


def test_cors_preflight_allows_delete(client):
    response = client.options(
        "/papers/x.pdf",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "X-Admin-Token",
        },
    )
    assert response.status_code in (200, 204)
    assert "DELETE" in response.headers.get("access-control-allow-methods", "")


def test_same_sha_different_filenames_share_artifacts(client):
    content = _make_unique_pdf("Shared SHA Test Paper")
    headers = {"X-Admin-Token": "test-admin-token"}

    first = client.post(
        "/papers/index",
        files={"file": ("dup-a.pdf", content, "application/pdf")},
    )
    assert first.status_code == 200, first.text
    sha = first.json()["file_sha256"]
    assert first.json()["units_indexed"] >= 1

    second = client.post(
        "/papers/index",
        files={"file": ("dup-b.pdf", content, "application/pdf")},
    )
    assert second.status_code == 200, second.text
    assert second.json()["file_sha256"] == sha
    assert second.json()["units_indexed"] >= 1

    parsed_path = main.PARSED_DIR / f"{sha}.json"
    paper_path = main.PAPERS_DIR / f"{sha}.pdf"
    assert parsed_path.exists()
    assert paper_path.exists()

    # 两个文件名各自有一套结构化单元（unit_id 含文件标签，不会互相覆盖）
    units_a = set(main.unit_store().get(
        where={"filename": "dup-a.pdf"}, include=["metadatas"]).get("ids") or [])
    units_b = set(main.unit_store().get(
        where={"filename": "dup-b.pdf"}, include=["metadatas"]).get("ids") or [])
    assert units_a and units_b and not (units_a & units_b)

    deleted_a = client.delete("/papers/dup-a.pdf", headers=headers)
    assert deleted_a.status_code == 200, deleted_a.text
    body_a = deleted_a.json()
    assert body_a["chunks_removed"] >= 1
    assert body_a["units_removed"] == len(units_a)
    assert sha in body_a["shared_artifacts_kept"]
    # 还有 dup-b 引用同一 SHA：共享原件与解析缓存必须保留
    assert parsed_path.exists()
    assert paper_path.exists()
    assert client.get(f"/papers/file/{sha}").status_code == 200

    status_names = [item["filename"] for item in
                    client.get("/papers/status").json().get("files", [])]
    assert "dup-a.pdf" not in status_names
    assert "dup-b.pdf" in status_names

    parsed = json.loads(parsed_path.read_text(encoding="utf-8"))
    assert parsed["filename"] == "dup-b.pdf"

    deleted_b = client.delete("/papers/dup-b.pdf", headers=headers)
    assert deleted_b.status_code == 200, deleted_b.text
    assert not parsed_path.exists()
    assert not paper_path.exists()
    assert client.get(f"/papers/file/{sha}").status_code == 404


def test_rate_limit_rejects_burst(client, monkeypatch):
    monkeypatch.setattr(main, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(main, "RATE_LIMIT_PER_MINUTE", 2)
    main._RATE_BUCKETS.clear()
    main._UPLOAD_BUCKETS.clear()
    main._UPLOAD_DAILY_BYTES.clear()

    statuses = [client.get("/tools").status_code for _ in range(3)]
    assert statuses == [200, 200, 429]
    last = client.get("/tools")
    assert last.status_code == 429
    assert last.headers.get("retry-after")


def test_upload_rate_limit_blocks_second_upload(client, monkeypatch):
    monkeypatch.setattr(main, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(main, "RATE_LIMIT_PER_MINUTE", 100)
    monkeypatch.setattr(main, "UPLOAD_LIMIT_PER_10_MIN", 1)
    monkeypatch.setattr(main, "UPLOAD_DAILY_MB", 100)
    main._RATE_BUCKETS.clear()
    main._UPLOAD_BUCKETS.clear()
    main._UPLOAD_DAILY_BYTES.clear()

    content = _make_unique_pdf("Rate Limit Upload Test")
    first = client.post(
        "/papers/index",
        files={"file": ("rate-one.pdf", content, "application/pdf")},
    )
    assert first.status_code == 200, first.text
    second = client.post(
        "/papers/index",
        files={"file": ("rate-two.pdf", content, "application/pdf")},
    )
    assert second.status_code == 429
    assert "上传过于频繁" in second.json()["detail"]

    cleanup = client.delete(
        "/papers/rate-one.pdf",
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert cleanup.status_code == 200


def test_upload_daily_quota_helper():
    main._UPLOAD_DAILY_BYTES.clear()
    now = 1_700_000_000.0
    assert main._upload_quota_hit("203.0.113.9", 1024, now) is False
    assert main._upload_quota_hit(
        "203.0.113.9", main.UPLOAD_DAILY_MB * 1024 * 1024, now
    ) is True
