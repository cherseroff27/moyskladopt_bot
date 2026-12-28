FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements-lock.txt ./
RUN pip install --no-cache-dir -r requirements-lock.txt \
    && groupadd --system --gid 10001 ecz \
    && useradd --system --uid 10001 --gid 10001 --no-create-home ecz
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini run_production_database.py run_production_catalog_export.py run_schema_audit.py ./
USER 10001:10001
ENTRYPOINT ["python", "run_production_database.py"]
CMD ["--help"]
