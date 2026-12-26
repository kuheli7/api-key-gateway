FROM python:3.11-slim

WORKDIR /srv
COPY pyproject.toml ./
# Only the dependencies: installed with an empty app, which is removed again. This slow step runs
# again only when pyproject.toml changes, not on every code change.
# Longer timeout and retries: slow connections otherwise fail mid-download.
RUN mkdir app && touch app/__init__.py \
    && pip install --no-cache-dir --timeout 120 --retries 10 . \
    && pip uninstall --yes api-key-gateway
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./

EXPOSE 8000
# --timeout-keep-alive 75: longer than nginx's 30 s, so nginx always closes idle connections first.
# --no-access-log: uvicorn's access log includes the query string; nginx logs requests without it.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--timeout-keep-alive", "75", "--no-access-log"]
