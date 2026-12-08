FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       cdparanoia \
       libcdio-utils \
       flac \
       eject \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app/ /app/
COPY run.sh /run.sh
RUN chmod 755 /run.sh

EXPOSE 8099
CMD ["/run.sh"]
