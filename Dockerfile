# Web service image, e.g. for Hugging Face Spaces. Tests run in E2B, not in this container.
FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ripgrep \
    && rm -rf /var/lib/apt/lists/*

# Hugging Face Spaces runs containers as user 1000.
RUN useradd --create-home --uid 1000 user
WORKDIR /app

# Copy only what the app needs, so a local .env can never end up in the image.
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .

# There is no Docker daemon inside the container.
ENV SANDBOX_BACKEND=e2b
USER user
EXPOSE 7860
CMD ["sh", "-c", "uvicorn src.web:app --host 0.0.0.0 --port ${PORT:-7860}"]
