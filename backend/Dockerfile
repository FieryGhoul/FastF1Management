FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client && rm -rf /var/lib/apt/lists/*
COPY --from=postgres:16 /usr/lib/postgresql/16/bin/pg_dump /usr/local/bin/pg_dump
COPY --from=postgres:16 /usr/lib/postgresql/16/bin/pg_restore /usr/local/bin/pg_restore
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
RUN mkdir -p /cache/fastf1 /cache/on-demand
ENV FASTF1_CACHE=/cache/fastf1 ON_DEMAND_CACHE=/cache/on-demand ON_DEMAND_ENABLED=true
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
