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


def normalize_platform(value):
    """Use containerd's architecture aliases and default variants for OCI identity."""
    if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)?", value):
        raise ValueError(f"invalid platform: {value!r}")
    parts = value.lower().split("/")
    operating_system, architecture = parts[:2]
    variant = parts[2] if len(parts) == 3 else ""
    if architecture == "i386":
        architecture, variant = "386", ""
    elif architecture in ("x86_64", "x86-64", "amd64"):
        architecture = "amd64"
        variant = "" if variant == "v1" else variant
    elif architecture in ("aarch64", "arm64"):
        architecture = "arm64"
        if variant in ("8", "v8", "v8.0"):
            variant = ""
        elif variant in ("9", "9.0", "v9.0"):
            variant = "v9"
    elif architecture in ("armhf", "armel"):
        architecture, variant = "arm", "v7" if architecture == "armhf" else "v6"
    elif architecture == "arm":
        if variant in ("", "7"):
            variant = "v7"
        elif variant in ("5", "6", "8"):
            variant = "v" + variant
    return "/".join([operating_system, architecture] + ([variant] if variant else []))


class Registry:
    def __init__(self, scheme="https"):
        self.scheme = scheme
        self.tokens = {}

    @staticmethod
    def _reference(image):
        host, path = image.split("/", 1)
        if "@" in path:
            repository, reference = path.rsplit("@", 1)
        else:
            repository, reference = path.rsplit(":", 1)
        return host, repository, reference

    def _get(self, host, repository, kind, reference):
        scope = (host, repository)
        url = f"{self.scheme}://{host}/v2/{repository}/{kind}/{reference}"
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
                raise RuntimeError(f"registry returned an invalid content digest for {url}")
            if reference.startswith("sha256:") and reference != digest:
                raise RuntimeError(f"registry returned different content for {url}")
            return digest, body

    def digest(self, image):
        host, repository, reference = self._reference(image)
        content = self._get(host, repository, "manifests", reference)
        if content is not None and "@" in image and reference != content[0]:
            raise RuntimeError(f"registry returned different content for {image}")
        return content[0] if content is not None else None

    def inspect(self, image):
        """Read verified manifest/config content; only a missing root is absence.

        Runnable platforms come from image configs, not merely index claims.
        BuildKit attestation descriptors are excluded only when explicitly marked
        as attestations with the conventional unknown/unknown platform.
        """
        host, repository, reference = self._reference(image)
        content = self._get(host, repository, "manifests", reference)
        if content is None:
            return None
        root_digest, _ = content
        platforms = {}
        if "@" in image and reference != root_digest:
            raise RuntimeError(f"registry returned different content for {image}")

        def descriptor_content(descriptor, kind):
            digest = descriptor.get("digest", "")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise RuntimeError("invalid registry content descriptor")
            fetched = self._get(host, repository, kind, digest)
            if fetched is None:
                raise RuntimeError(f"missing referenced registry content: {digest}")
            if descriptor.get("size") != len(fetched[1]):
                raise RuntimeError(f"registry descriptor size mismatch: {digest}")
            return fetched

        def platform_name(value):
            os_name, architecture = value.get("os"), value.get("architecture")
            if not isinstance(os_name, str) or not isinstance(architecture, str):
                raise RuntimeError("registry image is missing its platform")
            name = f"{os_name}/{architecture}"
            if value.get("variant"):
                name += "/" + value["variant"]
            name = normalize_platform(name)
            if "unknown" in name.split("/")[:2]:
                raise RuntimeError("unmarked non-runnable registry descriptor")
            return name

        def visit(fetched, expected=None, depth=0):
            if depth > 4:
                raise RuntimeError("registry index nesting is too deep")
            manifest = json.loads(fetched[1])
            if manifest.get("schemaVersion") != 2:
                raise RuntimeError("unsupported registry manifest schema")
            media_type = manifest.get("mediaType")
            if media_type in ("application/vnd.oci.image.index.v1+json",
                              "application/vnd.docker.distribution.manifest.list.v2+json"):
                entries = manifest.get("manifests")
                if not isinstance(entries, list) or not entries or expected is not None:
                    raise RuntimeError("invalid registry platform index")
                for descriptor in entries:
                    claimed = descriptor.get("platform", {})
                    attestation = descriptor.get("annotations", {}).get(
                        "vnd.docker.reference.type") == "attestation-manifest"
                    if attestation:
                        if claimed != {"os": "unknown", "architecture": "unknown"}:
                            raise RuntimeError("attestation claims a runnable platform")
                        # Attestations are not runnable images and do not supply provenance labels.
                        continue
                    name = platform_name(claimed)
                    visit(descriptor_content(descriptor, "manifests"), name, depth + 1)
                return
            if media_type not in ("application/vnd.oci.image.manifest.v1+json",
                                  "application/vnd.docker.distribution.manifest.v2+json"):
                raise RuntimeError("unsupported registry image media type")
            config = json.loads(descriptor_content(manifest.get("config", {}), "blobs")[1])
            name = platform_name(config)
            if expected is not None and name != expected:
                raise RuntimeError("registry descriptor and config platforms disagree")
            labels = config.get("config", {}).get("Labels", {})
            if not isinstance(labels, dict) or any(
                    not isinstance(key, str) or not isinstance(value, str)
                    for key, value in labels.items()):
                raise RuntimeError("invalid registry image labels")
            if name in platforms:
                raise RuntimeError(f"duplicate runnable registry platform: {name}")
            platforms[name] = labels

        visit(content)
        if not platforms:
            raise RuntimeError("registry image has no runnable platforms")
        return {"digest": root_digest, "platforms": platforms}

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
