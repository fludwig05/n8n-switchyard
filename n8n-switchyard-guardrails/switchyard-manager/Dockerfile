FROM rust:1.96.1-bookworm AS builder
RUN cargo install --locked switchyard-server --version 0.2.0 --root /opt/switchyard

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install --no-install-recommends -y ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /opt/switchyard/bin/switchyard-server /usr/local/bin/switchyard-server
COPY manager.py /app/manager.py
RUN useradd --system --uid 10001 --create-home switchyard \
    && mkdir -p /configs /data \
    && chown switchyard:switchyard /configs /data
USER switchyard
EXPOSE 8080 4000
CMD ["python", "-u", "/app/manager.py"]
