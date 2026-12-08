# Reproducible one-image packaging: Bun API + built React assets.
FROM docker.io/oven/bun:1.2 AS build
WORKDIR /app
COPY package.json ./
RUN bun install
COPY vite.config.ts tsconfig.json ./
COPY ui ./ui
RUN bun run build

FROM docker.io/oven/bun:1.2 AS runtime
WORKDIR /app
ENV NODE_ENV=production BROKER_HOST=0.0.0.0 BROKER_PORT=3000 BROKER_DB=/data/broker.db
COPY package.json ./
RUN bun install --production
COPY src ./src
COPY KANBAN.md ./
RUN mkdir -p /data && chown bun:bun /data
COPY --from=build /app/console ./console
# Source files may arrive group-restricted; the bun user must be able to read them.
RUN chown -R bun:bun /app/src /app/console /app/KANBAN.md
USER bun
EXPOSE 3000
CMD ["bun", "run", "src/index.ts"]
