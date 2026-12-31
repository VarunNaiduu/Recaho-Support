FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8800

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py index.html admin.html agent.html dashboard.html ./

EXPOSE 8800

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8800\")}/health')" || exit 1

CMD ["python", "main.py"]
