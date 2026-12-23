FROM node:22-alpine AS ui
WORKDIR /ui
RUN npm install --ignore-scripts --no-audit --no-fund \
    advanced-material-web@26.30.1 livekit-client@2.26.3 \
    material-symbols@0.51.0 @fontsource-variable/manrope@5.3.2

FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "Django>=5.2,<6.1" livekit-api==1.2.3
COPY --from=ui \
    /ui/node_modules/advanced-material-web/cdn/material.min.js \
    /ui/node_modules/advanced-material-web/css/theme.css \
    /ui/node_modules/livekit-client/dist/livekit-client.umd.js \
    /ui/node_modules/material-symbols/material-symbols-outlined.woff2 \
    /ui/node_modules/@fontsource-variable/manrope/files/manrope-latin-wght-normal.woff2 \
    /app/tests/simple_livekit/static/
COPY django_fsm django_fsm
COPY tests/__init__.py tests/
COPY tests/simple_livekit tests/simple_livekit
ENV DJANGO_SETTINGS_MODULE=tests.simple_livekit.settings PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["sh", "-c", "chown 1001 /out && exec python -m tests.simple_livekit.demo"]
