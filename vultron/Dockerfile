# Przypięta wersja i digest (indeks multi-arch): każda instalacja buduje się
# z tej samej bazy. Podbija Dependabot (ekosystem "docker").
FROM alpine:3.25.1@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e

LABEL \
    io.hass.name="Vultron" \
    io.hass.description="TotalnieNIEzaawansowana integracja z EduVulcan.pl (Beard-second)" \
    io.hass.arch="amd64|aarch64" \
    io.hass.type="addon" \
    io.hass.version="9.0.0.40" \
    maintainer="htomasz"

ENV PYTHONUNBUFFERED=1

# apk upgrade: poprawki bezpieczeństwa także dla paczek z obrazu bazowego
# (np. libssl3, busybox) przy każdym buildzie, bez czekania na nową bazę.
RUN apk upgrade --no-cache && apk add --no-cache \
    python3 \
    py3-pip \
    chromium \
    chromium-chromedriver \
    gcompat \
    libstdc++ \
    bash \
    tzdata \
    sqlite \
    curl

WORKDIR /app

COPY requirements.txt .
# requirements.txt: pełna lista zależności z hashami, wygenerowana z requirements.in:
#   uv pip compile requirements.in --python-version 3.14 --generate-hashes --no-header -o requirements.txt
RUN pip3 install --break-system-packages --no-cache-dir --require-hashes -r requirements.txt

COPY . .

CMD ["python3", "vultron.py"]
