FROM python:3.11-slim

WORKDIR /srv
COPY pyproject.toml ./
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./
# Longer timeout and retries: slow connections otherwise fail mid-download.
RUN pip install --no-cache-dir --timeout 120 --retries 10 .

EXPOSE 8000
# --timeout-keep-alive 75: longer than nginx's 30 s, so nginx always closes idle connections first.
# --no-access-log: uvicorn's access log includes the query string; nginx logs requests without it.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--timeout-keep-alive", "75", "--no-access-log"]
