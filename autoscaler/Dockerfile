FROM python:3.13-alpine
RUN apk add --no-cache tzdata && adduser -D -u 10001 autoscaler
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 STATE_PATH=/state/state.json
WORKDIR /app
COPY --chown=root:root engine.py autoscaler.py ./
USER autoscaler
ENTRYPOINT ["python", "/app/autoscaler.py"]
