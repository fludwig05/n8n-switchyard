FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install --no-install-recommends -y ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY manager.py viewer.html /app/
RUN useradd --system --uid 10001 --create-home switchyard \
    && mkdir -p /configs /data \
    && chown switchyard:switchyard /configs /data
USER switchyard
EXPOSE 8080 4000
CMD ["python", "-u", "/app/manager.py"]
