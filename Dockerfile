FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=3s --retries=10 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2); sys.exit(0 if r.status == 200 else 1)"

# 内存锁引擎是单进程状态，必须只开 1 个 worker；gthread 提供并发请求能力。
CMD ["gunicorn", "-w", "1", "-k", "gthread", "--threads", "16", \
     "-b", "0.0.0.0:8000", "wsgi:app"]
