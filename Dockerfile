# Reproducible one-image packaging: Bun API + built React assets.
FROM oven/bun:1.2 AS build
WORKDIR /app
COPY package.json ./
RUN bun install
COPY vite.config.ts tsconfig.json ./
COPY ui ./ui
RUN bun run build

FROM oven/bun:1.2 AS runtime
WORKDIR /app
ENV NODE_ENV=production BROKER_HOST=0.0.0.0 BROKER_PORT=3000 BROKER_DB=/data/broker.db
COPY package.json ./
RUN bun install --production
COPY src ./src
COPY KANBAN.md ./
RUN mkdir -p /data && chown bun:bun /data
COPY --from=build /app/console ./console
USER bun
EXPOSE 3000
CMD ["bun", "run", "src/index.ts"]
