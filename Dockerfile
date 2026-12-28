FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml server.py ./
COPY engine ./engine
COPY profiles ./profiles
COPY static ./static

RUN pip install --no-cache-dir fastapi uvicorn pydantic httpx

EXPOSE 8000

ENV INTAKE_GUARD_FORCE_OFFLINE=1

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
