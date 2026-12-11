# 旧光盘 ZIP 页名编码修复服务
# 纯 Python 标准库实现，无第三方运行时依赖，镜像体积与 RSS 占用最小。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_DATA_DIR=/data \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000

WORKDIR /app

# 仅拷贝应用代码（.dockerignore 已排除数据与样例目录）
COPY app/ /app/app/

# 非 root 用户运行；/data 为上传与会话工作目录
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data /app
USER appuser

EXPOSE 8000

# 容器内轻量健康检查：标准库 http 客户端访问 /health
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status==200 else 1)"

CMD ["python", "-m", "app.server"]
