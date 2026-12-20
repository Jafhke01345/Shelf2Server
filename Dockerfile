FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 UPC_DATA_DIR=/data UPC_HOST=0.0.0.0 UPC_PORT=8000
WORKDIR /app
COPY pyproject.toml README.md ./
COPY shelf2server ./shelf2server
RUN pip install --no-cache-dir . \
 && useradd --system --uid 1000 upc && mkdir /data && chown upc /data
USER upc
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8000/api/health')" || exit 1
# Listening on the network requires a password: set UPC_PASSWORD (or pass --no-auth on a trusted LAN).
CMD ["python", "-m", "shelf2server"]
