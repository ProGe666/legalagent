FROM python:3.11-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY schemas ./schemas

RUN pip install --no-cache-dir .

EXPOSE 8081

CMD ["tax-legal-change", "serve-webhook", "--host", "0.0.0.0", "--port", "8081", "--state-dir", "/data/state", "--out-dir", "/data/reports"]
