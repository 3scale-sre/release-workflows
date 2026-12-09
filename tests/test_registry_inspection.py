"""Registry inspection verifies content-addressed provenance and runnable platforms."""

import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from registry import Registry


IMAGE = "registry.example/team/app:candidate"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"


def encoded(value):
    return json.dumps(value, sort_keys=True).encode()


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


class InspectionTests(unittest.TestCase):
    def setUp(self):
        self.contents = {}
        self.registry = Registry(scheme="http")
        self.transport = patch("registry.urllib.request.urlopen", side_effect=self.fetch)
        self.transport.start()
        self.addCleanup(self.transport.stop)

    def fetch(self, request, timeout):
        self.assertEqual(timeout, 30)
        self.assertTrue(request.full_url.startswith("http://registry.example/v2/team/app/"))
        key = request.full_url.removeprefix("http://registry.example/v2/team/app/")
        if key not in self.contents:
            raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)
        body = self.contents[key]
        if isinstance(body, Exception):
            raise body
        response = io.BytesIO(body)
        response.headers = {"Docker-Content-Digest": digest(body)}
        return response

    def add(self, kind, value):
        body = encoded(value)
        descriptor = {"digest": digest(body), "size": len(body)}
        self.contents[kind + "/" + descriptor["digest"]] = body
        return descriptor

    def image(self, architecture="amd64", labels=None, variant=None):
        config = {"os": "linux", "architecture": architecture,
                  "config": {"Labels": labels or {"provenance": "expected"}}}
        if variant:
            config["variant"] = variant
        config_descriptor = self.add("blobs", config)
        config_descriptor["mediaType"] = "application/vnd.oci.image.config.v1+json"
        manifest = {"schemaVersion": 2, "mediaType": OCI_MANIFEST,
                    "config": config_descriptor, "layers": []}
        descriptor = self.add("manifests", manifest)
        descriptor.update(mediaType=OCI_MANIFEST,
                          platform={key: config[key] for key in ("os", "architecture")})
        if variant:
            descriptor["platform"]["variant"] = variant
        return descriptor

    def root(self, value):
        self.contents["manifests/candidate"] = encoded(value)
        return digest(encoded(value))

    def index(self, descriptors):
        return self.root({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": descriptors})

    def single(self, descriptor):
        body = self.contents["manifests/" + descriptor["digest"]]
        self.contents["manifests/candidate"] = body
        return digest(body)

    def test_single_image_provenance_comes_from_verified_config(self):
        expected = self.single(self.image(labels={"source": "full-sha"}))
        self.assertEqual(self.registry.inspect(IMAGE), {
            "digest": expected, "platforms": {"linux/amd64": {"source": "full-sha"}}})

    def test_multi_platform_retains_per_platform_labels_and_variant(self):
        expected = self.index([self.image(labels={"source": "one"}),
                               self.image("arm64", {"source": "two"}, "v9")])
        self.assertEqual(self.registry.inspect(IMAGE), {
            "digest": expected, "platforms": {"linux/amd64": {"source": "one"},
                                               "linux/arm64/v9": {"source": "two"}}})

    def test_platform_alias_matches_normalized_config_and_rejects_duplicate_platform(self):
        descriptor = self.image("arm64", {"source": "arm-source"})
        descriptor["platform"]["variant"] = "v8"
        expected = self.index([descriptor])
        self.assertEqual(self.registry.inspect(IMAGE), {
            "digest": expected, "platforms": {"linux/arm64": {"source": "arm-source"}}})
        self.index([descriptor, self.image("arm64", {"source": "duplicate"}, "v8")])
        with self.assertRaisesRegex(RuntimeError, "duplicate runnable"):
            self.registry.inspect(IMAGE)

    def test_explicit_attestations_are_not_runnable_outputs(self):
        attestation = {"digest": "sha256:" + "a" * 64, "size": 1,
                       "platform": {"os": "unknown", "architecture": "unknown"},
                       "annotations": {"vnd.docker.reference.type": "attestation-manifest"}}
        self.index([self.image(), attestation])
        self.assertEqual(set(self.registry.inspect(IMAGE)["platforms"]), {"linux/amd64"})
        self.index([attestation])
        with self.assertRaisesRegex(RuntimeError, "no runnable"):
            self.registry.inspect(IMAGE)
        del attestation["annotations"]
        self.index([self.image(), attestation])
        with self.assertRaisesRegex(RuntimeError, "non-runnable"):
            self.registry.inspect(IMAGE)

    def test_attestation_may_not_hide_runnable_descriptor(self):
        descriptor = self.image()
        descriptor["annotations"] = {"vnd.docker.reference.type": "attestation-manifest"}
        self.index([descriptor])
        with self.assertRaisesRegex(RuntimeError, "attestation claims"):
            self.registry.inspect(IMAGE)

    def test_config_and_index_platform_disagreement_is_fatal(self):
        descriptor = self.image()
        descriptor["platform"]["architecture"] = "arm64"
        self.index([descriptor])
        with self.assertRaisesRegex(RuntimeError, "platforms disagree"):
            self.registry.inspect(IMAGE)

    def test_config_body_digest_and_descriptor_size_are_verified(self):
        descriptor = self.image()
        self.single(descriptor)
        manifest = json.loads(self.contents["manifests/candidate"])
        config_key = "blobs/" + manifest["config"]["digest"]
        original = self.contents[config_key]
        self.contents[config_key] = encoded({"os": "linux", "architecture": "arm64"})
        with self.assertRaisesRegex(RuntimeError, "different content"):
            self.registry.inspect(IMAGE)
        self.contents[config_key] = original
        manifest["config"]["size"] += 1
        self.root(manifest)
        with self.assertRaisesRegex(RuntimeError, "size mismatch"):
            self.registry.inspect(IMAGE)

    def test_manifest_digest_pinning_and_child_sizes_are_verified(self):
        descriptor = self.image()
        original = copy.deepcopy(descriptor)
        descriptor["size"] += 1
        self.index([descriptor])
        with self.assertRaisesRegex(RuntimeError, "size mismatch"):
            self.registry.inspect(IMAGE)
        self.index([original])
        key = "manifests/" + original["digest"]
        self.contents[key] = encoded({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": []})
        with self.assertRaisesRegex(RuntimeError, "different content"):
            self.registry.inspect(IMAGE)

    def test_only_missing_root_is_absence(self):
        self.assertIsNone(self.registry.inspect(IMAGE))
        descriptor = self.image()
        self.index([descriptor])
        del self.contents["manifests/" + descriptor["digest"]]
        with self.assertRaisesRegex(RuntimeError, "missing referenced"):
            self.registry.inspect(IMAGE)
        self.contents["manifests/candidate"] = urllib.error.HTTPError(IMAGE, 503, "outage", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.registry.inspect(IMAGE)

    def test_one_repository_token_authenticates_index_manifests_and_configs(self):
        self.index([self.image(), self.image("arm64")])
        token_requests = []
        authenticated = []
        def authenticated_fetch(request, timeout):
            if request.full_url.startswith("https://auth.example/token?"):
                token_requests.append(request)
                reply = io.BytesIO(b'{"token":"inspection-token"}')
                reply.headers = {}
                return reply
            if request.get_header("Authorization") != "Bearer inspection-token":
                raise urllib.error.HTTPError(request.full_url, 401, "authenticate", {
                    "WWW-Authenticate": 'Bearer realm="https://auth.example/token",service="registry.example"',
                }, None)
            authenticated.append(request.full_url)
            return self.fetch(request, timeout)
        with patch("registry.urllib.request.urlopen", side_effect=authenticated_fetch):
            result = self.registry.inspect(IMAGE)
        self.assertEqual(set(result["platforms"]), {"linux/amd64", "linux/arm64"})
        self.assertEqual(len(token_requests), 1)
        self.assertEqual(len(authenticated), 5)
        self.assertTrue(any("/blobs/" in url for url in authenticated))
        self.assertTrue(any("/manifests/" in url for url in authenticated))

    def test_duplicate_platforms_are_not_collapsed(self):
        self.index([self.image(), self.image(labels={"other": "content"})])
        with self.assertRaisesRegex(RuntimeError, "duplicate runnable"):
            self.registry.inspect(IMAGE)

    def test_absent_or_nonstring_labels_are_not_invented(self):
        descriptor = self.image()
        self.single(descriptor)
        manifest = json.loads(self.contents["manifests/candidate"])
        manifest["config"] = self.add("blobs", {
            "os": "linux", "architecture": "amd64", "config": {}})
        self.root(manifest)
        self.assertEqual(self.registry.inspect(IMAGE)["platforms"], {"linux/amd64": {}})
        manifest["config"] = self.add("blobs", {
            "os": "linux", "architecture": "amd64", "config": {"Labels": {"source": 1}}})
        self.root(manifest)
        with self.assertRaisesRegex(RuntimeError, "invalid registry image labels"):
            self.registry.inspect(IMAGE)


if __name__ == "__main__":
    unittest.main()
