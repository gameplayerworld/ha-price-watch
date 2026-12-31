FROM ghcr.io/home-assistant/base:3.24
RUN apk add --no-cache python3
COPY run.sh main.py /
RUN chmod +x /run.sh
LABEL io.hass.type="app" io.hass.version="1.3.0"
CMD ["/run.sh"]
