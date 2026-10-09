FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Static được gom vào image và phục vụ bằng whitenoise. SECRET_KEY ở đây chỉ dùng lúc build.
RUN SECRET_KEY=collectstatic-build-only python manage.py collectstatic --noinput \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin gsports \
    && mkdir -p /app/media \
    && chown -R gsports:gsports /app/media

USER 10001

EXPOSE 8000

# ASGI (HTTP + WebSocket chat). --proxy-headers để lấy client IP từ X-Forwarded-For của ingress.
CMD ["daphne", "-b", "0.0.0.0", "-p", "8000", "--proxy-headers", "config.asgi:application"]
