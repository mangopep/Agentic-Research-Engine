# Airflow with the application in a separate virtual environment, so their dependencies never meet.
# Tasks run the application's commands from /opt/rag; nothing in Airflow imports the application.
FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS wheel
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# The locked runtime dependencies as a requirements file, and the application as a wheel.
RUN uv export --locked --no-dev --no-emit-project --no-hashes -o /requirements.txt \
    && uv build --wheel -o /wheels

# apache/airflow 3.3.2 on Python 3.12, pinned by digest (Apache-2.0, amd64 and arm64).
FROM apache/airflow:3.3.2-python3.12@sha256:9df9c8be4096b9cc626bd7cb1f2b8c712eef66c59c615f8c7e6200871ca10bd1
COPY --chown=airflow:0 --from=uv /uv /tmp/uv
COPY --chown=airflow:0 --from=wheel /requirements.txt /wheels /tmp/rag/
RUN /tmp/uv venv /opt/airflow/rag --python /usr/python/bin/python3.12 \
    && /tmp/uv pip install --python /opt/airflow/rag/bin/python --no-cache -r /tmp/rag/requirements.txt \
    && /tmp/uv pip install --python /opt/airflow/rag/bin/python --no-cache --no-deps /tmp/rag/*.whl \
    && rm -rf /tmp/uv /tmp/rag
ARG BUILD_COMMIT=unknown
ENV RAG_BUILD_COMMIT=$BUILD_COMMIT \
    AIRFLOW__CORE__LOAD_EXAMPLES=False \
    AIRFLOW__CORE__EXECUTOR=LocalExecutor
COPY airflow/dags /opt/airflow/dags
