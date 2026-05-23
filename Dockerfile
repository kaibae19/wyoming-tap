FROM python:3.13-alpine

WORKDIR /app

RUN pip install --no-cache-dir wyoming==1.9.0

COPY wyoming_tap/ /app/wyoming_tap/

ENV LISTEN_HOST=0.0.0.0 \
    LISTEN_PORT=10211 \
    UPSTREAM_HOST=127.0.0.1 \
    UPSTREAM_PORT=10200 \
    SAVE_DIR=/data \
    KEEP_DAYS=0 \
    LOG_LEVEL=INFO

VOLUME ["/data"]

ENTRYPOINT ["python", "-m", "wyoming_tap"]
