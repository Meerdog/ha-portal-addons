ARG BUILD_FROM
FROM ${BUILD_FROM}

# Pillow wheels need these at runtime on Alpine
RUN apk add --no-cache jpeg zlib libwebp
# the history log (history.py): SQLite, and time zones for its local times
RUN apk add --no-cache sqlite-libs tzdata

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY alerts.py autoupdate.py birdcut.py birds.py birds_map.py bridge.py extras.py controls.py history.py home.py mbta.py photos.py pixelfit.py schedule.py ships.py shipday.py tune.py sky.py spriteart.py station.py updates.py weather.py wxmap.py wxmap_base.png wxmap_base_coast.png /app/
COPY birdart /app/birdart
CMD ["python3", "-u", "/app/bridge.py"]
