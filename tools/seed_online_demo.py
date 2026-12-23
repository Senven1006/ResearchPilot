"""把评委最需要的演示数据预置进线上实例（幂等）。

用法（在仓库根目录）：
    backend/.venv/Scripts/python.exe tools/seed_online_demo.py

做的事：
1. 检查 1706.03762v7.pdf 是否已在库内，不在则上传；
2. 检查 541 页教材《Understanding Deep Learning》是否已在库内，不在则上传并走
   完整解析 / OCR / 索引管线（线上需 MAX_PAGES >= 541）；
3. 触发一次 arXiv feed 抓取，保证「找新论文」有数据；
4. 打印核验结果（论文数、页数、feed 条数、自动追踪配置）。

教材默认路径为 D:/影音/UnderstandingDeepLearning_13_10_23_C.pdf，可用 --book 指定；
如教材不在本机，传 --skip-book 只做其余步骤。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import httpx

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BOOK = Path(r"D:\影音\UnderstandingDeepLearning_13_10_23_C.pdf")
TRANSFORMER_V7 = ROOT / "data" / "graphcorpus" / "papers" / "1706.03762v7.pdf"
BOOK_FILENAME = "UnderstandingDeepLearning_13_10_23_C.pdf"


def library_files(client: httpx.Client, base: str) -> list[str]:
    payload = client.get(base + "/api/papers/status").json()
    return [
        str(item.get("filename") or item.get("name") or item)
        for item in payload.get("files") or []
    ]


def upload_pdf(client: httpx.Client, base: str, path: Path) -> dict:
    print(f"上传 {path.name}（{path.stat().st_size / 1024 / 1024:.1f} MB）…")
    started = time.time()
    with path.open("rb") as handle:
        response = client.post(
            base + "/api/papers/index",
            params={"structure": "true"},
            files={"file": (path.name, handle, "application/pdf")},
        )
    response.raise_for_status()
    payload = response.json()
    print(
        f"完成：{payload.get('page_count')} 页，chunks={payload.get('chunks_indexed')}，"
        f"units={payload.get('units_indexed')}，OCR 页={payload.get('ocr_pages')}，"
        f"用时 {time.time() - started:.1f}s"
    )
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://114.55.81.188:8000")
    parser.add_argument("--book", type=Path, default=DEFAULT_BOOK)
    parser.add_argument("--skip-book", action="store_true")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    with httpx.Client(timeout=httpx.Timeout(connect=15, read=1200, write=120, pool=30)) as client:
        health = client.get(base + "/api/health")
        health.raise_for_status()
        print("在线实例：", health.json().get("status"), "| 现有论文文件数：", len(library_files(client, base)))

        files = library_files(client, base)
        if "1706.03762v7.pdf" not in files:
            if TRANSFORMER_V7.exists():
                upload_pdf(client, base, TRANSFORMER_V7)
            else:
                print("警告：本机缺少 1706.03762v7.pdf，跳过")
        else:
            print("v7 Transformer 已在库内")

        files = library_files(client, base)
        if any("UnderstandingDeepLearning" in name for name in files):
            print("541 页教材已在库内")
        elif args.skip_book:
            print("按参数跳过教材上传")
        elif not args.book.exists():
            print(f"警告：找不到教材 {args.book}，跳过")
        else:
            upload_pdf(client, base, args.book)

        try:
            refreshed = client.post(base + "/api/feed/refresh", json={"max_results": 40})
            refreshed.raise_for_status()
            print("feed 抓取：", refreshed.json().get("fetched"), "条新增/更新")
        except Exception as exc:  # noqa: BLE001
            print("警告：feed 抓取失败（可稍后手动刷新）：", exc)

        feed = client.get(base + "/api/feed?limit=1").json()
        health = client.get(base + "/api/health").json()
        files = library_files(client, base)
        print("—— 预置结果 ——")
        print("论文文件数：", len(files))
        print("教材已入库：", any("UnderstandingDeepLearning" in name for name in files))
        print("v7 Transformer：", "1706.03762v7.pdf" in files)
        print("feed：", feed.get("stats"), "| auto_refresh:", feed.get("auto_refresh"))
        print("chroma_chunks：", health.get("chroma_chunks"), "| structured_units：", health.get("structured_units"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
