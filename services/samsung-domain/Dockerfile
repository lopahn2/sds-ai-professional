ARG DOMAIN_DEPENDENCIES=dependencies
FROM python:3.12-slim-bookworm AS dependencies
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /opt/samsung-domain
COPY requirements.lock ./
RUN python -B -m pip install --no-cache-dir -r requirements.lock setuptools==75.8.2 wheel==0.45.1 \
    && groupadd --gid 10001 domain \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin domain
FROM ${DOMAIN_DEPENDENCIES}
COPY requirements.lock /tmp/samsung-domain-requirements.lock
RUN cmp requirements.lock /tmp/samsung-domain-requirements.lock && rm /tmp/samsung-domain-requirements.lock
COPY pyproject.toml ./
COPY src ./src
RUN python -B -m pip install --no-index --no-build-isolation --no-deps .
USER 10001:10001
EXPOSE 8080 8443
ENTRYPOINT ["python", "-B", "-m", "samsung_domain.main"]
