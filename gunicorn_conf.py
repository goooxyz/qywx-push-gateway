"""Gunicorn 配置：监听地址与端口从环境变量读取，Docker 与 python app.py 行为一致。

QYWX_BIND / QYWX_PORT 默认 0.0.0.0:5105。
workers 固定 1：限流桶是进程内状态，多 worker 会让阈值翻倍且各算各的。
"""

import os

bind = f"{os.getenv('QYWX_BIND', '0.0.0.0')}:{os.getenv('QYWX_PORT', '5105')}"
workers = 1
worker_class = "gthread"
threads = 16
accesslog = "-"
errorlog = "-"
# 只记路径不记 query：webhook 的 key 允许放在 URL 上，默认访问日志会把整行请求打出来，
# 等于把安全码写进容器日志。%(U)s = 不含 query 的路径。
access_log_format = '%(h)s %(t)s "%(m)s %(U)s" %(s)s %(b)s "%(a)s" %(L)s'
