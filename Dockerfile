FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN pip install --no-cache-dir "redis>=4.5.0"
COPY iha ./iha
RUN useradd --create-home iha
USER iha

ENTRYPOINT ["python", "-m", "iha"]
CMD ["sunucu"]
