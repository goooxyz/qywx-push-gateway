# qywx-push-gateway —— 企业微信应用消息推送网关（无状态、单容器、非 root）
FROM python:3.12-slim

ARG APP_VERSION=1.0.0
ARG BUILD_TIME=""

LABEL org.opencontainers.image.title="qywx-push-gateway" \
      org.opencontainers.image.description="WeCom application message push gateway: accepts arbitrary JSON webhooks plus the legacy /wechat API" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.created="${BUILD_TIME}"

# 让 /healthz 与 / 里报的版本号与镜像 tag 一致（CI 用 git tag 注入 APP_VERSION）
ENV QYWX_VERSION=qywx-push-gateway/${APP_VERSION}

# 构建时间：CI 传 UTC ISO 8601（如 2026-12-09T00:20:00Z）；不传则为空 → app.py 报 dev
ENV QYWX_BUILDTIME=${BUILD_TIME}

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    QYWX_PORT=5105 \
    QYWX_BIND=0.0.0.0 \
    TZ=Asia/Shanghai

WORKDIR /app

# tzdata：slim 镜像不带 /usr/share/zoneinfo，缺它 TZ 与 ZoneInfo 都不生效（时间戳会差 8 小时）
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
 && echo "Asia/Shanghai" > /etc/timezone \
 && useradd --create-home --uid 10001 --shell /usr/sbin/nologin qywx

# 依赖单独成层：改代码不会让 pip 重跑
COPY --chown=qywx:qywx requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=qywx:qywx app.py gunicorn_conf.py ./

# 非 root 用户运行
USER qywx

EXPOSE 5105
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import os,urllib.request,sys;p=os.getenv('QYWX_PORT','5105');sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+p+'/healthz',timeout=2).status==200 else 1)"

# 监听地址/端口由 gunicorn_conf.py 从 QYWX_BIND / QYWX_PORT 读取；
# 单 worker + 16 线程：限流桶是进程内状态，多 worker 会让阈值翻倍且各算各的。
CMD ["gunicorn", "-c", "gunicorn_conf.py", "app:app"]
