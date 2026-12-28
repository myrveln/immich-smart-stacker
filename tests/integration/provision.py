import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from tests.integration.assets import ASSET_FIXTURES, fixture_timestamp, make_asset_image


DEFAULT_API_URL = "http://127.0.0.1:2283/api"
USER_KEY_PERMISSIONS = ["asset.upload"]


class IntegrationSetupError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProvisionedEnvironment:
    server_version: str
    user_ids: dict[str, str]
    api_keys: dict[str, str]
    asset_ids: dict[str, list[str]]


def _api_url() -> str:
    value = os.getenv("IMMICH_TEST_API_URL", DEFAULT_API_URL).rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise IntegrationSetupError("IMMICH_TEST_API_URL must target a local loopback HTTP server")
    if not parsed.path.endswith("/api"):
        raise IntegrationSetupError("IMMICH_TEST_API_URL must include the /api path")
    return value


def _request(
    base_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    api_key: str | None = None,
    expected_status: tuple[int, ...],
    json_body: dict[str, Any] | None = None,
    data: dict[str, str] | None = None,
    files: dict[str, tuple[str, bytes, str]] | None = None,
) -> requests.Response:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if api_key:
        headers["x-api-key"] = api_key

    try:
        response = requests.request(
            method,
            f"{base_url}{path}",
            headers=headers,
            json=json_body,
            data=data,
            files=files,
            timeout=30,
        )
    except requests.RequestException as exc:
        raise IntegrationSetupError(f"Immich API request failed ({type(exc).__name__})") from None

    if response.status_code not in expected_status:
        raise IntegrationSetupError(
            f"Immich API {method} {path} returned HTTP {response.status_code}"
        )
    return response


def _response_json(response: requests.Response, context: str) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        raise IntegrationSetupError(f"Immich returned invalid JSON for {context}") from None
    if not isinstance(body, dict):
        raise IntegrationSetupError(f"Immich returned an invalid response for {context}")
    return body


def _login(base_url: str, email: str, password: str) -> str:
    response = _request(
        base_url,
        "POST",
        "/auth/login",
        expected_status=(201,),
        json_body={"email": email, "password": password},
    )
    access_token = _response_json(response, "login").get("accessToken")
    if not isinstance(access_token, str) or not access_token:
        raise IntegrationSetupError("Immich login response did not contain an access token")
    return access_token


def _create_user_api_key(base_url: str, access_token: str, name: str) -> str:
    response = _request(
        base_url,
        "POST",
        "/api-keys",
        token=access_token,
        expected_status=(201,),
        json_body={"name": name, "permissions": USER_KEY_PERMISSIONS},
    )
    body = _response_json(response, "API key creation")
    api_key = body.get("apiKey")
    permissions = api_key.get("permissions") if isinstance(api_key, dict) else None
    if permissions != USER_KEY_PERMISSIONS:
        raise IntegrationSetupError("Immich API key did not retain the requested minimum permissions")

    secret = body.get("secret")
    if not isinstance(secret, str) or not secret:
        raise IntegrationSetupError("Immich API key response did not contain a secret")
    return secret


def _pinned_server_version() -> str:
    version_file = Path(__file__).with_name("immich-version.env")
    match = re.fullmatch(
        r"IMMICH_SERVER_VERSION=(v?\d+\.\d+\.\d+)\n?",
        version_file.read_text(encoding="utf-8"),
    )
    if match is None:
        raise IntegrationSetupError("Pinned Immich version file must contain one stable version")
    return match.group(1).removeprefix("v")


def provision_environment() -> ProvisionedEnvironment:
    base_url = _api_url()
    version_body = _response_json(
        _request(base_url, "GET", "/server/version", expected_status=(200,)),
        "server version",
    )
    server_version = ".".join(
        str(version_body.get(part, "")) for part in ("major", "minor", "patch")
    )
    if server_version != _pinned_server_version():
        raise IntegrationSetupError("Immich server version does not match the pinned test version")

    suffix = secrets.token_hex(6)
    admin_email = f"admin-{suffix}@example.invalid"
    admin_password = secrets.token_urlsafe(32)
    _request(
        base_url,
        "POST",
        "/auth/admin-sign-up",
        expected_status=(201,),
        json_body={
            "email": admin_email,
            "name": "Integration Test Admin",
            "password": admin_password,
        },
    )
    admin_token = _login(base_url, admin_email, admin_password)

    user_ids: dict[str, str] = {}
    api_keys: dict[str, str] = {}
    user_credentials: dict[str, tuple[str, str]] = {}
    for owner, label in (("user_a", "A"), ("user_b", "B")):
        email = f"user-{label.lower()}-{suffix}@example.invalid"
        password = secrets.token_urlsafe(32)
        user_response = _request(
            base_url,
            "POST",
            "/admin/users",
            token=admin_token,
            expected_status=(201,),
            json_body={
                "email": email,
                "name": f"Integration User {label}",
                "password": password,
                "isAdmin": False,
                "notify": False,
                "shouldChangePassword": False,
            },
        )
        user_id = _response_json(user_response, "user creation").get("id")
        if not isinstance(user_id, str) or not user_id:
            raise IntegrationSetupError("Immich user response did not contain a user ID")
        user_ids[owner] = user_id
        user_credentials[owner] = (email, password)

    if len(set(user_ids.values())) != 2:
        raise IntegrationSetupError("Immich did not create two distinct test users")

    for owner, (email, password) in user_credentials.items():
        token = _login(base_url, email, password)
        api_keys[owner] = _create_user_api_key(
            base_url,
            token,
            f"smart-stacker-integration-{owner}",
        )

    if len(set(api_keys.values())) != 2:
        raise IntegrationSetupError("Immich did not create two distinct user API keys")

    asset_ids: dict[str, list[str]] = {"user_a": [], "user_b": []}
    start = datetime.now(timezone.utc) - timedelta(hours=1)
    for fixture in ASSET_FIXTURES:
        created_at = fixture_timestamp(start, fixture.offset_seconds)
        image_bytes = make_asset_image(fixture.image_kind, fixture.variation)
        response = _request(
            base_url,
            "POST",
            "/assets",
            api_key=api_keys[fixture.owner],
            expected_status=(200, 201),
            data={
                "fileCreatedAt": created_at,
                "fileModifiedAt": created_at,
                "filename": f"{fixture.name}.jpg",
                "isFavorite": "false",
            },
            files={
                "assetData": (
                    f"{fixture.name}.jpg",
                    image_bytes,
                    "image/jpeg",
                )
            },
        )
        asset_id = _response_json(response, "asset upload").get("id")
        if not isinstance(asset_id, str) or not asset_id:
            raise IntegrationSetupError("Immich upload response did not contain an asset ID")
        asset_ids[fixture.owner].append(asset_id)

    return ProvisionedEnvironment(
        server_version=server_version,
        user_ids=user_ids,
        api_keys=api_keys,
        asset_ids=asset_ids,
    )


def main() -> None:
    provisioned = provision_environment()
    asset_count = sum(len(ids) for ids in provisioned.asset_ids.values())
    print(
        "Immich integration fixtures provisioned "
        f"(server={provisioned.server_version}, users={len(provisioned.user_ids)}, assets={asset_count})"
    )


if __name__ == "__main__":
    main()
