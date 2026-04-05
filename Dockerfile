FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY vibetrader/ vibetrader/
COPY config/ config/

CMD ["python", "-m", "vibetrader"]
