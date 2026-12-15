ARG PG_MAJOR=16
FROM postgres:${PG_MAJOR}
RUN apt-get update \
    && apt-get install -y --no-install-recommends 'barman=3.21.0-*' systemd-standalone-sysusers \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o postgres -g postgres -m 700 /catalog
ENV PGPASSFILE=/tmp/pgpass PGCONNECT_TIMEOUT=10
USER postgres
ENTRYPOINT ["sleep", "infinity"]
