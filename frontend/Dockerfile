FROM node:22-alpine AS build

WORKDIR /app
COPY package.json package-lock.json ./
# npm install (not ci): npm 10's ci can skip the Rollup native optional
# dependency on Linux when the lockfile was produced by a newer npm.
RUN npm install --no-audit --no-fund

ARG VITE_API_URL
ENV VITE_API_URL=$VITE_API_URL
COPY . .
RUN npm run build

FROM nginx:alpine
COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
ENV PORT=80
EXPOSE 80
