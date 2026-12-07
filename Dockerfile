FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    TZ=Europe/London

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY sync.py .

VOLUME ["/data"]
ENTRYPOINT ["python", "/app/sync.py"]
CMD ["--loop"]

LABEL org.opencontainers.image.source="https://github.com/slorek/proportal-gcal" \
      org.opencontainers.image.description="Sync a ProSolution ProPortal / Parent Portal timetable into Google Calendar" \
      org.opencontainers.image.licenses="MIT"
