ARG BUILD_FROM
FROM ${BUILD_FROM}

# Pillow wheels need these at runtime on Alpine
RUN apk add --no-cache jpeg zlib libwebp

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY albumdial.py library.py spotify.py panel.html /app/
CMD ["python3", "-u", "/app/albumdial.py"]
