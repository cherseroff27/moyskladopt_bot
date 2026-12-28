FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements-lock.txt requirements-thumbnails.txt ./
RUN pip install --no-cache-dir -r requirements-lock.txt -r requirements-thumbnails.txt \
    && pip check \
    && groupadd --system --gid 10001 ecz \
    && useradd --system --uid 10001 --gid 10001 --no-create-home ecz
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini run_production_application.py run_stock_worker.py run_product_image_sync.py ./
USER 10001:10001
ENTRYPOINT ["python", "run_production_application.py"]
CMD ["--help"]
