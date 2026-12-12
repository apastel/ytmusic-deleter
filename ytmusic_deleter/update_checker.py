import requests
from packaging.version import Version

LATEST_RELEASE_API_URL = "https://api.github.com/repos/apastel/ytmusic-deleter/releases/latest"


def check_for_update(current_version: str) -> str | None:
    response = requests.get(
        LATEST_RELEASE_API_URL,
        headers={"Accept": "application/vnd.github+json"},
        timeout=5,
    )
    response.raise_for_status()

    release = response.json()
    if not isinstance(release, dict) or not isinstance(release.get("tag_name"), str):
        raise ValueError("GitHub latest release response did not contain a valid tag_name.")

    latest_version = release["tag_name"]
    if Version(latest_version) > Version(current_version):
        return latest_version
    return None
