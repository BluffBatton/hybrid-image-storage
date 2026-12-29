FROM lab3_contracts AS contracts
FROM python:3.14.6-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OMP_NUM_THREADS=2
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1000 app && useradd -u 1000 -g app --no-create-home app \
    && install -d -o app -g app -m 0700 /storage
WORKDIR /app
COPY requirements-lab2.txt requirements-lab3.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements-lab3.txt \
    && python -m pip check
COPY backend/ backend/
COPY oracle/ oracle/
COPY ml/ ml/
COPY scripts/ scripts/
COPY data/ data/
COPY config.json generate_data.py conftest.py ./
COPY contracts/deployments/ contracts/deployments/
COPY --from=contracts /app/contracts/artifacts/ contracts/artifacts/
USER app
CMD ["python", "-m", "scripts.bootstrap_lab3", "serve"]
