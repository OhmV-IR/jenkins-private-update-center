import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile

import update_center as uc

DATA = os.path.join(os.path.dirname(__file__), "data")


class CanonicalJsonTest(unittest.TestCase):
    def test_matches_jenkins_json_lib_byte_for_byte(self):
        # tests/data/canonical-expected-jsonlib.txt was produced by json-lib 2.4-jenkins-15
        # (the library Jenkins uses to verify update site signatures) via writeCanonical().
        with open(os.path.join(DATA, "canonical-input.json"), encoding="utf-8") as handle:
            document = json.load(handle)
        with open(os.path.join(DATA, "canonical-expected-jsonlib.txt"), "rb") as handle:
            expected = handle.read()
        self.assertEqual(uc.canonical_json(document).encode("utf-8"), expected)

    def test_rejects_floats(self):
        with self.assertRaises(TypeError):
            uc.canonical_json({"a": 1.5})


class SigningTest(unittest.TestCase):
    def test_signature_verifies_with_certificate(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        with tempfile.TemporaryDirectory() as data_dir:
            config = uc.Config.from_env({"NEXUS_URL": "http://nexus/repository/r/", "UPDATE_CENTER_URL": "http://uc",
                                         "DATA_DIR": data_dir})
            key_path, cert_path = uc.ensure_signing_material(config)
            self.assertEqual(oct(os.stat(key_path).st_mode & 0o777), "0o600")
            # A second call keeps the existing key (Jenkins trusts its certificate).
            with open(cert_path, "rb") as handle:
                first = handle.read()
            uc.ensure_signing_material(config)
            with open(cert_path, "rb") as handle:
                self.assertEqual(first, handle.read())

            document = {"id": "x", "plugins": {"p": {"title": "Ünïcode \"q\"", "size": 3}}, "updateCenterVersion": "1"}
            signature = uc.Signer(key_path, cert_path).sign(document)
            payload = uc.canonical_json(document).encode()
            certificate = x509.load_der_x509_certificate(base64.b64decode(signature["certificates"][0]))
            certificate.public_key().verify(base64.b64decode(signature["correct_signature"]), payload,
                                            padding.PKCS1v15(), hashes.SHA1())
            certificate.public_key().verify(bytes.fromhex(signature["correct_signature512"]), payload,
                                            padding.PKCS1v15(), hashes.SHA512())
            self.assertEqual(signature["correct_digest512"], hashlib.sha512(payload).hexdigest())
            self.assertEqual(signature["correct_digest"], base64.b64encode(hashlib.sha1(payload).digest()).decode())


class ManifestTest(unittest.TestCase):
    MANIFEST = (b"Manifest-Version: 1.0\r\n"
                b"Short-Name: my-plugin\r\n"
                b"Long-Name: My Plugin\r\n"
                b"Plugin-Version: 1.2.3\r\n"
                b"Jenkins-Version: 2.479.3\r\n"
                b"Plugin-Dependencies: credentials:1415.v831096eb_5534,workflow-step-api:\r\n"
                b" 700.v6e45cb_a_5a_a_21;resolution:=optional\r\n"
                b"Plugin-Developers: Jane Doe:jdoe:jane@example.com,Bob::\r\n"
                b"\r\n"
                b"Name: some/entry\r\n"
                b"Short-Name: not-main-section\r\n")

    def test_parse(self):
        manifest = uc.parse_manifest(self.MANIFEST)
        self.assertEqual(manifest["Short-Name"], "my-plugin")
        self.assertEqual(uc.parse_dependencies(manifest["Plugin-Dependencies"]), [
            {"name": "credentials", "optional": False, "version": "1415.v831096eb_5534"},
            {"name": "workflow-step-api", "optional": True, "version": "700.v6e45cb_a_5a_a_21"},
        ])
        self.assertEqual(uc.parse_developers(manifest["Plugin-Developers"]), [
            {"developerId": "jdoe", "name": "Jane Doe", "email": "jane@example.com"}, {"name": "Bob"}])

    def test_pom_details(self):
        pom = ('<project xmlns="http://maven.apache.org/POM/4.0.0"><name>N</name>'
               '<description> Does\n  things </description><scm><url>https://g/x</url></scm></project>')
        self.assertEqual(uc.pom_details(pom), {"name": "N", "description": "Does things", "scm": "https://g/x"})
        self.assertEqual(uc.pom_details("not xml"), {})


class VersionTest(unittest.TestCase):
    def test_ordering(self):
        ordered = ["1.0-alpha-1", "1.0-beta", "1.0-rc1", "1.0", "1.0.1", "1.2", "1.10", "2.0",
                   "1234.v5678abcd", "1235.vdeadbeef"]
        shuffled = list(reversed(ordered))
        self.assertEqual(sorted(shuffled, key=uc.version_key), ordered)
        self.assertEqual(uc.compare_versions("1.0", "1.0.0"), 0)


class FakeNexus:
    repository = "maven-releases"
    repository_url = "http://nexus/repository/maven-releases/"

    def __init__(self, files):
        self.files = files  # path -> bytes
        self.downloads = 0

    def search_plugin_assets(self):
        return [{"path": path, "checksum": {"sha256": hashlib.sha256(data).hexdigest()},
                 "lastModified": "2026-10-04T19:32:46.123+00:00"}
                for path, data in self.files.items() if path.endswith(".hpi")]

    def download(self, path, destination, expected_sha256=None):
        self.downloads += 1
        with open(destination, "wb") as handle:
            handle.write(self.files[path])
        return hashlib.sha256(self.files[path]).hexdigest()

    def fetch_text(self, path):
        data = self.files.get(path)
        return data.decode() if data is not None else None


def make_hpi(name, version, deps=""):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        manifest = f"Manifest-Version: 1.0\nShort-Name: {name}\nLong-Name: {name} title\nPlugin-Version: {version}\n" \
                   f"Jenkins-Version: 2.479.3\n" + (f"Plugin-Dependencies: {deps}\n" if deps else "")
        archive.writestr("META-INF/MANIFEST.MF", manifest)
    return buffer.getvalue()


class GeneratorTest(unittest.TestCase):
    def test_generates_signed_site_with_latest_versions(self):
        files = {}
        for version in ("1.0.0", "1.10.0", "1.9.0"):
            path = f"io/ohmvir/demo/{version}/demo-{version}.hpi"
            files[path] = make_hpi("demo", version, "other:1.0" if version == "1.10.0" else "")
            files[path[:-4] + ".pom"] = b"<project><description>Demo plugin</description></project>"
        files["io/ohmvir/other/1.0/other-1.0.hpi"] = make_hpi("other", "1.0")
        files["io/ohmvir/demo/1.0.0/demo-1.0.0-sources.hpi"] = b"ignored classifier"
        nexus = FakeNexus(files)
        with tempfile.TemporaryDirectory() as data_dir:
            config = uc.Config.from_env({"NEXUS_URL": "http://nexus/repository/maven-releases/",
                                         "UPDATE_CENTER_URL": "http://uc.example:8089/", "DATA_DIR": data_dir})
            generator = uc.Generator(config, nexus=nexus)
            document, problems = generator.run_once()
            self.assertEqual(problems, [])
            self.assertEqual(sorted(document["plugins"]), ["demo", "other"])
            demo = document["plugins"]["demo"]
            self.assertEqual(demo["version"], "1.10.0")
            self.assertEqual(demo["previousVersion"], "1.9.0")
            self.assertEqual(demo["excerpt"], "Demo plugin")
            self.assertEqual(demo["dependencies"], [{"name": "other", "optional": False, "version": "1.0"}])
            self.assertEqual(demo["url"], "http://uc.example:8089/download/plugins/demo/1.10.0/demo.hpi")

            www = config.www_link
            with open(os.path.join(www, "update-center.json"), encoding="utf-8") as handle:
                text = handle.read()
            self.assertTrue(text.startswith("updateCenter.post(") and text.rstrip().endswith(");"))
            with open(os.path.join(www, "update-center.actual.json"), encoding="utf-8") as handle:
                published = json.load(handle)
            self.assertIn("correct_signature512", published.pop("signature"))
            self.assertEqual(published, document)
            with open(os.path.join(www, "download/plugins/demo/1.10.0/demo.hpi"), "rb") as handle:
                data = handle.read()
            self.assertEqual(base64.b64encode(hashlib.sha256(data).digest()).decode(), demo["sha256"])
            self.assertTrue(os.path.exists(os.path.join(www, "update-center.crt")))

            # A second run reuses the cache and swaps the published tree.
            generator.run_once()
            self.assertEqual(nexus.downloads, 4)
            self.assertTrue(os.path.islink(www))

    def test_config_validation(self):
        with self.assertRaises(uc.ConfigError):
            uc.Config.from_env({"UPDATE_CENTER_URL": "http://uc"})
        with self.assertRaises(uc.ConfigError):
            uc.Config.from_env({"NEXUS_URL": "http://n/repository/r/", "UPDATE_CENTER_URL": "http://uc",
                                "NEXUS_USER": "only-user"})
        with self.assertRaises(uc.ConfigError):
            uc.Nexus(uc.Config.from_env({"NEXUS_URL": "http://n/no-repo/", "UPDATE_CENTER_URL": "http://uc"}))


class RedirectDescriptionTest(unittest.TestCase):
    """A cross-origin redirect is refused; the error must say why without leaking its query string."""

    def _error(self, location):
        import email.message
        import urllib.error
        headers = email.message.Message()
        headers["Location"] = location
        return urllib.error.HTTPError("https://nexus.example/service/rest/v1/search/assets?repository=r",
                                      302, "Found", headers, None)

    def _nexus(self, **extra):
        env = {"NEXUS_URL": "https://nexus.example/repository/r/", "UPDATE_CENTER_URL": "http://uc"}
        env.update(extra)
        return uc.Nexus(uc.Config.from_env(env))

    def test_cloudflare_access_with_token(self):
        nexus = self._nexus(CF_ACCESS_CLIENT_ID="id-value", CF_ACCESS_CLIENT_SECRET="secret-value")
        text = nexus._describe(self._error(
            "https://team.cloudflareaccess.com/cdn-cgi/access/login/nexus.example?kid=abc&redirect_url=%2F"))
        self.assertIn("HTTP 302", text)
        self.assertIn("did not accept the service token", text)
        self.assertIn("Service Auth", text)
        self.assertNotIn("kid=", text)
        self.assertNotIn("secret-value", text)
        self.assertNotIn("id-value", text)

    def test_cloudflare_access_without_token(self):
        text = self._nexus()._describe(self._error("https://team.cloudflareaccess.com/cdn-cgi/access/login/x"))
        self.assertIn("no service token is set", text)

    def test_other_origin(self):
        text = self._nexus()._describe(self._error("http://nexus.example/service/rest/v1/search/assets?x=1"))
        self.assertIn("different origin", text)
        self.assertIn("http://nexus.example/service/rest/v1/search/assets", text)
        self.assertNotIn("x=1", text)


if __name__ == "__main__":
    unittest.main()
