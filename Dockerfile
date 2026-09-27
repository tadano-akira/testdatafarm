FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=config.settings \
    LOGSVC_DATA_DIR=/data/files \
    LOGSVC_WORK_DIR=/data/work     LOGSVC_STORAGE_MARKER_PATH=/data/.testdatafarm-storage     MAIL_DATA_DIR=/data/mail \
    DJANGO_STATIC_ROOT=/app/staticfiles

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --uid 1000 --create-home app && mkdir -p /data /app/staticfiles && chown app:app /data /app/staticfiles
COPY --chown=app:app . .
USER app
EXPOSE 8000
