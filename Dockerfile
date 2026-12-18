FROM node:22-alpine
ENV NODE_ENV=production
WORKDIR /app
COPY package*.json ./
RUN npm ci --omit=dev && npm cache clean --force
COPY --chown=node:node app.js db.js lifecycle.js server.js init-db.js ./
COPY --chown=node:node public ./public
USER node
EXPOSE 8443
CMD ["node", "server.js"]
