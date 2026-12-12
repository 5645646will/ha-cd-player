FROM python:3.12-slim-bookworm

ARG BUILD_VERSION
ARG BUILD_ARCH

LABEL \
    io.hass.version="${BUILD_VERSION}" \
    io.hass.type="app" \
    io.hass.arch="${BUILD_ARCH}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       cdparanoia \
       cd-discid \
       libcdio-utils \
       flac \
       lame \
       opus-tools \
       eject \
       tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir paho-mqtt==2.1.0 pycdlib==1.23.0 mutagen==1.48.1

WORKDIR /app
COPY app/ /app/
COPY run.sh /run.sh
RUN chmod 755 /run.sh

EXPOSE 8099
CMD ["/run.sh"]
