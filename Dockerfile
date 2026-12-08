FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY harness_service.py agent_loop.py agent_graph.py dolibarr_tools.py ./
COPY static ./static

RUN mkdir -p /app/data /app/logs

EXPOSE 8000

CMD ["uvicorn", "harness_service:app", "--host", "0.0.0.0", "--port", "8000"]
