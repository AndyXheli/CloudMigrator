FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CM_DB=/data/cloudmigrator.db
WORKDIR /opt/cloudmigrator
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

# Default user matches www-data (uid 33) so a mounted Nextcloud/ownCloud data dir is readable.
RUN mkdir -p /data && chown 33:33 /data
USER 33:33
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
