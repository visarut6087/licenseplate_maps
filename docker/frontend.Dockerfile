FROM node:22-bookworm-slim

WORKDIR /app/frontend
COPY . ./
USER node
EXPOSE 5173
CMD ["node", "server.mjs"]
