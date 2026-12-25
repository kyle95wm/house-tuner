FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

# ffmpeg: the /watch page converts Dolby audio, which most browsers can't play, to AAC.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY start.sh ./

EXPOSE 8787 8788 8789 8790
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import ssl,urllib.request,sys; c=ssl.create_default_context(cafile='/data/tls/server.crt'); sys.exit(0 if urllib.request.urlopen('https://127.0.0.1:8787/healthz', timeout=4, context=c).status == 200 else 1)"

CMD ["./start.sh"]
