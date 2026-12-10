ARG BUILD_FROM
FROM ${BUILD_FROM}
RUN apk add --no-cache bluez-libs dbus
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r /app/requirements.txt
COPY app /app
COPY www /www
WORKDIR /app
CMD ["/usr/bin/with-contenv", "python3", "-u", "/app/main.py"]
