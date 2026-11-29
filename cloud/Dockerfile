# Ingest service image. Build context is the repository root (see docker-compose.yml):
# the ingest validates against contracts/ and seeds master data from smt_sim + config/.
FROM python:3.12-slim
WORKDIR /app
COPY cloud/requirements.txt cloud/requirements.txt
RUN pip install --no-cache-dir -r cloud/requirements.txt
COPY smt_sim smt_sim
COPY config config
COPY contracts contracts
COPY tools tools
COPY cloud cloud
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1
CMD ["python", "-m", "cloud.ingest"]
