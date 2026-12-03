# 地形坡度出图：Web 协调器与工作器共用同一镜像
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OUTPUT_DIR=/app/output \
    TERRAIN_SPAWN_API=http://127.0.0.1:8000

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 拷贝应用代码（terrain 包内含网页静态资源）
COPY terrain /app/terrain

RUN mkdir -p /app/output/logs

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=5s --start-period=10s --retries=12 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3); sys.exit(0 if r.status==200 else 1)"

# 默认启动网页；worker1 服务在 compose 中覆盖 command
CMD ["uvicorn", "terrain.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
