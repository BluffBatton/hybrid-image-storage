FROM node:24.18.0-bookworm-slim
WORKDIR /app/contracts
COPY contracts/package*.json ./
RUN npm ci
COPY contracts/ ./
RUN npm run compile && chown -R node:node /app/contracts
COPY docker/lab3-chain.mjs /app/contracts/lab3-chain.mjs
RUN install -d -o node -g node -m 0755 /deployment \
    && install -d -o node -g node -m 0700 /oracle-key
USER node
CMD ["node", "lab3-chain.mjs", "node"]
