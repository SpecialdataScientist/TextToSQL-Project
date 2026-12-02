FROM python:3.10-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BASE_HOST=0.0.0.0 \
    BASE_PORT=80

WORKDIR /app/text_to_sql_base
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY main.py ./
COPY base_server/ ./base_server/
COPY dataset/db_schema.json ./dataset/

EXPOSE 80
CMD ["python", "main.py"]
