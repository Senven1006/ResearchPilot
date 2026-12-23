"""打包提交材料：把文档、源码、演示数据整理成可上传网盘的 zip。

用法（在仓库根目录）：
    backend/.venv/Scripts/python.exe tools/package_submission.py

产物：D:/ResearchPilot-提交包/ResearchPilot-作品提交.zip
结构：
    00-先点我.md        说明（在线地址、3 分钟路径、本地运行）
    01-文档/            技术文档、作品介绍文档、项目材料汇总
    02-源码/            git HEAD 的完整源码（不含 .env / 运行数据）
    03-演示数据/        数据可视化用的 CSV
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
PKG = Path("D:/ResearchPilot-提交包")
STAGE = PKG / "ResearchPilot-作品提交"
ZIP = PKG / "ResearchPilot-作品提交.zip"
DESKTOP = Path.home() / "Desktop"
GUIDE = "00-先点我.md"

ONLINE_URL = "http://114.55.81.188:8000"




# ---------------------------------------------------------------- 代码统计同步

EXCLUDED_MODULES = {"bench_long_document.py", "fetch_arxiv_corpus.py", "demo_seed.py"}


def collect_stats() -> dict:
    """从源码与测试里统计数字，避免文档里的用例数 / 接口数 / 工具数各写各的。"""
    backend = ROOT / "backend"
    main_text = (backend / "main.py").read_text(encoding="utf-8")
    tools_text = (backend / "tools.py").read_text(encoding="utf-8")

    tests = 0
    duration = "?"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest"],
            cwd=backend, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=240,
        )
        match = re.search(r"(\d+) passed.*?in ([\d.]+)s", proc.stdout)
        if match:
            tests = int(match.group(1))
            duration = match.group(2)
    except Exception as exc:  # noqa: BLE001
        print(f"警告：测试统计失败（{exc}），改用静态计数")

    if not tests:
        tests = sum(
            1 for path in (backend / "tests").glob("test_*.py")
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.startswith("def test_")
        )

    tools_block = tools_text.split("TOOL_SPECS: list[dict] = [", 1)[1].split("SPEC_BY_NAME", 1)[0]
    default_steps = re.search(r"DEFAULT_MAX_STEPS = (\d+)", tools_text)
    max_steps = re.search(r"MAX_STEPS_LIMIT = (\d+)", tools_text)
    return {
        "tests": tests,
        "duration": duration,
        "routes": len(re.findall(r"@app\.(?:get|post|put|delete)\(", main_text)),
        "tools": len(re.findall(r'"name": "', tools_block)),
        "modules": len([
            path for path in backend.glob("*.py")
            if path.name not in EXCLUDED_MODULES
        ]),
        "default_steps": int(default_steps.group(1)) if default_steps else 4,
        "max_steps": int(max_steps.group(1)) if max_steps else 6,
    }


def sync_docs(stats: dict) -> None:
    """把统计数字写回 README / 技术文档 / 作品介绍，让三份文档和代码一致。"""
    rules: list[tuple[str, str]] = [
        (r"（\d+ 用例）", f"（{stats['tests']} 用例）"),
        (r"\d+ 个离线用例", f"{stats['tests']} 个离线用例"),
        (r"\d+ 个用例", f"{stats['tests']} 个用例"),
        (r"\d+ passed", f"{stats['tests']} passed"),
        (r"(\d+ passed) / [\d.]+s", rf"\1 / {stats['duration']}s"),
        (r"\d+ passed，[\d.]+s", f"{stats['tests']} passed，{stats['duration']}s"),
        (r"\d+ 个用例 [\d.]+s", f"{stats['tests']} 个用例 {stats['duration']}s"),
        (r"(\d+) 个用例 [\d.]+ 秒", f"{stats['tests']} 个用例 {stats['duration']} 秒"),
        (r"(\d+) 个用例，约 [\d.]+ 秒", f"{stats['tests']} 个用例，约 {stats['duration']} 秒"),
        (r"\d+ 个 HTTP 接口", f"{stats['routes']} 个 HTTP 接口"),
        (r"\d+ 个接口", f"{stats['routes']} 个接口"),
        (r"接口清单（\d+ 个）", f"接口清单（{stats['routes']} 个）"),
        (r"\d+ 个路由", f"{stats['routes']} 个路由"),
        (r"\d+ routes", f"{stats['routes']} routes"),
        (r"\d+ 个后端模块", f"{stats['modules']} 个后端模块"),
        (r"\d+ 个 Python 模块", f"{stats['modules']} 个 Python 模块"),
        (r"能力层（\d+ 个模块）", f"能力层（{stats['modules']} 个模块）"),
        (r"\d+ 个带 JSON Schema 的工具", f"{stats['tools']} 个带 JSON Schema 的工具"),
        (r"\d+ 个工具", f"{stats['tools']} 个工具"),
        (r"封装成 \d+ 个工具", f"封装成 {stats['tools']} 个工具"),
        (r"把 \d+ 个工具", f"把 {stats['tools']} 个工具"),
        (r"(\d+) 个工具注册", f"{stats['tools']} 个工具注册"),
        (r"默认 \d+ 步、最多 \d+ 步", f"默认 {stats['default_steps']} 步、最多 {stats['max_steps']} 步"),
        (r"默认 \d+ 步（上限 \d+ 步）", f"默认 {stats['default_steps']} 步（上限 {stats['max_steps']} 步）"),
        (r"最多 \d+ 步（上限 \d+ 步）", f"最多 {stats['default_steps']} 步（上限 {stats['max_steps']} 步）"),
    ]
    for relative in ("README.md", "docs/technical-doc.md", "docs/project-intro.md"):
        path = ROOT / relative
        text = path.read_text(encoding="utf-8")
        for pattern, replacement in rules:
            text = re.sub(pattern, replacement, text)
        path.write_text(text, encoding="utf-8")


def sync_page_counts(tech_pages: int, intro_pages: int) -> None:
    """用重建后 PDF 的真实页数回写 README（再由 build_summary 带进项目材料汇总）。"""
    path = ROOT / "README.md"
    text = path.read_text(encoding="utf-8")
    text = re.sub(
        r"(ResearchPilot-technical-doc\.pdf\)（)\d+( 页）)",
        rf"\g<1>{tech_pages}\g<2>", text,
    )
    text = re.sub(
        r"(ResearchPilot-project-intro\.pdf\)（)\d+( 页）)",
        rf"\g<1>{intro_pages}\g<2>", text,
    )
    path.write_text(text, encoding="utf-8")


def rebuild_docs() -> None:
    """文档数字改完后重生成两份 PDF（与提交包内的 PDF 保持一致）。"""
    subprocess.run([sys.executable, "docs/md_to_pdf.py"], cwd=ROOT, check=True)
    subprocess.run([
        sys.executable, "docs/md_to_pdf.py",
        "--source", "project-intro.md",
        "--out", "ResearchPilot-project-intro.pdf",
        "--title", "ResearchPilot 作品介绍文档",
        "--cover-kind", "作品介绍文档",
        "--subtitle", "项目详情、亮点、AI 技术落地与关键技术",
        "--doc-type", "作品介绍文档（参赛提交）",
    ], cwd=ROOT, check=True)


def git(*args: str) -> str:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                         text=True, encoding="utf-8", errors="replace")
    return out.stdout.replace("\r\n", "\n").strip("\n")


def build_summary() -> str:
    readme = (ROOT / "README.md").read_text(encoding="utf-8").strip("\n")
    doc = (ROOT / "docs" / "technical-doc.md").read_text(encoding="utf-8").strip("\n")
    head = git("rev-parse", "--short", "HEAD")
    total = git("rev-list", "--count", "HEAD")
    subjects = git("log", "--date=short", "--pretty=format:%h%x09%ad%x09%s").splitlines()
    first = git("log", "--reverse", "--date=short", "--pretty=format:%ad").splitlines()[0]
    last = git("log", "-1", "--date=short", "--pretty=format:%ad")
    stats = git("log", "--stat", "--date=short", "--pretty=format:### %h  %ad  %s")

    labels = {"feat": "功能", "fix": "修复", "test": "测试", "docs": "文档",
              "refactor": "重构", "chore": "杂项", "style": "样式", "perf": "性能"}
    counts: Counter[str] = Counter()
    rows = []
    for line in subjects:
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        sha, date, subject = parts
        kind = next((k for k in labels if subject.startswith(f"{k}(") or
                     subject.startswith(f"{k}:")), "other")
        counts[kind] += 1
        rows.append((sha, date, subject))

    lines = [
        "# ResearchPilot 项目材料汇总", "",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "- 代码仓库：https://github.com/Senven1006/ResearchPilot",
        f"- 在线演示：{ONLINE_URL}",
        f"- HEAD `{head}`，共 {total} 次提交", "",
        "本文件由三部分组成：README、技术文档（Markdown 源）、完整 Git 提交记录。", "",
        "---", "", "# 第一部分　README", "", readme, "",
        "---", "", "# 第二部分　技术文档（Markdown 源）", "", doc, "",
        "---", "", "# 第三部分　Git 提交记录", "", "## 概览", "",
        f"- 提交总数：**{total}**", f"- 时间跨度：{first} → {last}",
        "- 类型分布：" + "、".join(
            f"{labels.get(k, '其他')} {v} 次" for k, v in counts.most_common()), "",
        "## 提交清单（最新在前）", "",
        "| # | Commit | 日期 | 提交信息 |", "|---|---|---|---|",
    ]
    for index, (sha, date, subject) in enumerate(rows, start=1):
        lines.append(f"| {index} | `{sha}` | {date} | {subject.replace('|', chr(92) + '|')} |")
    lines += ["", "## 逐次改动统计", "", "```text", stats, "```", ""]
    return "\n".join(lines)


def readme_text(doc_pages: int, intro_pages: int, stats: dict) -> str:
    return f"""# 先点我 · ResearchPilot 作品提交包

**在线演示：<{ONLINE_URL}>**（无需登录，打开即可用）
**演示视频**：见赛事提交表单第 7 项（B 站等公开平台，按赛事要求不使用网盘）
**代码仓库**：https://github.com/Senven1006/ResearchPilot

---

## 一、3 分钟体验路径

1. 打开上面的在线地址，页面右上角应显示「后端已连接」
2. 左侧论文列表点 `ResearchPilot-demo-paper.pdf`（系统生成的示例论文，标题已标注）
3. 输入「实验用了多少张 GPU」→ 回答带 `[证据 1]` 与「第几页、哪一节」，核验面板给出支持度
4. 右侧「写作辅助 → 数据图表」上传 `03-演示数据/training-log.csv` → 生成折线、柱状、三维雷达三张图与图注
5. 左侧「引用关系图」→ 看论文谁引用了谁：圆点越大越关键，紫色是被引最多的核心论文；可拖动缩放，点圆点看被引次数，右侧能生成综述提纲
6. 左侧「自动助手」→ 问「库里有哪几篇论文？哪篇被引最多？」→ 展开每一步它用了什么工具、传了什么、拿回了什么
7. 左侧「找新论文」→ 点「拉取最新论文」（需外网）→ 看推荐理由、点👍/👎；右侧选一篇库内论文 → 「看引用质量」→「找原文」→ 确认后下载入库

## 二、目录说明

| 条目 | 内容 |
|---|---|
| `{GUIDE}` | 本说明 |
| `01-文档/` | 技术文档 PDF（{doc_pages} 页）、作品介绍文档 PDF（{intro_pages} 页）、项目材料汇总（README + 技术文档 + Git 记录） |
| `02-源码/` | 完整源码：`backend/`（FastAPI，含引用图谱）、`frontend/`（React 19）、`Dockerfile`、`render.yaml`、`docs/`、`samples/` |
| `03-演示数据/` | 数据可视化演示用 CSV |

## 三、本地运行（可复现）

```bash
# 方式一：本机直接跑
cd 02-源码/backend
python -m venv .venv && .venv/Scripts/activate     # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # 填入 DEEPSEEK_API_KEY，或本机启动 Ollama
uvicorn main:app --port 8000

cd ../frontend && npm install && npm run dev       # 打开 http://localhost:5173
```

```bash
# 方式二：Docker（与线上实例一致）
cd 02-源码
docker build -t researchpilot .
docker run -d -p 8000:8000 -e DEEPSEEK_API_KEY=sk-xxx -e DEMO_SEED=1 \\
  -v researchpilot-data:/data researchpilot
```

## 四、说明

- 源码**不含任何密钥**：`.env` 未打包，请按 `backend/.env.example` 自行配置。
- 没有本地 Ollama 时自动降级为内置哈希嵌入（384 维），功能完整、检索精度略降，界面会标注当前后端。
- 论文删除默认关闭（`ENABLE_PAPER_DELETE=0`），公网演示不会暴露删除接口；本地要删除时自行设 `ENABLE_PAPER_DELETE=1` 与 `ADMIN_TOKEN`，前端每次删除会提示输入管理员令牌。
- 公网演示默认开启资源保护：IP 级限流、上传频率/每日配额、全局入库并发闸门（`RATE_LIMIT_*`、`UPLOAD_*`、`MAX_CONCURRENT_INGESTS`，见 `backend/.env.example`）。
- 单文档页数上限默认 600 页；线上实例已按 600 页配置，并预置 541 页教材、v7 Transformer 与一批 arXiv feed。
- 离线测试：`cd 02-源码/backend && python -m pytest` → {stats['tests']} 个用例，约 {stats['duration']} 秒，不联网、不依赖模型。
- 代码实测统计：{stats['routes']} 个 HTTP 接口、{stats['tools']} 个 Agent 工具、{stats['modules']} 个后端模块（本文件由 `tools/package_submission.py` 自动统计并同步）。
- 引用图谱：`GET /graph/summary`、`POST /graph/review`；建图用入库时落盘的解析缓存，无需重新解析。
- 前端侧栏另有「引用关系图」「自动助手」「找新论文」三个入口：图谱可拖拽缩放、点圆点看被引次数；自动助手可展开每一步用了什么工具。
"""


def pdf_pages(path: Path) -> int:
    try:
        import pymupdf
        with pymupdf.open(path) as doc:
            return doc.page_count
    except Exception:
        return 0


def main() -> int:
    for stale in (STAGE, ZIP, PKG / "_src.zip"):
        if stale.is_dir():
            shutil.rmtree(stale)
        elif stale.exists():
            stale.unlink()

    STAGE.mkdir(parents=True)
    docs = STAGE / "01-文档"
    docs.mkdir()

    stats = collect_stats()
    sync_docs(stats)
    rebuild_docs()
    print("代码统计：", stats)

    tech_pdf = ROOT / "docs" / "ResearchPilot-technical-doc.pdf"
    intro_pdf = ROOT / "docs" / "ResearchPilot-project-intro.pdf"
    tech_pages = pdf_pages(tech_pdf)
    shutil.copy2(tech_pdf, docs / f"技术文档-{tech_pages}页.pdf")
    intro_pages = pdf_pages(intro_pdf)
    sync_page_counts(tech_pages, intro_pages)
    shutil.copy2(intro_pdf, docs / f"作品介绍文档-{intro_pages}页.pdf")

    summary = build_summary()
    (docs / "项目材料汇总.md").write_text(summary, encoding="utf-8-sig")
    (DESKTOP / "ResearchPilot-项目材料汇总.md").write_text(summary, encoding="utf-8-sig")
    shutil.copy2(intro_pdf, DESKTOP / "作品介绍文档.pdf")

    archive = PKG / "_src.zip"
    subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), "HEAD"],
                   cwd=ROOT, check=True)
    source_files = 0
    with zipfile.ZipFile(archive) as src:
        for name in src.namelist():
            if name.endswith("/"):
                continue
            out = STAGE / "02-源码" / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(src.read(name))
            source_files += 1
    archive.unlink()

    demo = STAGE / "03-演示数据"
    demo.mkdir()
    shutil.copy2(ROOT / "samples" / "training-log.csv", demo / "training-log.csv")
    (STAGE / GUIDE).write_text(readme_text(tech_pages, intro_pages, stats), encoding="utf-8")

    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(STAGE.rglob("*")):
            if path.is_file():
                z.write(path, f"ResearchPilot-作品提交/{path.relative_to(STAGE).as_posix()}")

    with zipfile.ZipFile(ZIP) as z:
        names = z.namelist()
        bad = [n for n in names if n.lower().endswith((".doc", ".docx", "/.env"))]
        print(f"源码文件：{source_files}")
        print(f"包内文件：{len(names)}，大小 {ZIP.stat().st_size / 1024 / 1024:.2f} MB")
        print("敏感文件：", "无" if not bad else bad)
        print("完整性：", z.testzip() or "OK")
        print("顶层条目：", sorted({n.split('/')[1] for n in names}))
        for need in ("citation_graph.py", "test_citation_graph.py"):
            print(("OK  " if any(n.endswith(need) for n in names) else "MISS"), need)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
