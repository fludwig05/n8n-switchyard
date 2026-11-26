FROM python:3.12-slim-bookworm
RUN pip install --no-cache-dir 'nemoguardrails[server]==0.24.1'
COPY manager.py /app/manager.py
RUN useradd --system --uid 10002 --create-home guardrails
USER guardrails
EXPOSE 8080 8000
CMD ["python", "-u", "/app/manager.py"]
