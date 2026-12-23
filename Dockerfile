# ResearchPilot 单容器镜像：构建前端 → 装后端依赖 → 一个进程同时提供 API 与页面
# 构建：docker build -t researchpilot .
# 运行：docker run -p 8000:8000 -e DEEPSEEK_API_KEY=sk-xxx -e DEMO_SEED=1 researchpilot

# ---------- 1) 前端构建 ----------
FROM node:22-alpine AS frontend
# 国内构建时用 --build-arg NPM_REGISTRY=https://registry.npmmirror.com 提速
ARG NPM_REGISTRY=https://registry.npmjs.org
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm config set registry "$NPM_REGISTRY" && npm ci
COPY frontend/ ./
RUN npm run build

# ---------- 2) 后端运行 ----------
FROM python:3.12-slim

# 国内构建时用 --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple 提速
ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FRONTEND_DIST=/app/frontend/dist \
    CHROMA_PATH=/data/chroma \
    PORT=8000

# 国内构建时可传 --build-arg APT_MIRROR=mirrors.aliyun.com，把 Debian 源换到镜像站
ARG APT_MIRROR=
RUN if [ -n "$APT_MIRROR" ]; then \
      sed -i "s|deb.debian.org|$APT_MIRROR|g; s|security.debian.org|$APT_MIRROR|g" \
        /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
    fi \
 && apt-get update \
 && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app/backend
COPY backend/requirements.txt ./
RUN pip install -i "$PIP_INDEX_URL" -r requirements.txt

COPY backend/ ./
COPY --from=frontend /app/frontend/dist /app/frontend/dist

# 数据目录（Chroma 向量库、解析缓存、图表、留档原件）
RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PORT}/health" || exit 1

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
