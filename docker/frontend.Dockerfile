FROM node:22-bookworm-slim

WORKDIR /app/frontend
COPY frontend/ ./
USER node
CMD ["node", "server.mjs"]
