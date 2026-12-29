FROM lab3_contracts AS contracts
FROM node:24.18.0-bookworm-slim AS build
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
COPY contracts/deployments/ /app/contracts/deployments/
COPY --from=contracts /app/contracts/artifacts/ /app/contracts/artifacts/
ARG VITE_API_BASE_URL
ARG VITE_LOCAL_RPC_URL
RUN npm test && npm run build

FROM python:3.14.6-slim-bookworm
WORKDIR /site
COPY --from=build /app/frontend/dist/ ./
USER 65534:65534
CMD ["python", "-B", "-m", "http.server", "8080", "--bind", "0.0.0.0"]
