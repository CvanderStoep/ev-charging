FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY ev_charging/ ev_charging/

# Geen root in de container
RUN useradd --create-home appuser
USER appuser

CMD ["python", "-m", "ev_charging.main"]
