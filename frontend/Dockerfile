# Build stage
FROM node:22-alpine AS builder

WORKDIR /app

COPY package.json package-lock.json* ./
RUN npm ci

COPY . .
RUN npm run build

# Serve stage
FROM nginx:alpine

COPY --from=builder /app/dist /usr/share/nginx/html
RUN apk add --no-cache openssl
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY app.conf websocket.conf /etc/nginx/
# Run by the image's entrypoint before nginx starts
COPY https.sh /docker-entrypoint.d/40-https.sh

EXPOSE 80 443

CMD ["nginx", "-g", "daemon off;"]
