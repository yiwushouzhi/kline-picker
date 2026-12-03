FROM python:3.13-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    KLINE_DATA_DIR=/data \
    PORT=8080

# 手机版只依赖取数与条件计算，不需要 PySide6
RUN pip install --no-cache-dir numpy pandas requests

COPY data.py dsl.py web_app.py ./
COPY web ./web

VOLUME ["/data"]
EXPOSE 8080

# 必须通过 KLINE_WEB_PASSWORD 设置访问密码
CMD ["python", "web_app.py", "--host", "0.0.0.0", "--port", "8080"]
