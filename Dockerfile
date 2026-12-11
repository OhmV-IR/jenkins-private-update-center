# Private Jenkins update center: one small Python service that reads Jenkins
# plugins from a Nexus Maven repository, publishes a signed update-center.json
# and serves it (plus the plugin files) over HTTP.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/var/lib/update-center

COPY requirements.txt /opt/update-center/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /opt/update-center/requirements.txt

COPY update_center.py /opt/update-center/update_center.py
COPY tests /opt/update-center/tests
# Unit tests (signature format, manifest parsing, version ordering) gate the image build.
RUN cd /opt/update-center && python -m unittest discover -s tests -t . -q \
    && mkdir -p "$DATA_DIR"

# Persistent state: signing key + certificate, plugin download cache and the
# published site. Keep it across upgrades: Jenkins trusts the certificate in it.
VOLUME /var/lib/update-center
EXPOSE 80
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:' + __import__('os').environ.get('LISTEN_PORT','80') + '/healthz', timeout=4)" || exit 1

# Starts as root only to bind port 80 and fix volume ownership, then drops to uid 10001.
ENTRYPOINT ["python", "/opt/update-center/update_center.py"]
CMD ["serve"]
