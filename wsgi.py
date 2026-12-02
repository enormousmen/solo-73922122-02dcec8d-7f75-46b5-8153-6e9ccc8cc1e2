"""Gunicorn / WSGI 入口：docker-compose 中使用 ``wsgi:app``。

注意：锁引擎是进程内状态，compose 命令固定 1 个 worker。
"""

from app.web import create_app

app = create_app(preload_classic=True)
