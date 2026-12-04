"""Registry protocol tests; every HTTP response is local and deterministic."""

import hashlib
import io
import json
from email.message import Message
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from registry import Registry


MANIFEST = json.dumps({
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.manifest.v1+json",
    "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
               "digest": "sha256:" + "a" * 64, "size": 2},
    "layers": [],
}, sort_keys=True).encode()
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()
IMAGE = "registry.example/team/operator:v1.2.3"


def response(body=MANIFEST, **headers):
    reply = io.BytesIO(body)
    reply.headers = headers
    return reply


def http_error(code, challenge=None):
    headers = Message()
    if challenge:
        headers["WWW-Authenticate"] = challenge
    return urllib.error.HTTPError("https://registry.example/v2/team/operator/manifests/v1.2.3",
                                  code, "fixture HTTP failure", headers, None)


CHALLENGE = ('Bearer realm="https://auth.example/token",'
             'service="registry.example",scope="repository:team/operator:pull"')


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.opener_patch = patch("registry.urllib.request.urlopen")
        self.urlopen = self.opener_patch.start()
        self.addCleanup(self.opener_patch.stop)
        self.registry = Registry()

    def test_manifest_digest_is_computed_from_body(self):
        self.urlopen.return_value = response(**{"Docker-Content-Digest": DIGEST})
        self.assertEqual(self.registry.digest(IMAGE), DIGEST)
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.full_url,
                         "https://registry.example/v2/team/operator/manifests/v1.2.3")
        self.assertIn("application/vnd.oci.image.manifest.v1+json", request.get_header("Accept"))

    def test_missing_digest_header_still_hashes_manifest(self):
        self.urlopen.return_value = response()
        self.assertEqual(self.registry.digest(IMAGE), DIGEST)

    def test_digest_addressed_manifest_matches_requested_content(self):
        self.urlopen.return_value = response(**{"Docker-Content-Digest": DIGEST})
        self.assertEqual(self.registry.digest("registry.example/team/operator@" + DIGEST), DIGEST)

    def test_digest_addressed_manifest_cannot_return_different_content(self):
        self.urlopen.return_value = response(**{"Docker-Content-Digest": DIGEST})
        with self.assertRaises(RuntimeError):
            self.registry.digest("registry.example/team/operator@sha256:" + "b" * 64)

    def test_invalid_or_mismatched_advertised_digest_fails(self):
        for advertised in ("sha256:" + "b" * 64, "sha256:abc", "sha512:" + "a" * 128,
                           "sha256:" + "A" * 64):
            with self.subTest(digest=advertised):
                self.urlopen.return_value = response(**{"Docker-Content-Digest": advertised})
                with self.assertRaises(RuntimeError):
                    self.registry.digest(IMAGE)

    def test_only_not_found_is_absence(self):
        self.urlopen.side_effect = http_error(404)
        self.assertIsNone(self.registry.digest(IMAGE))
        self.urlopen.side_effect = http_error(500)
        with self.assertRaises(urllib.error.HTTPError) as failure:
            self.registry.digest(IMAGE)
        self.assertEqual(failure.exception.code, 500)

    def test_unauthenticated_denial_is_not_absence(self):
        for challenge in (None, 'Basic realm="private"'):
            with self.subTest(challenge=challenge):
                self.urlopen.side_effect = http_error(401, challenge)
                with self.assertRaises(RuntimeError):
                    self.registry.digest(IMAGE)

    def test_bearer_authentication_retries_and_caches_token(self):
        self.urlopen.side_effect = [http_error(401, CHALLENGE),
                                   response(b'{"token":"fixture-token"}'), response(), response()]
        with patch.dict("os.environ", {"REGISTRY_USER": "robot", "REGISTRY_PASSWORD": "secret"}):
            self.assertEqual(self.registry.digest(IMAGE), DIGEST)
            self.assertEqual(self.registry.digest(IMAGE), DIGEST)
        requests = [call.args[0] for call in self.urlopen.call_args_list]
        token_url = urllib.parse.urlparse(requests[1].full_url)
        self.assertEqual(token_url.scheme, "https")
        self.assertEqual(urllib.parse.parse_qs(token_url.query),
                         {"service": ["registry.example"], "scope": ["repository:team/operator:pull"]})
        self.assertEqual(requests[1].get_header("Authorization"), "Basic cm9ib3Q6c2VjcmV0")
        for request in requests[2:]:
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
        self.assertIsNone(requests[0].get_header("Authorization"))

    def test_access_token_response_is_supported(self):
        self.urlopen.side_effect = [http_error(401, CHALLENGE),
                                   response(b'{"access_token":"access"}'), response()]
        self.assertEqual(self.registry.digest(IMAGE), DIGEST)
        self.assertEqual(self.urlopen.call_args.args[0].get_header("Authorization"), "Bearer access")

    def test_authenticated_not_found_is_absence_but_denial_and_outage_fail(self):
        for status in (404, 401, 500):
            with self.subTest(status=status):
                self.registry = Registry()
                self.urlopen.side_effect = [http_error(401, CHALLENGE),
                                           response(b'{"token":"fixture-token"}'), http_error(status)]
                if status == 404:
                    self.assertIsNone(self.registry.digest(IMAGE))
                else:
                    with self.assertRaises(urllib.error.HTTPError) as failure:
                        self.registry.digest(IMAGE)
                    self.assertEqual(failure.exception.code, status)

    def test_token_service_failure_and_missing_token_are_fatal(self):
        for reply in (http_error(401), http_error(500), response(b'{}')):
            with self.subTest(reply=type(reply).__name__):
                self.registry = Registry()
                self.urlopen.side_effect = [http_error(401, CHALLENGE), reply]
                with self.assertRaises((urllib.error.HTTPError, RuntimeError)):
                    self.registry.digest(IMAGE)

    def test_plaintext_token_service_receives_no_credentials(self):
        self.urlopen.side_effect = http_error(401, CHALLENGE.replace("https://auth", "http://auth"))
        with patch.dict("os.environ", {"REGISTRY_USER": "robot", "REGISTRY_PASSWORD": "secret"}):
            with self.assertRaises(RuntimeError):
                self.registry.digest(IMAGE)
        self.assertEqual(self.urlopen.call_count, 1)

    def test_promotion_copies_immutable_digest_and_verifies_latest(self):
        self.urlopen.side_effect = [http_error(404), response()]
        with patch("registry.subprocess.run") as copy:
            self.registry.promote(IMAGE, DIGEST)
        copy.assert_called_once_with([
            "skopeo", "copy", "--all", "--preserve-digests",
            "docker://registry.example/team/operator@" + DIGEST,
            "docker://registry.example/team/operator:latest",
        ], check=True)

    def test_promotion_does_not_copy_an_already_matching_latest(self):
        self.urlopen.side_effect = [response(), response()]
        with patch("registry.subprocess.run") as copy:
            self.registry.promote(IMAGE, DIGEST)
        copy.assert_not_called()

    def test_failed_or_unverified_promotion_fails(self):
        self.urlopen.side_effect = [http_error(404), http_error(404)]
        with patch("registry.subprocess.run"):
            with self.assertRaises(RuntimeError):
                self.registry.promote(IMAGE, DIGEST)
        self.urlopen.side_effect = [http_error(404)]
        with patch("registry.subprocess.run", side_effect=subprocess.CalledProcessError(1, "skopeo")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.registry.promote(IMAGE, DIGEST)


if __name__ == "__main__":
    unittest.main()
