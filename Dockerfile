# Test harness for beets-getlrc. Repo is mounted at /src at runtime,
# so code edits need no rebuild; only dependency changes do.
FROM python:3.12-slim
RUN pip install --no-cache-dir beets requests pytest
ENV BEETSDIR=/tmp/beets-test
RUN mkdir -p /tmp/beets-test && \
    printf 'plugins:\n  - getlrc\ndirectory: /tmp/library\nlibrary: /tmp/beets-test/db.sqlite3\n' > /tmp/beets-test/config.yaml
WORKDIR /src