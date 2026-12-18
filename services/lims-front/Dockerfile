# The LIMS's front proxy (Caddyfile): pVACview at /pvacview/ for people logged in to the LIMS. Build from the
# repository root:
#   docker build -f services/lims-front/Dockerfile .
# Runs in the LIMS's Cloud Run service as its ingress container; the LIMS container listens on its own port.
FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
COPY services/lims-front/Caddyfile /etc/caddy/Caddyfile
RUN PVACVIEW_UPSTREAM=https://pvacview.invalid LIMS_PORT=8000 caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
ENV XDG_CONFIG_HOME=/tmp/caddy XDG_DATA_HOME=/tmp/caddy
USER 10002
CMD ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]
