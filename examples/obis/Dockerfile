FROM node:22-slim AS frontend

WORKDIR /app
COPY frontend ./frontend
RUN npm ci --prefix frontend && npm run build:django --prefix frontend

COPY src/samplesift/django/node/package*.json /app/cluster-builder/
RUN npm ci --prefix /app/cluster-builder --ignore-scripts

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    binutils libgdal-dev libgeos-dev libproj-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY --from=frontend /usr/local/bin/node /usr/local/bin/node
COPY --from=frontend /app/cluster-builder/node_modules /opt/samplesift-node/node_modules
COPY --from=frontend /app/src/samplesift/django/static ./src/samplesift/django/static
RUN pip install --no-cache-dir '.[django]' 'psycopg[binary]>=3.2,<4' 'redis>=5,<7' 'django-cors-headers>=4.9,<5'
RUN python -c "import shutil; from pathlib import Path; import samplesift; shutil.copytree('/opt/samplesift-node/node_modules', Path(samplesift.__file__).parent / 'django/node/node_modules')"
COPY examples/obis ./examples/obis
WORKDIR /app/examples/obis
EXPOSE 8000
ENTRYPOINT ["./entrypoint.sh"]
CMD ["--noreload"]
