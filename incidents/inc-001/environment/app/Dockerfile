FROM python:3.12.16-slim-trixie

# Release builds include migrations up to and including this version prefix.
ARG MIGRATIONS_UP_TO=9999

RUN useradd --uid 10001 --create-home app
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY billing/ billing/
COPY migrations/ migrations/
RUN for f in migrations/*.sql; do \
      v=$(basename "$f" | cut -c1-4); \
      if [ "$v" -gt "$MIGRATIONS_UP_TO" ]; then rm "$f"; fi; \
    done && ls migrations
USER 10001
ENV PYTHONUNBUFFERED=1
CMD ["uvicorn", "billing.api:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
