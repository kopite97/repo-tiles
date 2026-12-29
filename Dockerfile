# The current and rollback images use the same locked runtime dependencies.
FROM node:24-bookworm-slim@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS charts
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund

FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/repotiles
# Exercise the WITHOUT ROWID layout used by branches before installing the app.
RUN python - <<'PY'
import sqlite3
db = sqlite3.connect(":memory:")
db.executescript("""
    CREATE TABLE sample(i INTEGER, data TEXT NOT NULL, j INTEGER, PRIMARY KEY(i,j)) WITHOUT ROWID;
    INSERT INTO sample VALUES(1,'present',2);
""")
if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
    raise SystemExit(f"SQLite {sqlite3.sqlite_version} failed the backup compatibility check")
print("SQLite", sqlite3.sqlite_version)
PY
COPY requirements.txt ./
RUN python -m pip install --disable-pip-version-check --no-cache-dir -r requirements.txt \
 && install -d -m 0700 -o 10001 -g 10001 .local .repotiles-backups
COPY --from=charts /build/node_modules/echarts/dist/echarts.min.js node_modules/echarts/dist/
COPY --from=charts /build/node_modules/echarts/LICENSE /build/node_modules/echarts/NOTICE node_modules/echarts/
COPY --from=charts /build/node_modules/echarts/licenses/ node_modules/echarts/licenses/
COPY tiles/ tiles/
COPY web/ web/
COPY repotiles.py ./
USER 10001:10001
CMD ["python", "repotiles.py"]

FROM runtime AS local
COPY ops.py ./
