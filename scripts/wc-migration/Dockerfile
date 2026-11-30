FROM python:3.12-slim

WORKDIR /app
COPY sync_products.py /app/sync_products.py

# Keeps the container alive so Coolify's Scheduled Task can exec into it
# daily and run the sync script. The sync itself needs no third-party
# dependencies (stdlib only).
CMD ["sleep", "infinity"]
