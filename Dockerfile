FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY gemini_web2api/ ./gemini_web2api/
RUN python -c "import json; from gemini_web2api.config import DEFAULT_CONFIG; json.dump(dict(DEFAULT_CONFIG, api_keys=[]), open('config.json', 'w'), indent=2)" \
    && useradd --no-log-init --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app
USER 10001
EXPOSE 8081

CMD ["python", "-m", "gemini_web2api", "--config", "/app/config.json"]
