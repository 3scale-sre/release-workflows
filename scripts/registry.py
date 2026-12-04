"""Registry v2 reads: distinguish an absent manifest from an unavailable registry."""

import base64
import hashlib
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))


class Registry:
    def __init__(self, scheme="https"):
        self.scheme = scheme
        self.tokens = {}

    def digest(self, image):
        host, path = image.split("/", 1)
        if "@" in path:
            repository, reference = path.rsplit("@", 1)
        else:
            repository, reference = path.rsplit(":", 1)
        scope = (host, repository)
        url = f"{self.scheme}://{host}/v2/{repository}/manifests/{reference}"
        headers = {"Accept": ACCEPT}
        if scope in self.tokens:
            headers["Authorization"] = f"Bearer {self.tokens[scope]}"
        try:
            response = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code != 401:
                raise
            challenge = error.headers.get("WWW-Authenticate", "")
            if not challenge.lower().startswith("bearer "):
                raise RuntimeError(f"unsupported registry authentication for {host}") from error
            fields = urllib.request.parse_keqv_list(urllib.request.parse_http_list(challenge[7:]))
            realm = fields.get("realm", "")
            # Never send registry credentials to a plaintext token service.
            if urllib.parse.urlparse(realm).scheme != "https":
                raise RuntimeError("registry token service must use HTTPS") from error
            query = urllib.parse.urlencode({
                "service": fields.get("service", ""),
                "scope": f"repository:{repository}:pull",
            })
            token_headers = {}
            user, password = os.environ.get("REGISTRY_USER"), os.environ.get("REGISTRY_PASSWORD")
            if user and password:
                credential = base64.b64encode(f"{user}:{password}".encode()).decode()
                token_headers["Authorization"] = f"Basic {credential}"
            token_url = realm + ("&" if "?" in realm else "?") + query
            with urllib.request.urlopen(urllib.request.Request(token_url, headers=token_headers), timeout=30) as reply:
                token_body = json.load(reply)
            token = token_body.get("token") or token_body.get("access_token")
            if not token:
                raise RuntimeError(f"registry token service returned no token for {host}")
            self.tokens[scope] = token
            headers["Authorization"] = f"Bearer {token}"
            try:
                response = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30)
            except urllib.error.HTTPError as authenticated_error:
                if authenticated_error.code == 404:
                    return None
                raise
        with response:
            body = response.read()
            digest = "sha256:" + hashlib.sha256(body).hexdigest()
            advertised = response.headers.get("Docker-Content-Digest", digest)
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", advertised) or advertised != digest:
                raise RuntimeError(f"registry returned an invalid manifest digest for {image}")
            if "@" in path and reference != digest:
                raise RuntimeError(f"registry returned different content for {image}")
            return digest

    def promote(self, image, digest):
        repository = image.rsplit(":", 1)[0]
        latest = f"{repository}:latest"
        if self.digest(latest) != digest:
            subprocess.run([
                "skopeo", "copy", "--all", "--preserve-digests",
                f"docker://{repository}@{digest}", f"docker://{latest}",
            ], check=True)
        if self.digest(latest) != digest:
            raise RuntimeError(f"catalog latest does not resolve to {digest}")
