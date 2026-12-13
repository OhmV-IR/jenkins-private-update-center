#!/usr/bin/env python3
"""Private Jenkins update center backed by a Nexus Maven repository.

Jenkins can use several update sites at once. This service publishes one extra,
signed update site that lists the Jenkins plugins (.hpi/.jpi) found in a Nexus
Maven repository, next to the default https://updates.jenkins.io site.

What it does, every SYNC_INTERVAL_SECONDS:
  1. Asks the Nexus search API for every .hpi/.jpi asset in the repository.
  2. Downloads new plugin files into a local cache (checked against Nexus' SHA-256).
  3. Reads each plugin's META-INF/MANIFEST.MF (id, version, required core, dependencies).
  4. Writes update-center.json with the newest version of every plugin, signed with
     the same JSON signature scheme as the official Jenkins update center.
  5. Publishes the JSON and the plugin files atomically; Jenkins downloads plugins
     from this server, so Jenkins never needs Nexus or Cloudflare Access credentials.

Everything is in one file and depends only on the Python standard library and
the `cryptography` package.
"""

import argparse
import base64
import datetime
import functools
import hashlib
import html
import json
import logging
import os
import re
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree

LOG = logging.getLogger("update-center")

PLUGIN_EXTENSIONS = ("hpi", "jpi")
# Plugin ids end up as JSON object keys and URL path segments.
PLUGIN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
DEFAULT_NEXUS_USER_AGENT = "Apache-Maven/3.9.6"
VERSION_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*$")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

class ConfigError(Exception):
    pass


@dataclass
class Config:
    nexus_url: str
    nexus_user: str
    nexus_pass: str
    cf_access_client_id: str
    cf_access_client_secret: str
    update_center_url: str
    update_center_id: str
    data_dir: str
    sync_interval: int
    listen_address: str
    listen_port: int
    run_as_root: bool
    include_snapshots: bool
    # The earlier version sent Maven's User-Agent to Nexus; some Cloudflare and WAF rules only let
    # known clients through, so keep sending it unless told otherwise.
    nexus_user_agent: str = DEFAULT_NEXUS_USER_AGENT

    @staticmethod
    def from_env(env=None):
        env = os.environ if env is None else env

        def get(name, default=""):
            value = env.get(name)
            return default if value is None else value.strip()

        nexus_url = get("NEXUS_URL")
        if not nexus_url:
            raise ConfigError("NEXUS_URL must be set, e.g. https://nexus.example.com/repository/maven-releases/")
        update_center_url = get("UPDATE_CENTER_URL")
        if not update_center_url:
            raise ConfigError("UPDATE_CENTER_URL must be set to the base URL Jenkins uses to reach this server")
        if not re.match(r"^https?://", update_center_url):
            raise ConfigError("UPDATE_CENTER_URL must start with http:// or https://")
        user, password = get("NEXUS_USER"), get("NEXUS_PASS")
        if bool(user) != bool(password):
            raise ConfigError("NEXUS_USER and NEXUS_PASS must be set together (or both left empty for anonymous access)")
        cf_id, cf_secret = get("CF_ACCESS_CLIENT_ID"), get("CF_ACCESS_CLIENT_SECRET")
        if bool(cf_id) != bool(cf_secret):
            raise ConfigError("CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET must be set together")
        uc_id = get("UPDATE_CENTER_ID", "ohmvir-nexus")
        if not PLUGIN_ID_PATTERN.match(uc_id):
            raise ConfigError("UPDATE_CENTER_ID may only contain letters, digits, '.', '_' and '-'")
        try:
            interval = int(get("SYNC_INTERVAL_SECONDS", "300"))
            port = int(get("LISTEN_PORT", "80"))
        except ValueError as error:
            raise ConfigError(f"Invalid number in configuration: {error}") from None
        return Config(
            nexus_url=nexus_url,
            nexus_user=user,
            nexus_pass=password,
            cf_access_client_id=cf_id,
            cf_access_client_secret=cf_secret,
            update_center_url=update_center_url.rstrip("/"),
            update_center_id=uc_id,
            data_dir=get("DATA_DIR", "/var/lib/update-center"),
            sync_interval=interval,
            listen_address=get("LISTEN_ADDRESS", "0.0.0.0"),
            listen_port=port,
            run_as_root=get("RUN_AS_ROOT", "false").lower() in ("1", "true", "yes"),
            include_snapshots=get("INCLUDE_SNAPSHOTS", "false").lower() in ("1", "true", "yes"),
            nexus_user_agent=get("NEXUS_USER_AGENT") or DEFAULT_NEXUS_USER_AGENT,
        )

    @property
    def www_link(self):
        return os.path.join(self.data_dir, "www")

    @property
    def signing_dir(self):
        return os.path.join(self.data_dir, "signing")

    @property
    def cache_dir(self):
        return os.path.join(self.data_dir, "cache")

    @property
    def sites_dir(self):
        return os.path.join(self.data_dir, "sites")


# --------------------------------------------------------------------------
# Nexus client
# --------------------------------------------------------------------------

class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only within the same origin, so credentials never leak elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class NexusError(Exception):
    pass


class Nexus:
    def __init__(self, config):
        parts = urllib.parse.urlsplit(config.nexus_url)
        if parts.scheme not in ("http", "https") or "/repository/" not in parts.path:
            raise ConfigError("NEXUS_URL must look like https://host[/context]/repository/<repository-name>/")
        context_path, repository_path = parts.path.split("/repository/", 1)
        self.repository = urllib.parse.unquote(repository_path.split("/", 1)[0])
        if not self.repository:
            raise ConfigError("NEXUS_URL is missing the repository name after /repository/")
        origin = urllib.parse.urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        self.repository_url = f"{origin}{context_path}/repository/{urllib.parse.quote(self.repository)}/"
        self.search_url = f"{origin}{context_path}/service/rest/v1/search/assets"
        self.headers = {"User-Agent": config.nexus_user_agent}
        if config.nexus_user:
            token = base64.b64encode(f"{config.nexus_user}:{config.nexus_pass}".encode()).decode()
            self.headers["Authorization"] = "Basic " + token
        if config.cf_access_client_id:
            self.headers["CF-Access-Client-Id"] = config.cf_access_client_id
            self.headers["CF-Access-Client-Secret"] = config.cf_access_client_secret
        self.opener = urllib.request.build_opener(SameOriginRedirectHandler)

    def _open(self, url, accept, timeout):
        request = urllib.request.Request(url, headers=dict(self.headers, Accept=accept))
        return self.opener.open(request, timeout=timeout)

    def _describe(self, error):
        if isinstance(error, urllib.error.HTTPError):
            hint = ""
            if 300 <= error.code < 400:
                hint = self._describe_redirect(error)
            elif error.code in (401, 403):
                hint = " (check NEXUS_USER/NEXUS_PASS and, behind Cloudflare Access, CF_ACCESS_CLIENT_ID/SECRET)"
            elif error.code == 404:
                hint = " (check that NEXUS_URL names an existing repository)"
            return f"HTTP {error.code}{hint}"
        return f"{type(error).__name__}: {error}"

    def _describe_redirect(self, error):
        """Say where a refused redirect pointed, without its query string (it can carry tokens)."""
        location = (error.headers.get("Location", "") if error.headers else "") or ""
        target = urllib.parse.urlsplit(urllib.parse.urljoin(error.geturl() or "", location))
        where = f"{target.scheme}://{target.hostname}{target.path}" if target.hostname else "an unknown location"
        host = (target.hostname or "").lower()
        if host.endswith(".cloudflareaccess.com") or "/cdn-cgi/access/" in target.path:
            if "CF-Access-Client-Id" not in self.headers:
                return (f" to Cloudflare Access login at {where}: Nexus is behind Cloudflare Access and no service "
                        "token is set; set CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET")
            return (f" to Cloudflare Access login at {where}: Cloudflare Access did not accept the service token in "
                    "CF_ACCESS_CLIENT_ID/SECRET. Check that the token is current and that the Access application for "
                    "the Nexus host has a policy with the Service Auth action that includes this token")
        return (f" to {where}, a different origin, so the redirect was not followed (credentials stay on the Nexus "
                "origin). Point NEXUS_URL at the final address, or check what is redirecting")

    def search_plugin_assets(self):
        """Every .hpi/.jpi asset in the repository, as Nexus search API items."""
        assets = []
        for extension in PLUGIN_EXTENSIONS:
            token = None
            while True:
                params = {"repository": self.repository, "maven.extension": extension}
                if token:
                    params["continuationToken"] = token
                url = self.search_url + "?" + urllib.parse.urlencode(params)
                try:
                    with self._open(url, "application/json", 60) as response:
                        content_type = response.headers.get("Content-Type", "")
                        body = response.read()
                except (urllib.error.URLError, TimeoutError, OSError) as error:
                    raise NexusError(f"Nexus asset search failed: {self._describe(error)}") from None
                if "json" not in content_type:
                    # Typically a Cloudflare Access login page served with HTTP 200.
                    raise NexusError(f"Nexus asset search returned {content_type or 'no content type'} instead of JSON "
                                     "(is a login page in front of Nexus?)")
                payload = json.loads(body)
                items = payload.get("items")
                if not isinstance(items, list):
                    raise NexusError("Nexus asset search response has no 'items' list")
                assets.extend(item for item in items if isinstance(item, dict))
                token = payload.get("continuationToken")
                if not token:
                    break
        return assets

    def download(self, path, destination, expected_sha256=None):
        """Download a repository file to destination (atomically). Returns its SHA-256 hex."""
        url = self.repository_url + urllib.parse.quote(path.lstrip("/"), safe="/")
        directory = os.path.dirname(destination)
        fd, partial = tempfile.mkstemp(prefix=".download-", dir=directory)
        digest = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as out, self._open(url, "*/*", 300) as response:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    out.write(chunk)
            actual = digest.hexdigest()
            if expected_sha256 and actual.lower() != expected_sha256.lower():
                raise NexusError(f"SHA-256 mismatch for {path}: Nexus says {expected_sha256}, downloaded {actual}")
            os.replace(partial, destination)
            return actual
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise NexusError(f"Download of {path} failed: {self._describe(error)}") from None
        finally:
            if os.path.exists(partial):
                os.unlink(partial)

    def fetch_text(self, path):
        """A small repository file as text, or None when it does not exist."""
        url = self.repository_url + urllib.parse.quote(path.lstrip("/"), safe="/")
        try:
            with self._open(url, "*/*", 60) as response:
                return response.read(4 * 1024 * 1024).decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise NexusError(f"Fetching {path} failed: {self._describe(error)}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise NexusError(f"Fetching {path} failed: {self._describe(error)}") from None


# --------------------------------------------------------------------------
# Plugin metadata
# --------------------------------------------------------------------------

def parse_manifest(data):
    """Main section of a JAR manifest as a dict (handles 72-column line continuations)."""
    text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    attributes, current = {}, None
    for line in text.split("\n"):
        if line.startswith(" ") and current is not None:
            attributes[current] += line[1:]
            continue
        if not line.strip():
            if attributes:
                break  # end of the main section
            continue
        name, separator, value = line.partition(":")
        if not separator:
            current = None
            continue
        current = name.strip()
        attributes[current] = value[1:] if value.startswith(" ") else value
    return {key: value.strip() for key, value in attributes.items()}


def parse_dependencies(value):
    dependencies = []
    for entry in filter(None, (part.strip() for part in (value or "").split(","))):
        spec, *options = [part.strip() for part in entry.split(";")]
        name, _, version = spec.partition(":")
        if not name or not version:
            continue
        optional = any(option.replace(" ", "") == "resolution:=optional" for option in options)
        dependencies.append({"name": name, "optional": optional, "version": version})
    return dependencies


def parse_developers(value):
    developers = []
    for entry in filter(None, (part.strip() for part in (value or "").split(","))):
        name, developer_id, email = (entry.split(":") + ["", "", ""])[:3]
        developer = {}
        if developer_id.strip():
            developer["developerId"] = developer_id.strip()
        if name.strip():
            developer["name"] = name.strip()
        if email.strip():
            developer["email"] = email.strip()
        if developer:
            developers.append(developer)
    return developers


def pom_details(text):
    """name/description/url/scm from a POM; empty values when absent or unparsable."""
    details = {}
    if not text:
        return details
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return details
    namespace = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") else ""

    def child_text(element, name):
        child = element.find(namespace + name) if element is not None else None
        return " ".join(child.text.split()) if child is not None and child.text else ""

    details["name"] = child_text(root, "name")
    details["description"] = child_text(root, "description")
    details["url"] = child_text(root, "url")
    details["scm"] = child_text(root.find(namespace + "scm"), "url")
    return {key: value for key, value in details.items() if value}


# Ordering of Maven/Jenkins versions (close to Maven's ComparableVersion).
_QUALIFIER_RANK = {"alpha": 0, "a": 0, "beta": 1, "b": 1, "milestone": 2, "m": 2, "rc": 3, "cr": 3,
                   "preview": 3, "snapshot": 4, "": 5, "ga": 5, "final": 5, "release": 5, "sp": 6}


def _version_items(version):
    items = []
    for token in re.split(r"[.\-_+]", version.lower()):
        for piece in re.findall(r"\d+|[a-z]+", token):
            items.append(int(piece) if piece.isdigit() else piece)
    while items and items[-1] == 0:
        items.pop()
    return items


def _compare_items(left, right):
    if isinstance(left, int) and isinstance(right, int):
        return (left > right) - (left < right)
    if isinstance(left, int):
        return 1  # 1.0.1 > 1.0-beta
    if isinstance(right, int):
        return -1
    left_rank = (_QUALIFIER_RANK[left], "") if left in _QUALIFIER_RANK else (7, left)
    right_rank = (_QUALIFIER_RANK[right], "") if right in _QUALIFIER_RANK else (7, right)
    return (left_rank > right_rank) - (left_rank < right_rank)


def compare_versions(left, right):
    a, b = _version_items(left), _version_items(right)
    for index in range(max(len(a), len(b))):
        if index < len(a) and index < len(b):
            x, y = a[index], b[index]
        elif index < len(a):
            x = a[index]
            y = 0 if isinstance(x, int) else ""
        else:
            y = b[index]
            x = 0 if isinstance(y, int) else ""
        result = _compare_items(x, y)
        if result:
            return result
    return 0


version_key = functools.cmp_to_key(compare_versions)


@dataclass
class PluginRelease:
    plugin_id: str
    version: str
    gav: str
    repository_path: str
    cache_file: str
    sha1: str          # base64, as in the official update center
    sha256: str        # base64
    size: int
    timestamp: datetime.datetime
    manifest: dict = field(default_factory=dict)

    @property
    def pom_path(self):
        return self.repository_path.rsplit(".", 1)[0] + ".pom"


# --------------------------------------------------------------------------
# Signing (same format as the official update center)
# --------------------------------------------------------------------------

def sanitize(document):
    """Drop None values; update-center.json never contains nulls."""
    if isinstance(document, dict):
        return {key: sanitize(value) for key, value in document.items() if value is not None}
    if isinstance(document, list):
        return [sanitize(value) for value in document]
    return document


def _quote_canonical(value):
    """json-lib JSONUtils.quoteCanonical: escape only backslash, quote and control characters."""
    out = ['"']
    for char in value:
        if char in ('\\', '"'):
            out.append("\\" + char)
        elif char < " ":
            out.append("\\u%04x" % ord(char))
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def canonical_json(value):
    """The exact byte string Jenkins' JSONSignatureValidator hashes (json-lib writeCanonical)."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda key: key.encode("utf-16-be"))  # Java String order
        for key in keys:
            if not re.match(r"^[A-Za-z0-9_.\-]+$", key):
                raise ValueError(f"Unsupported JSON key for canonical form: {key!r}")
        return "{" + ",".join(f'"{key}":{canonical_json(value[key])}' for key in keys) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _quote_canonical(value)
    raise TypeError(f"Unsupported value in update-center.json: {type(value).__name__}")


class Signer:
    def __init__(self, key_path, certificate_path):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        with open(key_path, "rb") as handle:
            self.key = serialization.load_pem_private_key(handle.read(), password=None)
        with open(certificate_path, "rb") as handle:
            self.certificate = x509.load_pem_x509_certificate(handle.read())
        self.certificate_der = self.certificate.public_bytes(serialization.Encoding.DER)

    def sign(self, document):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        payload = canonical_json(document).encode("utf-8")
        signature_sha1 = self.key.sign(payload, padding.PKCS1v15(), hashes.SHA1())
        signature_sha512 = self.key.sign(payload, padding.PKCS1v15(), hashes.SHA512())
        public_key = self.certificate.public_key()
        # Fails loudly if the key and the certificate do not belong together.
        public_key.verify(signature_sha1, payload, padding.PKCS1v15(), hashes.SHA1())
        public_key.verify(signature_sha512, payload, padding.PKCS1v15(), hashes.SHA512())
        return {
            "certificates": [base64.b64encode(self.certificate_der).decode()],
            "correct_digest": base64.b64encode(hashlib.sha1(payload).digest()).decode(),
            "correct_digest512": hashlib.sha512(payload).hexdigest(),
            "correct_signature": base64.b64encode(signature_sha1).decode(),
            "correct_signature512": signature_sha512.hex(),
        }


def ensure_signing_material(config):
    """Create a self-signed RSA certificate on first start; keep using an existing one."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    os.makedirs(config.signing_dir, exist_ok=True)
    key_path = os.path.join(config.signing_dir, "update-center.key")
    cert_path = os.path.join(config.signing_dir, "update-center.crt")
    def present(path):
        return os.path.exists(path) and os.path.getsize(path) > 0

    if present(key_path):
        if present(cert_path):
            with open(cert_path, "rb") as handle:
                certificate = x509.load_pem_x509_certificate(handle.read())
            remaining = certificate.not_valid_after_utc - datetime.datetime.now(datetime.timezone.utc)
            if remaining < datetime.timedelta(days=30):
                LOG.warning("Signing certificate expires on %s; Jenkins will warn and then reject this site. "
                            "Delete %s and %s to generate a new one, then re-trust it in Jenkins.",
                            certificate.not_valid_after_utc.date(), key_path, cert_path)
            return key_path, cert_path
        raise ConfigError(f"{key_path} exists but {cert_path} is missing; restore it or delete both to start over")

    LOG.info("Generating the update site signing key and certificate in %s", config.signing_dir)
    key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{config.update_center_id} update center")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    with open(cert_path, "wb") as handle:
        handle.write(certificate.public_bytes(serialization.Encoding.PEM))
    return key_path, cert_path


# --------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------

def _parse_nexus_time(value):
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _coordinates(asset):
    """(groupId, artifactId, version, extension) of a Nexus asset, or None for classifier/odd files."""
    maven = asset.get("maven2") or {}
    path = (asset.get("path") or "").strip("/")
    parts = path.split("/")
    if len(parts) < 4:
        return None
    group = maven.get("groupId") or ".".join(parts[:-3])
    artifact = maven.get("artifactId") or parts[-3]
    version = maven.get("version") or parts[-2]
    extension = maven.get("extension") or parts[-1].rsplit(".", 1)[-1]
    if maven.get("classifier") or parts[-1] != f"{artifact}-{version}.{extension}":
        return None  # classifier or unexpected file name
    if extension.lower() not in PLUGIN_EXTENSIONS:
        return None
    return group, artifact, version, extension


class Generator:
    def __init__(self, config, nexus=None, signer=None):
        self.config = config
        self.nexus = nexus or Nexus(config)
        self.signer = signer
        os.makedirs(config.cache_dir, exist_ok=True)
        os.makedirs(os.path.join(config.cache_dir, "poms"), exist_ok=True)
        os.makedirs(config.sites_dir, exist_ok=True)

    # -- cache -------------------------------------------------------------

    def _cached_release(self, asset, coordinates):
        group, artifact, version, extension = coordinates
        path = asset["path"].strip("/")
        checksum = asset.get("checksum") or {}
        expected_sha256 = (checksum.get("sha256") or "").lower() or None
        cache_key = expected_sha256 or hashlib.sha256(path.encode()).hexdigest()
        cache_file = os.path.join(self.config.cache_dir, cache_key + ".hpi")
        meta_file = os.path.join(self.config.cache_dir, cache_key + ".json")

        meta = None
        if os.path.exists(cache_file) and os.path.exists(meta_file):
            with open(meta_file, encoding="utf-8") as handle:
                meta = json.load(handle)
            if expected_sha256 is None and meta.get("nexus_last_modified") != asset.get("lastModified"):
                meta = None  # no checksum from Nexus and the asset changed: download again
        if meta is None:
            LOG.info("Downloading %s from Nexus", path)
            actual_sha256 = self.nexus.download(path, cache_file, expected_sha256)
            sha1, size = hashlib.sha1(), 0
            with open(cache_file, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    sha1.update(chunk)
                    size += len(chunk)
            try:
                with zipfile.ZipFile(cache_file) as archive:
                    manifest = parse_manifest(archive.read("META-INF/MANIFEST.MF"))
            except (zipfile.BadZipFile, KeyError) as error:
                os.unlink(cache_file)
                raise NexusError(f"{path} is not a Jenkins plugin archive: {error}") from None
            meta = {
                "sha1": base64.b64encode(sha1.digest()).decode(),
                "sha256": base64.b64encode(bytes.fromhex(actual_sha256)).decode(),
                "size": size,
                "manifest": manifest,
                "nexus_last_modified": asset.get("lastModified"),
            }
            with open(meta_file + ".tmp", "w", encoding="utf-8") as handle:
                json.dump(meta, handle)
            os.replace(meta_file + ".tmp", meta_file)

        manifest = meta["manifest"]
        plugin_id = manifest.get("Short-Name") or manifest.get("Extension-Name") or artifact
        plugin_version = manifest.get("Plugin-Version") or version
        timestamp = (_parse_nexus_time(asset.get("lastModified")) or _parse_nexus_time(asset.get("blobCreated"))
                     or datetime.datetime.fromtimestamp(os.path.getmtime(cache_file), datetime.timezone.utc))
        return PluginRelease(
            plugin_id=plugin_id,
            version=plugin_version,
            gav=f"{group}:{artifact}:{version}",
            repository_path=path,
            cache_file=cache_file,
            sha1=meta["sha1"],
            sha256=meta["sha256"],
            size=meta["size"],
            timestamp=timestamp,
            manifest=manifest,
        )

    def _pom(self, release):
        cache_file = os.path.join(self.config.cache_dir, "poms",
                                  hashlib.sha256(release.pom_path.encode()).hexdigest() + ".pom")
        if os.path.exists(cache_file):
            with open(cache_file, encoding="utf-8") as handle:
                return handle.read()
        try:
            text = self.nexus.fetch_text(release.pom_path)
        except NexusError as error:
            LOG.warning("%s; using the plugin manifest only", error)
            return None
        if text is not None:
            with open(cache_file, "w", encoding="utf-8") as handle:
                handle.write(text)
        return text

    # -- document ----------------------------------------------------------

    def collect_releases(self):
        releases, problems = {}, []
        for asset in self.nexus.search_plugin_assets():
            coordinates = _coordinates(asset)
            if coordinates is None:
                continue
            if coordinates[2].upper().endswith("-SNAPSHOT") and not self.config.include_snapshots:
                continue
            try:
                release = self._cached_release(asset, coordinates)
            except NexusError as error:
                problems.append(str(error))
                LOG.error("%s", error)
                continue
            if not PLUGIN_ID_PATTERN.match(release.plugin_id) or not VERSION_PATTERN.match(release.version):
                LOG.warning("Skipping %s: unusable plugin id %r or version %r",
                            release.repository_path, release.plugin_id, release.version)
                continue
            releases.setdefault(release.plugin_id, []).append(release)
        return releases, problems

    def plugin_entry(self, release, previous):
        manifest = release.manifest
        pom = pom_details(self._pom(release))
        download_url = (f"{self.config.update_center_url}/download/plugins/{release.plugin_id}/"
                        f"{release.version}/{release.plugin_id}.hpi")
        entry = {
            "name": release.plugin_id,
            "version": release.version,
            "title": manifest.get("Long-Name") or pom.get("name") or release.plugin_id,
            "excerpt": pom.get("description") or manifest.get("Specification-Title") or "",
            "url": download_url,
            "sha1": release.sha1,
            "sha256": release.sha256,
            "size": release.size,
            "gav": release.gav,
            "requiredCore": manifest.get("Jenkins-Version") or manifest.get("Hudson-Version") or "1.0",
            "dependencies": parse_dependencies(manifest.get("Plugin-Dependencies")),
            "developers": parse_developers(manifest.get("Plugin-Developers")),
            "labels": [],
            "popularity": 0,
            "buildDate": release.timestamp.strftime("%b %d, %Y"),
            "releaseTimestamp": release.timestamp.strftime("%Y-%m-%dT%H:%M:%S.00Z"),
            "wiki": manifest.get("Url") or pom.get("url") or "",
            "scm": pom.get("scm") or manifest.get("Plugin-ScmUrl") or "",
        }
        if manifest.get("Minimum-Java-Version"):
            entry["minimumJavaVersion"] = manifest["Minimum-Java-Version"]
        if manifest.get("Compatible-Since-Version"):
            entry["compatibleSinceVersion"] = manifest["Compatible-Since-Version"]
        if previous is not None:
            entry["previousVersion"] = previous.version
            entry["previousTimestamp"] = previous.timestamp.strftime("%Y-%m-%dT%H:%M:%S.00Z")
        return {key: value for key, value in entry.items() if value != ""}

    def build_document(self, releases):
        plugins = {}
        for plugin_id, versions in sorted(releases.items()):
            unique = {}
            for release in versions:
                if release.version in unique:
                    LOG.warning("Plugin %s %s exists more than once (%s and %s); using the newest upload",
                                plugin_id, release.version, unique[release.version].gav, release.gav)
                    if release.timestamp <= unique[release.version].timestamp:
                        continue
                unique[release.version] = release
            ordered = sorted(unique.values(), key=lambda r: version_key(r.version), reverse=True)
            plugins[plugin_id] = self.plugin_entry(ordered[0], ordered[1] if len(ordered) > 1 else None)
        return sanitize({
            "updateCenterVersion": "1",
            "id": self.config.update_center_id,
            "connectionCheckUrl": self.config.update_center_url + "/",
            "generationTimestamp": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "plugins": plugins,
            "warnings": [],
            "deprecations": {},
        })

    # -- publishing ----------------------------------------------------------

    def publish(self, document, releases, certificate_path):
        signed = dict(document, signature=self.signer.sign(document))
        actual = json.dumps(signed, ensure_ascii=False, sort_keys=True, indent=1)
        site = tempfile.mkdtemp(prefix=time.strftime("%Y%m%dT%H%M%S-"), dir=self.config.sites_dir)
        os.chmod(site, 0o755)
        for versions in releases.values():
            for release in versions:
                target_dir = os.path.join(site, "download", "plugins", release.plugin_id, release.version)
                os.makedirs(target_dir, exist_ok=True)
                target = os.path.join(target_dir, release.plugin_id + ".hpi")
                if os.path.exists(target):
                    continue
                try:
                    os.link(release.cache_file, target)
                except OSError:
                    shutil.copyfile(release.cache_file, target)
        _write(os.path.join(site, "update-center.actual.json"), actual)
        _write(os.path.join(site, "update-center.json"), "updateCenter.post(\n" + actual + "\n);")
        shutil.copyfile(certificate_path, os.path.join(site, "update-center.crt"))
        _write(os.path.join(site, "index.html"), _index_html(self.config, document))

        # Atomically point www at the new tree, then drop trees older than the previous one.
        link = self.config.www_link
        if os.path.isdir(link) and not os.path.islink(link):
            shutil.rmtree(link)  # layout of the previous (update-center2 based) version
        temporary_link = link + ".new"
        if os.path.lexists(temporary_link):
            os.unlink(temporary_link)
        os.symlink(os.path.relpath(site, self.config.data_dir), temporary_link)
        os.replace(temporary_link, link)
        keep = {os.path.basename(site)}
        generations = sorted(os.listdir(self.config.sites_dir))
        keep.update(generations[-2:])
        for name in generations:
            if name not in keep:
                shutil.rmtree(os.path.join(self.config.sites_dir, name), ignore_errors=True)
        return site

    def prune_cache(self, releases):
        used = {os.path.basename(r.cache_file)[: -len(".hpi")] for versions in releases.values() for r in versions}
        for name in os.listdir(self.config.cache_dir):
            stem, _, extension = name.rpartition(".")
            if extension in ("hpi", "json") and stem not in used and len(stem) == 64:
                os.unlink(os.path.join(self.config.cache_dir, name))

    def run_once(self):
        started = time.monotonic()
        LOG.info("Scanning Nexus repository '%s' at %s", self.nexus.repository, self.nexus.repository_url)
        releases, problems = self.collect_releases()
        document = self.build_document(releases)
        key_path, cert_path = ensure_signing_material(self.config)
        if self.signer is None:
            self.signer = Signer(key_path, cert_path)
        self.publish(document, releases, cert_path)
        if not problems:
            self.prune_cache(releases)
        LOG.info("Published %d plugin(s) to %s/update-center.json in %.1fs%s",
                 len(document["plugins"]), self.config.update_center_url, time.monotonic() - started,
                 f" ({len(problems)} file(s) skipped because of errors)" if problems else "")
        for plugin_id, entry in document["plugins"].items():
            LOG.info("  %s %s (requires Jenkins %s)", plugin_id, entry["version"], entry["requiredCore"])
        return document, problems


def _write(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _index_html(config, document):
    rows = "\n".join(
        f"<tr><td>{html.escape(entry.get('title', name))}</td><td><code>{html.escape(name)}</code></td>"
        f"<td>{html.escape(entry['version'])}</td><td>{html.escape(entry['requiredCore'])}</td>"
        f"<td><a href=\"download/plugins/{html.escape(name)}/\">all versions</a></td></tr>"
        for name, entry in document["plugins"].items())
    site_url = html.escape(config.update_center_url + "/update-center.json")
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{html.escape(config.update_center_id)} update center</title>
<style>body{{font-family:sans-serif;margin:2em}}td,th{{padding:.3em .8em;text-align:left}}</style></head>
<body><h1>{html.escape(config.update_center_id)} Jenkins update center</h1>
<p>Update site URL for Jenkins: <code>{site_url}</code>.
Trust <a href="update-center.crt">update-center.crt</a> by copying it to <code>$JENKINS_HOME/update-center-rootCAs/</code>.</p>
<p>Generated {html.escape(document['generationTimestamp'])}.</p>
<table><tr><th>Plugin</th><th>Id</th><th>Latest</th><th>Requires Jenkins</th><th></th></tr>
{rows}
</table></body></html>
"""


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

class SiteHandler(SimpleHTTPRequestHandler):
    extensions_map = dict(SimpleHTTPRequestHandler.extensions_map, **{
        ".hpi": "application/java-archive",
        ".jpi": "application/java-archive",
        ".json": "application/json",
        ".crt": "application/x-x509-ca-cert",
    })
    server_version = "jenkins-private-update-center"
    sys_version = ""

    def __init__(self, *args, directory=None, **kwargs):
        super().__init__(*args, directory=directory, **kwargs)

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/healthz":
            ready = os.path.exists(os.path.join(self.directory, "update-center.json"))
            self.send_response(200 if ready else 503)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok\n" if ready else b"no update center published yet\n")
            return
        super().do_GET()

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        if self.path.split("?", 1)[0].endswith(".json"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, format, *args):
        LOG.debug("%s %s", self.address_string(), format % args)

    def log_request(self, code="-", size="-"):
        LOG.info("%s \"%s\" %s", self.address_string(), self.requestline, code)


def drop_privileges(config):
    if os.name != "posix" or os.getuid() != 0 or config.run_as_root:
        return
    uid = gid = int(os.environ.get("RUN_AS_UID", "10001"))
    for root, directories, files in os.walk(config.data_dir):
        for name in directories + files:
            os.lchown(os.path.join(root, name), uid, gid)
    os.lchown(config.data_dir, uid, gid)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    LOG.info("Running as uid %d", uid)


def serve(config):
    os.makedirs(config.data_dir, exist_ok=True)
    os.makedirs(config.sites_dir, exist_ok=True)
    ensure_signing_material(config)
    if not os.path.exists(config.www_link):
        # Serve the certificate and a placeholder until the first generation finishes.
        placeholder = os.path.join(config.sites_dir, "00000000-empty")
        os.makedirs(placeholder, exist_ok=True)
        shutil.copyfile(os.path.join(config.signing_dir, "update-center.crt"),
                        os.path.join(placeholder, "update-center.crt"))
        os.symlink(os.path.relpath(placeholder, config.data_dir), config.www_link)

    handler = functools.partial(SiteHandler, directory=config.www_link)
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.address_family = socket.AF_INET6 if ":" in config.listen_address else socket.AF_INET
    server = ThreadingHTTPServer((config.listen_address, config.listen_port), handler)
    server.daemon_threads = True
    drop_privileges(config)  # after binding the (possibly privileged) port
    LOG.info("Serving %s on %s:%d; Jenkins update site URL: %s/update-center.json",
             config.www_link, config.listen_address, config.listen_port, config.update_center_url)

    stop = threading.Event()

    def sync_loop():
        generator = None
        while not stop.is_set():
            try:
                generator = generator or Generator(config)
                generator.run_once()
            except (NexusError, ConfigError, OSError, ValueError) as error:
                LOG.error("Update center generation failed: %s", error)
            except Exception:  # keep serving the last good site whatever happens
                LOG.exception("Update center generation failed unexpectedly")
            if config.sync_interval <= 0:
                return
            stop.wait(config.sync_interval)

    threading.Thread(target=sync_loop, name="sync", daemon=True).start()

    def shutdown(signum, frame):
        LOG.info("Received signal %d, shutting down", signum)
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    server.serve_forever()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", nargs="?", default="serve", choices=("serve", "generate", "print-cert"),
                        help="serve (default): serve the site and regenerate it periodically; "
                             "generate: one generation, exit code 1 on errors; print-cert: show the signing certificate")
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z")
    try:
        config = Config.from_env()
        if args.command == "serve":
            serve(config)
            return 0
        if args.command == "print-cert":
            _, cert_path = ensure_signing_material(config)
            with open(cert_path, encoding="ascii") as handle:
                sys.stdout.write(handle.read())
            return 0
        _, problems = Generator(config).run_once()
        return 1 if problems else 0
    except (ConfigError, NexusError) as error:
        LOG.error("%s", error)
        return 2


if __name__ == "__main__":
    sys.exit(main())
