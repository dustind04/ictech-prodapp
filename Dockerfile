# icTech Services — production tooling for Immanuel Church.
# Python only. No Node. No webpack. Builds in ~60 seconds on a Pi.
FROM python:3.11-slim-bookworm

WORKDIR /usr/src/app

# Install Python deps first so they get cached separately from app code.
# cec-ctl: Admin → TV power switches the wall TV over HDMI-CEC.
RUN apt-get update && apt-get install -y --no-install-recommends v4l-utils \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip3 install --no-cache-dir -r requirements.txt

# Copy app code.
COPY app.py db.py dm7_live.py drive_inputlist.py importer.py pco.py shure_live.py stageplot.py tv_cec.py ./
COPY migrations ./migrations
COPY templates ./templates
COPY static ./static
COPY tools ./tools

# Version stamp for the in-app update check — the launch/update scripts
# pass the current git short SHA; a bare `docker compose build` leaves
# it "unknown" and the admin page says so.
ARG GIT_SHA=unknown
ENV ICTECH_VERSION=${GIT_SHA}

# Persistent data lives in /data, mounted from a volume on the host.
# The application creates this directory if missing.
ENV ICTECH_DB=/data/ictech.db
VOLUME ["/data"]

EXPOSE 8058

# Run via gunicorn in production. Two workers is plenty for a single-venue
# deployment; the app is I/O-bound on the Shure socket loops (which run as
# threads inside the worker, not as separate workers).
CMD ["gunicorn", "--workers", "1", "--threads", "4", \
     "--bind", "0.0.0.0:8058", \
     "--access-logfile", "-", \
     "app:app"]
