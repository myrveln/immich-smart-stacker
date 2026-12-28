import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from tests.integration.assets import (
    ASSET_FIXTURES,
    fixture_timestamp,
    make_asset_image,
    make_picture_variant,
)
from tests.integration.wikimedia import WikimediaUnavailable, download_picture_of_the_day


DEFAULT_API_URL = "http://127.0.0.1:2283/api"
STACKER_KEY_PERMISSIONS = sorted(
    (
        "asset.upload",
        "asset.read",
        "asset.view",
        "user.read",
        "partner.read",
        "stack.read",
        "stack.create",
        "asset.update",
    )
)
UPLOAD_KEY_PERMISSIONS = ["asset.upload"]
SUMMARY_FIELDS = (
    "inputAssetsTotal",
    "assetsAfterUserFilter",
    "assetsAfterTimeFilter",
    "temporalClusters",
    "candidateGroups",
    "disjointTargets",
    "stacksCreated",
    "crossUserGroupsDetected",
    "crossUserLocalTargets",
    "inaccessibleAssets",
)


class IntegrationSetupError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProvisionedEnvironment:
    server_version: str
    user_ids: dict[str, str]
    session_tokens: dict[str, str]
    api_keys: dict[str, str]
    asset_ids: dict[str, dict[str, str]]


def _api_url() -> str:
    value = os.getenv("IMMICH_TEST_API_URL", DEFAULT_API_URL).rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise IntegrationSetupError("IMMICH_TEST_API_URL must target a local loopback HTTP server")
    if not parsed.path.endswith("/api"):
        raise IntegrationSetupError("IMMICH_TEST_API_URL must include the /api path")
    return value


def _safe_endpoint(path: str) -> str:
    endpoint = path.split("?", 1)[0]
    if endpoint.startswith("/partners/"):
        return "/partners/{id}"
    if endpoint.startswith("/stacks/"):
        return "/stacks/{id}"
    return endpoint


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
        raise IntegrationSetupError(
            f"Immich API {method} {_safe_endpoint(path)} failed ({type(exc).__name__})"
        ) from None

    if response.status_code not in expected_status:
        raise IntegrationSetupError(
            f"Immich API {method} {_safe_endpoint(path)} returned HTTP "
            f"{response.status_code}; expected {expected_status}"
        )
    return response


def _response_body(response: requests.Response, context: str) -> Any:
    try:
        return response.json()
    except ValueError:
        raise IntegrationSetupError(f"Immich returned invalid JSON for {context}") from None


def _response_json(response: requests.Response, context: str) -> dict[str, Any]:
    body = _response_body(response, context)
    if not isinstance(body, dict):
        raise IntegrationSetupError(f"Immich returned an invalid response for {context}")
    return body


def _response_list(response: requests.Response, context: str) -> list[dict[str, Any]]:
    body = _response_body(response, context)
    if not isinstance(body, list) or any(not isinstance(item, dict) for item in body):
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


def _create_user_api_key(
    base_url: str,
    access_token: str,
    name: str,
    permissions: list[str],
) -> str:
    response = _request(
        base_url,
        "POST",
        "/api-keys",
        token=access_token,
        expected_status=(201,),
        json_body={"name": name, "permissions": permissions},
    )
    body = _response_json(response, "API key creation")
    api_key = body.get("apiKey")
    granted_permissions = api_key.get("permissions") if isinstance(api_key, dict) else None
    if (
        not isinstance(granted_permissions, list)
        or any(not isinstance(permission, str) for permission in granted_permissions)
        or set(granted_permissions) != set(permissions)
        or len(granted_permissions) != len(permissions)
    ):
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


def _expected_server_version() -> str:
    expected = os.getenv("IMMICH_EXPECTED_SERVER_VERSION")
    if expected is None:
        return _pinned_server_version()
    if re.fullmatch(r"v?\d+\.\d+\.\d+", expected) is None:
        raise IntegrationSetupError("Expected Immich version must be a stable semantic version")
    return expected.removeprefix("v")


def _upload_asset(base_url: str, api_key: str, name: str, image: bytes, created_at: str) -> str:
    response = _request(
        base_url,
        "POST",
        "/assets",
        api_key=api_key,
        expected_status=(200, 201),
        data={
            "fileCreatedAt": created_at,
            "fileModifiedAt": created_at,
            "filename": f"{name}.jpg",
            "isFavorite": "false",
        },
        files={"assetData": (f"{name}.jpg", image, "image/jpeg")},
    )
    asset_id = _response_json(response, "asset upload").get("id")
    if not isinstance(asset_id, str) or not asset_id:
        raise IntegrationSetupError("Immich upload response did not contain an asset ID")
    return asset_id


def _local_credentials_enabled() -> bool:
    if os.getenv("IMMICH_TEST_PRINT_CREDENTIALS") != "true":
        return False
    if os.getenv("CI") or os.getenv("GITHUB_ACTIONS") or not sys.stdout.isatty():
        raise IntegrationSetupError(
            "Printing test credentials requires an interactive local terminal and is disabled in CI"
        )
    return True


def provision_environment() -> ProvisionedEnvironment:
    show_credentials = _local_credentials_enabled()
    base_url = _api_url()
    version_body = _response_json(
        _request(base_url, "GET", "/server/version", expected_status=(200,)),
        "server version",
    )
    server_version = ".".join(
        str(version_body.get(part, "")) for part in ("major", "minor", "patch")
    )
    if server_version != _expected_server_version():
        raise IntegrationSetupError("Immich server version does not match the expected test version")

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
    session_tokens: dict[str, str] = {}
    user_credentials: dict[str, tuple[str, str]] = {}
    for owner, label in (
        ("user_a", "A"),
        ("user_b", "B"),
        ("user_unrelated", "Unrelated"),
    ):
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

    if len(set(user_ids.values())) != 3:
        raise IntegrationSetupError("Immich did not create three distinct test users")

    for owner, (email, password) in user_credentials.items():
        token = _login(base_url, email, password)
        session_tokens[owner] = token
        api_keys[owner] = _create_user_api_key(
            base_url,
            token,
            f"smart-stacker-integration-{owner}",
            STACKER_KEY_PERMISSIONS if owner != "user_unrelated" else UPLOAD_KEY_PERMISSIONS,
        )

    if len(set(api_keys.values())) != 3:
        raise IntegrationSetupError("Immich did not create three distinct user API keys")

    if show_credentials:
        print("\nDisposable Immich login credentials (do not share or record):")
        credentials = {"admin": (admin_email, admin_password)} | user_credentials
        for role, (email, password) in credentials.items():
            print(f"  {role}: {email} / {password}")
        print()

    asset_ids: dict[str, dict[str, str]] = {
        "user_a": {},
        "user_b": {},
        "user_unrelated": {},
    }
    start = datetime.now(timezone.utc) - timedelta(hours=1)
    for fixture in ASSET_FIXTURES:
        created_at = fixture_timestamp(start, fixture.offset_seconds)
        image_bytes = make_asset_image(fixture.image_kind, fixture.variation)
        asset_ids[fixture.owner][fixture.name] = _upload_asset(
            base_url,
            api_keys[fixture.owner],
            fixture.name,
            image_bytes,
            created_at,
        )

    return ProvisionedEnvironment(
        server_version=server_version,
        user_ids=user_ids,
        session_tokens=session_tokens,
        api_keys=api_keys,
        asset_ids=asset_ids,
    )


def _create_partner(
    base_url: str,
    provisioned: ProvisionedEnvironment,
    sharer: str,
    recipient: str,
) -> None:
    _request(
        base_url,
        "POST",
        "/partners",
        token=provisioned.session_tokens[sharer],
        expected_status=(201,),
        json_body={"sharedWithId": provisioned.user_ids[recipient]},
    )


def _set_incoming_partner_timeline(
    base_url: str,
    provisioned: ProvisionedEnvironment,
    recipient: str,
    sharer: str,
    enabled: bool,
) -> None:
    partners = _response_list(
        _request(
            base_url,
            "GET",
            "/partners?direction=shared-with",
            token=provisioned.session_tokens[recipient],
            expected_status=(200,),
        ),
        "incoming partners",
    )
    partner_id = provisioned.user_ids[sharer]
    if sum(partner.get("id") == partner_id for partner in partners) != 1:
        raise IntegrationSetupError("Incoming partner relationship was not returned as expected")

    updated = _response_json(
        _request(
            base_url,
            "PUT",
            f"/partners/{partner_id}",
            token=provisioned.session_tokens[recipient],
            expected_status=(200,),
            json_body={"inTimeline": enabled},
        ),
        "partner timeline update",
    )
    if updated.get("inTimeline") is not enabled:
        raise IntegrationSetupError("Immich did not retain the requested partner timeline setting")


def _run_stacker(
    base_url: str,
    api_key: str,
    scenario: str,
    *,
    dry_run: bool,
    since: str | None = None,
) -> dict[str, int]:
    host_environment = {
        name: os.environ[name]
        for name in (
            "PATH",
            "HOME",
            "TMPDIR",
            "LANG",
            "LC_ALL",
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "XDG_RUNTIME_DIR",
        )
        if name in os.environ
    }
    app_environment = {
        "IMMICH_API_URL": base_url,
        "IMMICH_API_KEY": api_key,
        "ALL_USERS": "true",
        "CROSS_USER_SHARED": "true",
        "TEMPORAL_WINDOW": "2",
        "HASH_THRESHOLD": "8",
        "OUTPUT_JSON": "true",
        "DRY_RUN": "true" if dry_run else "false",
    }
    arguments = [
        "--all-users",
        "--cross-user-shared",
        "--temporal-window",
        "2",
        "--hash-threshold",
        "8",
        "--output-json",
    ]
    if since is None:
        app_environment["LAST_N_DAYS"] = "1"
        arguments.extend(["--last-n-days", "1"])
    else:
        app_environment["SINCE"] = since
        arguments.extend(["--since", since])
    if dry_run:
        arguments.append("--dry-run")

    try:
        with tempfile.TemporaryDirectory(prefix="immich-stacker-state-") as temp_dir:
            app_image = os.getenv("IMMICH_TEST_APP_IMAGE")
            if app_image:
                docker_network = os.getenv("IMMICH_TEST_DOCKER_NETWORK")
                if not docker_network:
                    raise IntegrationSetupError(
                        "IMMICH_TEST_DOCKER_NETWORK is required for published-image runs"
                    )
                app_environment["IMMICH_API_URL"] = os.getenv(
                    "IMMICH_TEST_APP_API_URL",
                    base_url,
                )
                app_environment["SMART_STACKER_STATE_FILE"] = (
                    "/tmp/immich-smart-stacker-state.json"
                )
                env_file = Path(temp_dir) / "app.env"
                env_file.write_text(
                    "".join(f"{key}={value}\n" for key, value in app_environment.items()),
                    encoding="utf-8",
                )
                env_file.chmod(0o600)
                command = [
                    "docker",
                    "run",
                    "--rm",
                    "--pull=never",
                    "--network",
                    docker_network,
                    "--env-file",
                    str(env_file),
                    app_image,
                    *arguments,
                ]
                process_environment = host_environment
                working_directory = None
            else:
                app_environment["SMART_STACKER_STATE_FILE"] = str(
                    Path(temp_dir) / "state.json"
                )
                process_environment = host_environment | app_environment
                command = [
                    sys.executable,
                    "-m",
                    "immich_smart_stacker",
                    *arguments,
                ]
                working_directory = Path(__file__).resolve().parents[2]
            completed = subprocess.run(
                command,
                cwd=working_directory,
                env=process_environment,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
    except subprocess.TimeoutExpired:
        raise IntegrationSetupError(f"Smart Stacker {scenario} run timed out") from None
    except FileNotFoundError:
        raise IntegrationSetupError(f"Required executable unavailable for {scenario}") from None

    if completed.returncode != 0:
        raise IntegrationSetupError(
            f"Smart Stacker {scenario} run failed (exit={completed.returncode})"
        )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise IntegrationSetupError(f"Smart Stacker {scenario} returned invalid JSON") from None
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        raise IntegrationSetupError(f"Smart Stacker {scenario} did not complete successfully")

    raw_summary = payload.get("summary")
    if not isinstance(raw_summary, dict):
        raise IntegrationSetupError(f"Smart Stacker {scenario} omitted its summary")
    counters = {field: raw_summary.get(field) for field in SUMMARY_FIELDS}
    if any(type(value) is not int for value in counters.values()):
        raise IntegrationSetupError(f"Smart Stacker {scenario} returned invalid counters")
    return counters


def _assert_counters(
    scenario: str,
    counters: dict[str, int],
    expected: dict[str, int],
) -> None:
    for name, value in expected.items():
        if counters.get(name) != value:
            raise IntegrationSetupError(
                f"{scenario}: expected {name}={value}, received {counters.get(name)}"
            )


def _get_stacks(base_url: str, api_key: str) -> list[dict[str, Any]]:
    return _response_list(
        _request(
            base_url,
            "GET",
            "/stacks",
            api_key=api_key,
            expected_status=(200,),
        ),
        "stack listing",
    )


def _stack_asset_ids(stack: dict[str, Any]) -> set[str]:
    assets = stack.get("assets")
    if not isinstance(assets, list):
        raise IntegrationSetupError("Immich stack response omitted its assets")
    asset_ids = {asset.get("id") for asset in assets if isinstance(asset, dict)}
    if len(asset_ids) != len(assets) or any(not isinstance(asset_id, str) for asset_id in asset_ids):
        raise IntegrationSetupError("Immich stack response contained invalid asset data")
    return asset_ids


def _verify_owner_local_stack(
    base_url: str,
    provisioned: ProvisionedEnvironment,
    owner: str,
    *,
    fixture_prefix: str = "match-",
) -> tuple[str, int]:
    owner_asset_ids = set(provisioned.asset_ids[owner].values())
    target_asset_ids = {
        asset_id
        for fixture_name, asset_id in provisioned.asset_ids[owner].items()
        if fixture_name.startswith(fixture_prefix)
    }
    if len(target_asset_ids) != 2:
        raise IntegrationSetupError("Expected exactly two matching assets for the stack owner")

    stacks = _get_stacks(base_url, provisioned.api_keys[owner])
    target_stacks = []
    for stack in stacks:
        asset_ids = _stack_asset_ids(stack)
        if asset_ids.intersection(target_asset_ids):
            target_stacks.append((stack, asset_ids))
        if not asset_ids.issubset(owner_asset_ids):
            raise IntegrationSetupError("A stack contained assets not owned by its authenticated user")

    if len(target_stacks) != 1 or target_stacks[0][1] != target_asset_ids:
        raise IntegrationSetupError("Immich did not create exactly one owner-local matching stack")
    stack_id = target_stacks[0][0].get("id")
    if not isinstance(stack_id, str) or not stack_id:
        raise IntegrationSetupError("Immich stack response did not contain a stack ID")
    return stack_id, len(stacks)


def _delete_stack(
    base_url: str,
    provisioned: ProvisionedEnvironment,
    owner: str,
    stack_id: str,
) -> None:
    _request(
        base_url,
        "DELETE",
        f"/stacks/{stack_id}",
        token=provisioned.session_tokens[owner],
        expected_status=(204,),
    )
    if _get_stacks(base_url, provisioned.api_keys[owner]):
        raise IntegrationSetupError("Disposable stack cleanup did not remove the temporary stack")


def _run_scenario(
    base_url: str,
    provisioned: ProvisionedEnvironment,
    results: list[dict[str, Any]],
    owner: str,
    name: str,
    *,
    dry_run: bool,
    expected: dict[str, int],
) -> dict[str, int]:
    counters = _run_stacker(
        base_url,
        provisioned.api_keys[owner],
        name,
        dry_run=dry_run,
    )
    _assert_counters(name, counters, expected)
    results.append({"name": name, "counters": counters})
    return counters


def _exercise_partner_stacking(
    provisioned: ProvisionedEnvironment,
    results: list[dict[str, Any]],
    stack_checks: list[dict[str, Any]],
) -> None:
    base_url = _api_url()
    _create_partner(base_url, provisioned, "user_a", "user_b")
    _set_incoming_partner_timeline(
        base_url,
        provisioned,
        recipient="user_b",
        sharer="user_a",
        enabled=False,
    )

    _run_scenario(
        base_url,
        provisioned,
        results,
        "user_b",
        "user_b_timeline_disabled_dry_run",
        dry_run=True,
        expected={
            "inputAssetsTotal": 3,
            "assetsAfterUserFilter": 3,
            "assetsAfterTimeFilter": 3,
            "temporalClusters": 1,
            "candidateGroups": 1,
            "disjointTargets": 1,
            "stacksCreated": 0,
            "crossUserGroupsDetected": 0,
            "crossUserLocalTargets": 0,
            "inaccessibleAssets": 0,
        },
    )

    _set_incoming_partner_timeline(
        base_url,
        provisioned,
        recipient="user_b",
        sharer="user_a",
        enabled=True,
    )
    expected_mixed_group = {
        "inputAssetsTotal": 6,
        "assetsAfterUserFilter": 6,
        "assetsAfterTimeFilter": 6,
        "temporalClusters": 1,
        "candidateGroups": 1,
        "disjointTargets": 1,
        "stacksCreated": 1,
        "crossUserGroupsDetected": 1,
        "crossUserLocalTargets": 1,
        "inaccessibleAssets": 0,
    }
    _run_scenario(
        base_url,
        provisioned,
        results,
        "user_b",
        "user_b_timeline_enabled_dry_run",
        dry_run=True,
        expected=expected_mixed_group,
    )
    _run_scenario(
        base_url,
        provisioned,
        results,
        "user_b",
        "user_b_real_stack_run",
        dry_run=False,
        expected=expected_mixed_group,
    )

    stack_id, stack_count = _verify_owner_local_stack(base_url, provisioned, "user_b")
    stack_checks.append(
        {"owner": "user_b", "stackCount": stack_count, "assetCount": 2, "ownerLocal": True}
    )
    _delete_stack(base_url, provisioned, "user_b", stack_id)

    _create_partner(base_url, provisioned, "user_b", "user_a")
    _set_incoming_partner_timeline(
        base_url,
        provisioned,
        recipient="user_a",
        sharer="user_b",
        enabled=True,
    )
    _run_scenario(
        base_url,
        provisioned,
        results,
        "user_a",
        "user_a_timeline_enabled_dry_run",
        dry_run=True,
        expected=expected_mixed_group,
    )
    _run_scenario(
        base_url,
        provisioned,
        results,
        "user_a",
        "user_a_real_stack_run",
        dry_run=False,
        expected=expected_mixed_group,
    )

    _, stack_count = _verify_owner_local_stack(base_url, provisioned, "user_a")
    stack_checks.append(
        {"owner": "user_a", "stackCount": stack_count, "assetCount": 2, "ownerLocal": True}
    )


def _exercise_wikimedia(
    provisioned: ProvisionedEnvironment,
    summary: dict[str, Any],
) -> None:
    result = summary["wikimedia"]
    if os.getenv("IMMICH_TEST_WIKIMEDIA") != "true":
        result.update(status="skipped", reason="Optional Wikimedia check is not enabled")
        return
    try:
        picture = download_picture_of_the_day()
    except WikimediaUnavailable as exc:
        result.update(status="skipped", reason=str(exc))
        return

    result.update(
        status="running",
        date=picture.date,
        source=picture.source_url,
        transformation="JPEG re-encoding, 0-3% brightness adjustment, distinct EXIF timestamps",
    )
    base_url = _api_url()
    start = datetime.now(timezone.utc) - timedelta(minutes=10)
    for variation, owner in enumerate(("user_a", "user_a", "user_b", "user_b")):
        name = f"wikimedia-{variation}"
        asset_id = _upload_asset(
            base_url,
            provisioned.api_keys[owner],
            name,
            make_picture_variant(picture.image, start, variation),
            fixture_timestamp(start, variation * 0.25),
        )
        provisioned.asset_ids[owner][name] = asset_id
    for owner in ("user_a", "user_b"):
        uploaded_ids = {
            asset_id
            for name, asset_id in provisioned.asset_ids[owner].items()
            if name.startswith("wikimedia-")
        }
        if len(uploaded_ids) != 2:
            raise IntegrationSetupError("Immich deduplicated the Wikimedia comparison fixtures")

    expected = {
        "assetsAfterTimeFilter": 4,
        "temporalClusters": 1,
        "candidateGroups": 1,
        "disjointTargets": 1,
        "stacksCreated": 1,
        "crossUserGroupsDetected": 1,
        "crossUserLocalTargets": 1,
        "inaccessibleAssets": 0,
    }
    for dry_run, name in (
        (True, "wikimedia_dry_run"),
        (False, "wikimedia_real_stack_run"),
    ):
        counters = _run_stacker(
            base_url,
            provisioned.api_keys["user_b"],
            name,
            dry_run=dry_run,
            since=fixture_timestamp(start, -1),
        )
        _assert_counters(name, counters, expected)
        summary["scenarios"].append({"name": name, "counters": counters})
        if dry_run and _get_stacks(base_url, provisioned.api_keys["user_b"]):
            raise IntegrationSetupError("Wikimedia dry-run unexpectedly created a stack")

    _, stack_count = _verify_owner_local_stack(
        base_url, provisioned, "user_b", fixture_prefix="wikimedia-"
    )
    summary["ownerLocalStacks"].append(
        {"owner": "user_b", "stackCount": stack_count, "assetCount": 2, "ownerLocal": True}
    )
    result["status"] = "passed"


def _passed_api_status(
    provisioned: ProvisionedEnvironment,
    scenarios: list[dict[str, Any]],
    stack_checks: list[dict[str, Any]],
) -> dict[str, str]:
    asset_count = sum(len(assets) for assets in provisioned.asset_ids.values())
    return {
        "GET /server/version": "passed",
        "admin and test-user authentication": "passed",
        "POST /admin/users and POST /api-keys": "passed",
        f"POST /assets ({asset_count} uploads)": "passed",
        "POST/GET/PUT /partners": "passed",
        f"POST /search/metadata and thumbnail reads ({len(scenarios)} runs)": "passed",
        f"GET/POST/DELETE /stacks ({len(stack_checks)} owner checks)": "passed",
    }


def _markdown_cell(value: Any) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|").replace("`", "\\`")


def _summary_markdown(summary: dict[str, Any]) -> str:
    application = summary.get("applicationRelease", {})
    api_status = summary.get("apiStatus", {})
    lines = [
        "## Immich compatibility summary",
        "",
        "| Check | Result |",
        "| --- | --- |",
        f"| Application release | `{_markdown_cell(application.get('tag', 'unknown'))}` |",
        f"| Application image | `{_markdown_cell(application.get('image', 'unknown'))}` |",
        f"| Immich server | `{_markdown_cell(summary.get('serverVersion', 'unknown'))}` |",
        f"| Overall result | **{_markdown_cell(summary.get('status', 'unknown')).upper()}** |",
        "",
        "### Endpoint/API status",
        "",
        "| Endpoint or operation | Result |",
        "| --- | --- |",
    ]
    if api_status:
        lines.extend(
            f"| `{_markdown_cell(endpoint)}` | {_markdown_cell(status)} |"
            for endpoint, status in api_status.items()
        )
    else:
        lines.append("| API checks | Not completed |")

    wikimedia = summary.get("wikimedia")
    if wikimedia:
        lines.extend(
            [
                "",
                "### Wikimedia Picture of the Day",
                "",
                f"Result: **{_markdown_cell(wikimedia['status']).upper()}**",
            ]
        )
        if wikimedia.get("source"):
            lines.extend(
                [
                    "",
                    f"UTC date: {_markdown_cell(wikimedia['date'])}",
                    "",
                    f"Source and licensing: [Wikimedia Commons file page]({wikimedia['source']})",
                    "",
                    f"Variants: {_markdown_cell(wikimedia['transformation'])}",
                ]
            )
        if wikimedia.get("reason"):
            lines.extend(["", f"Not tested: {_markdown_cell(wikimedia['reason'])}"])

    scenarios = summary.get("scenarios", [])
    if scenarios:
        lines.extend(
            [
                "",
                "### Candidate and stack counters",
                "",
                "| Scenario | Assets | Candidates | Mixed-owner groups | Owner-local targets | Stacks created | Inaccessible |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for scenario in scenarios:
            counters = scenario["counters"]
            lines.append(
                "| "
                + " | ".join(
                    _markdown_cell(value)
                    for value in (
                        scenario["name"],
                        counters["inputAssetsTotal"],
                        counters["candidateGroups"],
                        counters["crossUserGroupsDetected"],
                        counters["crossUserLocalTargets"],
                        counters["stacksCreated"],
                        counters["inaccessibleAssets"],
                    )
                )
                + " |"
            )

    owner_stacks = summary.get("ownerLocalStacks", [])
    if owner_stacks:
        lines.extend(
            [
                "",
                "### Owner-local stack assertions",
                "",
                "| Test user | Stack count | Assets in stack | Result |",
                "| --- | ---: | ---: | --- |",
            ]
        )
        for stack in owner_stacks:
            lines.append(
                f"| {_markdown_cell(stack['owner'])} | {stack['stackCount']} | "
                f"{stack['assetCount']} | "
                f"{'PASS' if stack.get('ownerLocal') is True else 'FAIL'} |"
            )

    failure = summary.get("failure")
    if failure:
        lines.extend(["", f"Failure: {_markdown_cell(failure)}"])
    return "\n".join(lines) + "\n"


def _write_summary(summary: dict[str, Any]) -> None:
    destination = os.getenv("IMMICH_TEST_SUMMARY_FILE")
    if destination:
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    step_summary = os.getenv("GITHUB_STEP_SUMMARY")
    if step_summary:
        with Path(step_summary).open("a", encoding="utf-8") as summary_file:
            summary_file.write(_summary_markdown(summary))


def main() -> int:
    summary: dict[str, Any] = {
        "status": "running",
        "applicationRelease": {
            "tag": os.getenv("IMMICH_TEST_APP_VERSION", "PR candidate"),
            "image": os.getenv("IMMICH_TEST_APP_IMAGE", "local checkout"),
        },
        "serverVersion": None,
        "apiStatus": {},
        "provisioned": {},
        "scenarios": [],
        "ownerLocalStacks": [],
        "wikimedia": {"status": "not_run"},
    }
    try:
        provisioned = provision_environment()
        asset_count = sum(len(assets) for assets in provisioned.asset_ids.values())
        summary["serverVersion"] = provisioned.server_version
        summary["provisioned"] = {"users": len(provisioned.user_ids), "assets": asset_count}
        _exercise_partner_stacking(
            provisioned,
            summary["scenarios"],
            summary["ownerLocalStacks"],
        )
        _exercise_wikimedia(provisioned, summary)
        summary["provisioned"]["assets"] = sum(
            len(assets) for assets in provisioned.asset_ids.values()
        )
        summary["apiStatus"] = _passed_api_status(
            provisioned,
            summary["scenarios"],
            summary["ownerLocalStacks"],
        )
    except IntegrationSetupError as exc:
        if summary["wikimedia"]["status"] == "running":
            summary["wikimedia"]["status"] = "failed"
        summary["status"] = "failed"
        summary["failure"] = str(exc)
        _write_summary(summary)
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 1

    summary["status"] = "passed"
    _write_summary(summary)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
