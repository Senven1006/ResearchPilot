"""扫描件 OCR 入库链路测试：无文字层的 PDF 也要能进 RAG 与结构化单元。"""

from __future__ import annotations

import asyncio

import fitz
import pytest

import main


def build_scanned_pdf() -> bytes:
    """把一页文字渲染成位图，再做成没有文字层的纯图片 PDF。"""
    source = fitz.open()
    page = source.new_page(width=595, height=842)
    page.insert_text((60, 120), "Sparse attention on eight P100 GPUs", fontsize=16)
    page.insert_text((60, 170), "This scanned page has no text layer at all.", fontsize=14)
    pixmap = page.get_pixmap(dpi=120)
    png = pixmap.tobytes("png")
    source.close()

    scanned = fitz.open()
    target = scanned.new_page(width=595, height=842)
    target.insert_image(target.rect, stream=png)
    content = scanned.tobytes()
    scanned.close()
    return content


def test_scanned_pdf_enters_index_via_ocr(client):
    content = build_scanned_pdf()
    # 确认这份 PDF 确实没有原生文字层
    with fitz.open(stream=content, filetype="pdf") as doc:
        assert not doc[0].get_text("text").strip()

    response = client.post(
        "/papers/index",
        files={"file": ("scanned-attention.pdf", content, "application/pdf")},
    )
    assert response.status_code == 200, response.text

    payload = response.json()
    assert payload["chunks_indexed"] >= 1
    assert payload["units_indexed"] >= 1
    assert payload["ocr_pages"] >= 1
    assert payload["structure"]["structured"] is True

    # 问答检索要能命中 OCR 出来的文字（之前扫描件在这里是 422/空）
    retrieved = asyncio.run(main.hybrid_retrieve("P100 GPUs", ["scanned-attention.pdf"], top_k=3))
    units = retrieved.get("units") or []
    assert units, "扫描件应当可以通过 RAG 检索到"
    assert any("P100" in (unit.get("text") or "") for unit in units)
