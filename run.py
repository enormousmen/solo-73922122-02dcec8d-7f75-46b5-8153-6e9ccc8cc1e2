"""本地直接运行：python run.py  ->  http://127.0.0.1:8000

容器内默认使用 gunicorn（见 Dockerfile）。
"""

from app.web import create_app

app = create_app(preload_classic=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, threaded=True, debug=False)
