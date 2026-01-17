FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY tg_magician ./tg_magician

ENV PYTHONUNBUFFERED=1

CMD ["python", "-m", "tg_magician", "--help"]
