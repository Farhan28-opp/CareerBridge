FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8000 DATABASE_PATH=/app/data/careerbridge.sqlite3
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && groupadd --gid 10001 appuser && useradd --create-home --uid 10001 --gid 10001 appuser && mkdir -p /app/data && chown appuser:appuser /app/data
COPY --chown=appuser:appuser app.py agents.py entrypoint.py ./
COPY --chown=appuser:appuser static ./static
EXPOSE 8000
CMD ["python", "entrypoint.py"]
