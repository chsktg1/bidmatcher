FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock .python-version ./
RUN pip install --no-cache-dir uv==0.13.4 && uv sync --locked --no-dev --no-cache --no-python-downloads \
    && mkdir data reports logs && chown 10001:10001 data reports logs
COPY bidmatcher/ bidmatcher/
COPY config.yaml .
USER 10001:10001
CMD ["python", "-m", "bidmatcher"]
