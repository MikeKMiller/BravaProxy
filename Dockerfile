FROM python:3.13-slim
WORKDIR /app
COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt
COPY server server
# nobody:users, which owns appdata on Unraid
USER 99:100
ENV HOME=/tmp PYTHONUNBUFFERED=1 RECIPES_DB=/archive/recipes.db EDITS_DB=/data/edits.db
EXPOSE 8000
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--threads", "8", "server.api:app"]
