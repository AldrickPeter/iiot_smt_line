/** Node-RED settings for the IIoT edge gateway. */
module.exports = {
  contextStorage: {
    default: { module: "memory" },
    // Outbox survives Node-RED restarts. Keep this volume mounted at /data.
    file: { module: "localfilesystem", config: { dir: "/data/context", flushInterval: 1 } }
  },
  functionExternalModules: false
};
