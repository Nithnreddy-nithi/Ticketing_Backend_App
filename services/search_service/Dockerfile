# Build context is the REPO ROOT (see docker-compose.yml) so the shared
# library in libs/ can be copied in. Each service still builds its own image.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

ARG INSTALL_DEV=false
WORKDIR /app

# Dependencies first: this layer is cached until requirements change.
COPY libs/ticketing_common /opt/libs/ticketing_common
COPY libs/ticketing_auth /opt/libs/ticketing_auth
COPY libs/ticketing_events /opt/libs/ticketing_events
COPY services/search_service/requirements.txt services/search_service/requirements-dev.txt ./
RUN pip install /opt/libs/ticketing_common /opt/libs/ticketing_auth /opt/libs/ticketing_events -r requirements.txt \
    && if [ "$INSTALL_DEV" = "true" ]; then pip install -r requirements-dev.txt; fi

COPY services/search_service/ .

RUN useradd --create-home --uid 1000 app && chown -R app /app
USER app

EXPOSE 8000
CMD ["sh", "-c", "python manage.py migrate --noinput && python manage.py search_init && gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 3 --access-logfile -"]
