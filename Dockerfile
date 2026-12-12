FROM python:3.13-slim

LABEL org.opencontainers.image.title="iha-yedekli-veri-akisi" \
      org.opencontainers.image.description="İHA telemetrisi için yedekli ve kesintisiz veri akışı" \
      org.opencontainers.image.source="https://github.com/Hazi-0/Yedekli_ve_Kesintisiz_Veri_Akis_Sistemi" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN pip install --no-cache-dir "redis>=5.0"
COPY iha ./iha
RUN useradd --create-home iha
USER iha

ENTRYPOINT ["python", "-m", "iha"]
CMD ["sunucu"]
