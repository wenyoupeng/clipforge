FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg adb fonts-noto-cjk curl libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir '.[dashscope]'

COPY assets ./assets
RUN mkdir -p /app/data

EXPOSE 8000
CMD ["uvicorn", "clipforge.web.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
