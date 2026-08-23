FROM python:3.12-slim

# ffmpeg decodes the doorbell's AAC microphone stream. Everything PJSIP needs
# is vendored inside its manylinux wheel, so nothing else is required.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY rsb/ rsb/
COPY tools/ tools/

# Nothing here writes to disk, and every port bound is above 1024.
RUN useradd --system --create-home --uid 10001 rsb
USER rsb

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

CMD ["python", "-m", "rsb"]
