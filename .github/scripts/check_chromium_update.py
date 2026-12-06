#!/usr/bin/env python3
import argparse
import json
import os
import urllib.error
import urllib.request

CHROMIUM_RELEASES_URL = "https://chromiumdash.appspot.com/fetch_releases?channel=Stable"
GHCR_API = "https://ghcr.io/v2"
MANIFEST_ACCEPT = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)


def version_key(version):
    return tuple(int(part) for part in version.split("."))


def fetch_json(url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def latest_stable_chromium():
    releases = fetch_json(CHROMIUM_RELEASES_URL)
    versions = {release["version"] for release in releases if release.get("version")}
    if not versions:
        raise RuntimeError("ChromiumDash returned no stable versions")
    return max(versions, key=version_key)


def registry_headers(image_repository, accept):
    token_response = fetch_json(f"https://ghcr.io/token?scope=repository:{image_repository}:pull")
    return {
        "Authorization": f"Bearer {token_response['token']}",
        "Accept": accept,
    }


def published_image_version(image_repository, reference):
    try:
        manifest_headers = registry_headers(image_repository, MANIFEST_ACCEPT)
        root_manifest = fetch_json(f"{GHCR_API}/{image_repository}/manifests/{reference}", manifest_headers)
        manifest = root_manifest
        if root_manifest.get("manifests"):
            linux_amd64 = next(
                (
                    item
                    for item in root_manifest["manifests"]
                    if item.get("platform", {}).get("os") == "linux" and item.get("platform", {}).get("architecture") == "amd64"
                ),
                root_manifest["manifests"][0],
            )
            manifest = fetch_json(f"{GHCR_API}/{image_repository}/manifests/{linux_amd64['digest']}", manifest_headers)

        config_digest = manifest.get("config", {}).get("digest")
        if not config_digest:
            return None
        config = fetch_json(f"{GHCR_API}/{image_repository}/blobs/{config_digest}", manifest_headers)
        labels = config.get("config", {}).get("Labels") or {}
        return labels.get("org.opencontainers.image.version")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def write_output(name, value):
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def write_summary(lines):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image-repository", required=True)
    parser.add_argument("--reference", default="latest")
    args = parser.parse_args()

    latest_version = latest_stable_chromium()
    current_version = published_image_version(args.image_repository, args.reference)
    update_available = current_version is None or version_key(current_version) < version_key(latest_version)

    print(f"latest Chromium stable: {latest_version}")
    print(f"published {args.reference} image version: {current_version or 'not found'}")
    print(f"update available: {update_available}")

    write_output("latest_version", latest_version)
    write_output("current_version", current_version or "")
    write_output("update_available", str(update_available).lower())

    write_summary(
        [
            "## Chromium backend update check",
            "",
            "| Version | Value |",
            "| --- | --- |",
            f"| Latest upstream stable | `{latest_version}` |",
            f"| Published `{args.reference}` image | `{current_version or 'not found'}` |",
            f"| Build required | `{str(update_available).lower()}` |",
            "",
        ]
    )


if __name__ == "__main__":
    main()
