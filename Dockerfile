FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEALINTEL_SITE_DIR=/app/site \
    DEALINTEL_DB_PATH=/app/storage/dealintel.db \
    PORT=8080

WORKDIR /app

COPY pyproject.toml README.md ./
COPY collectors/ ./collectors/
COPY pipeline/ ./pipeline/
COPY storage/ ./storage/
COPY site/ ./site/

RUN python -m pipeline.cli render --db-path "${DEALINTEL_DB_PATH}" --site-dir "${DEALINTEL_SITE_DIR}"

EXPOSE 8080

CMD ["sh", "-c", "if [ \"${RUN_COLLECT_ON_START:-0}\" = \"1\" ]; then python -m pipeline.cli run --allow-partial; fi && exec python -m http.server ${PORT:-8080} --directory ${DEALINTEL_SITE_DIR}"]
