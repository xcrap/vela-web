FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 libsqlite3-0 libcurl4t64 libllhttp9.2 libgcc-s1 libssl3t64 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o 65532 -g 65532 /var/lib/vela-web
WORKDIR /opt/vela-web
COPY server plan.json migrations.py start.py ./
COPY migrations/ ./migrations/
COPY views/ ./views/
COPY lang/ ./lang/
USER 65532:65532
RUN /lib/ld-linux-aarch64.so.1 --list /opt/vela-web/server && python3 -IB -c "import sqlite3"
ENTRYPOINT ["/usr/bin/python3", "-IB", "/opt/vela-web/start.py"]
