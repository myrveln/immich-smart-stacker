import json
from unittest.mock import MagicMock

import pytest

from tests.integration import provision


@pytest.fixture
def fake_server(monkeypatch):
    def request(_base_url, _method, path, **_kwargs):
        response = MagicMock()
        if path == "/server/version":
            response.json.return_value = {"major": 99, "minor": 1, "patch": 2}
        elif path == "/admin/users":
            request.counter += 1
            response.json.return_value = {"id": f"test-user-{request.counter}"}
        return response

    request.counter = 0
    monkeypatch.setattr(provision, "_request", request)
    monkeypatch.setattr(provision, "_expected_server_version", lambda: "99.1.2")
    monkeypatch.setattr(provision, "_login", lambda *args: "test-session-token")
    monkeypatch.setattr(provision, "_create_user_api_key", lambda _url, _token, name, _p: name)
    monkeypatch.setattr(provision, "_upload_asset", lambda _url, _key, name, _image, _at: name)
    monkeypatch.setattr(provision.secrets, "token_hex", lambda _n: "test")
    passwords = iter(("fake-admin-password", "fake-a-password", "fake-b-password", "fake-c-password"))
    monkeypatch.setattr(provision.secrets, "token_urlsafe", lambda _n: next(passwords))


def test_credentials_remain_hidden_by_default(monkeypatch, capsys, fake_server):
    monkeypatch.delenv("IMMICH_TEST_PRINT_CREDENTIALS", raising=False)
    provision.provision_environment()
    output = capsys.readouterr()
    assert "fake-" not in output.out
    assert "fake-" not in output.err


def test_interactive_inspection_prints_only_generated_login_credentials(
    monkeypatch, capsys, fake_server
):
    monkeypatch.setenv("IMMICH_TEST_PRINT_CREDENTIALS", "true")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(provision.sys.stdout, "isatty", lambda: True)

    result = provision.provision_environment()
    output = capsys.readouterr().out

    assert "admin-test@example.invalid / fake-admin-password" in output
    assert "user-a-test@example.invalid / fake-a-password" in output
    assert "user-b-test@example.invalid / fake-b-password" in output
    assert "user-unrelated-test@example.invalid / fake-c-password" in output
    assert "test-session-token" not in output
    assert all(api_key not in output for api_key in result.api_keys.values())


@pytest.mark.parametrize("environment", ["CI", "GITHUB_ACTIONS", "non-interactive"])
def test_inspection_is_rejected_before_server_access(monkeypatch, capsys, environment):
    monkeypatch.setenv("IMMICH_TEST_PRINT_CREDENTIALS", "true")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(provision.sys.stdout, "isatty", lambda: environment != "non-interactive")
    if environment != "non-interactive":
        monkeypatch.setenv(environment, "true")
    request = MagicMock()
    monkeypatch.setattr(provision, "_request", request)

    assert provision.main() == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "failed"
    assert "interactive local terminal" in summary["failure"]
    assert "password" not in json.dumps(summary)
    request.assert_not_called()
