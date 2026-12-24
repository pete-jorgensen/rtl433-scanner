# rtl433-scanner — records every device the rtl_433 receiver hears, serves it on :8434,
# and can run time-boxed band scans through rtl_433's own /cmd API.
#
# Zero pip dependencies on purpose: stdlib http.server + sqlite3 + threads, and MQTT via the
# small client vendored in app/mqtt_min.py. The image is a COPY and nothing else, so a
# build cannot fail on a wheel or on the network -- it builds on a Pi as well as a laptop.
#
#   /app    the code
#   /seed   presets.json as shipped in git
#   /data   the host volume: scanner.db, presets.json (editable), labels, audit log
FROM python:3.15-slim-bookworm
WORKDIR /app
COPY app/ /app/
COPY seed/ /seed/
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh
WORKDIR /data
EXPOSE 8434
ENTRYPOINT ["/app/entrypoint.sh"]
