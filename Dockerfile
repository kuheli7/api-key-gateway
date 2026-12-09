FROM python:3.11-slim

WORKDIR /srv
COPY pyproject.toml ./
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./
# Longer timeout and retries: slow connections otherwise fail mid-download.
RUN pip install --no-cache-dir --timeout 120 --retries 10 .

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
