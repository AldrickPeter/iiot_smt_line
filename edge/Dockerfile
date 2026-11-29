FROM nodered/node-red:4.0.9
USER root
RUN npm install --omit=dev --no-audit --no-fund node-red-contrib-opcua@0.2.348
USER node-red
COPY --chown=node-red:node-red settings.js /data/settings.js
COPY --chown=node-red:node-red flows.json /data/flows.json
COPY --chown=node-red:node-red settings.js /opt/edge-seed/settings.js
COPY --chown=node-red:node-red flows.json /opt/edge-seed/flows.json
COPY --chown=node-red:node-red start.sh /usr/src/node-red/edge-start.sh
RUN chmod +x /usr/src/node-red/edge-start.sh
ENTRYPOINT ["./edge-start.sh"]
