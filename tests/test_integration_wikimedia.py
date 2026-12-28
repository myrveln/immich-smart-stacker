import json
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import MagicMock

import imagehash
import pytest
import requests
from PIL import Image, ImageChops

from tests.integration import provision, wikimedia
from tests.integration.assets import make_asset_image, make_picture_variant


def _response(*, body=None, content=b""):
    response = MagicMock()
    response.__enter__.return_value = response
    response.json.return_value = body
    response.iter_content.return_value = [content]
    return response


def test_download_uses_utc_date_encoded_filename_thumbnail_and_user_agent(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return cls(2030, 1, 2, tzinfo=tz)

    image = make_asset_image("matching")
    responses = [
        _response(body={"parse": {"images": ["A bird & owl.jpg", "ignored.jpg"]}}),
        _response(content=image),
    ]
    get = MagicMock(side_effect=responses)
    monkeypatch.setattr(wikimedia, "datetime", Clock)
    monkeypatch.setattr(wikimedia.requests, "get", get)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")

    picture = wikimedia.download_picture_of_the_day()

    assert picture.date == "2030-01-02"
    assert picture.source_url.endswith("/File:A%20bird%20%26%20owl.jpg")
    api_call, image_call = get.call_args_list
    assert api_call.kwargs["params"]["page"] == "Template:Potd/2030-01-02"
    assert image_call.args[0].endswith("/Special:Redirect/file/A%20bird%20%26%20owl.jpg")
    assert image_call.kwargs["params"] == {"width": 800}
    for call in get.call_args_list:
        assert "https://github.com/example/project" in call.kwargs["headers"]["User-Agent"]
        assert call.kwargs["timeout"] == 30
    assert image_call.kwargs["stream"] is True
    with Image.open(BytesIO(picture.image)) as downloaded:
        assert max(downloaded.size) <= 800


@pytest.mark.parametrize("failure", ["timeout", "http", "json", "missing", "oversize", "image"])
def test_download_failures_are_explicitly_unavailable(monkeypatch, failure):
    api = _response(body={"parse": {"images": ["picture.jpg"]}})
    image = _response(content=b"not an image")
    get = MagicMock(side_effect=[api, image])
    if failure == "timeout":
        get.side_effect = requests.Timeout("not included in summary")
    elif failure == "http":
        image.raise_for_status.side_effect = requests.HTTPError("not included in summary")
    elif failure == "json":
        api.json.side_effect = ValueError("not included in summary")
    elif failure == "missing":
        api.json.return_value = {"parse": {"images": []}}
    elif failure == "oversize":
        monkeypatch.setattr(wikimedia, "MAX_DOWNLOAD_BYTES", 1)
    monkeypatch.setattr(wikimedia.requests, "get", get)

    with pytest.raises(wikimedia.WikimediaUnavailable) as error:
        wikimedia.download_picture_of_the_day()
    assert "not included in summary" not in str(error.value)


def test_picture_variants_are_distinct_similar_and_have_burst_timestamps():
    source = make_asset_image("matching")
    start = datetime(2030, 1, 2, 15, tzinfo=timezone.utc)
    variants = [make_picture_variant(source, start, index) for index in range(4)]
    assert len(set(variants)) == 4
    with Image.open(BytesIO(variants[0])) as first:
        first_hash = imagehash.phash(first)
        for index, variant in enumerate(variants):
            with Image.open(BytesIO(variant)) as image:
                assert first_hash - imagehash.phash(image) <= 8
                assert image.getexif()[36867] == "2030:01:02 15:00:00"
                assert image.getexif()[37521] == f"{index * 250000:06d}"
                if index:
                    assert ImageChops.difference(first, image).getbbox() is not None


@pytest.fixture
def optional_environment(monkeypatch, tmp_path):
    environment = provision.ProvisionedEnvironment(
        server_version="server-version",
        user_ids={"user_a": "a", "user_b": "b"},
        session_tokens={},
        api_keys={"user_a": "test-key-a", "user_b": "test-key-b"},
        asset_ids={"user_a": {}, "user_b": {}},
    )
    monkeypatch.setenv("IMMICH_TEST_WIKIMEDIA", "true")
    destination = tmp_path / "summary.json"
    monkeypatch.setenv("IMMICH_TEST_SUMMARY_FILE", str(destination))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setattr(provision, "provision_environment", lambda: environment)
    monkeypatch.setattr(provision, "_exercise_partner_stacking", lambda *args: None)
    monkeypatch.setattr(
        provision, "_upload_asset", lambda base, key, name, image, timestamp: name
    )
    monkeypatch.setattr(provision, "_get_stacks", lambda *args: [])
    monkeypatch.setattr(provision, "_verify_owner_local_stack", lambda *args, **kwargs: ("stack", 1))
    monkeypatch.setattr(
        provision,
        "download_picture_of_the_day",
        lambda: wikimedia.PictureOfTheDay(
            "2030-01-02", "https://commons.wikimedia.org/wiki/File:example.jpg",
            make_asset_image("matching"),
        ),
    )
    return destination


def test_download_failure_skips_only_optional_check(monkeypatch, optional_environment):
    def unavailable():
        raise wikimedia.WikimediaUnavailable("Wikimedia download failed (Timeout)")

    monkeypatch.setattr(provision, "download_picture_of_the_day", unavailable)
    assert provision.main() == 0
    summary = json.loads(optional_environment.read_text())
    assert summary["status"] == "passed"
    assert summary["wikimedia"]["status"] == "skipped"
    markdown = optional_environment.with_name("summary.md").read_text()
    assert "**SKIPPED**" in markdown
    assert "Not tested: Wikimedia download failed (Timeout)" in markdown


def test_optional_comparison_failure_is_not_skipped(monkeypatch, optional_environment):
    def failed(*args, **kwargs):
        raise provision.IntegrationSetupError("Wikimedia comparison failed")

    monkeypatch.setattr(provision, "_run_stacker", failed)
    assert provision.main() == 1
    summary = json.loads(optional_environment.read_text())
    assert summary["status"] == "failed"
    assert summary["wikimedia"]["status"] == "failed"
    assert summary["failure"] == "Wikimedia comparison failed"


def test_optional_comparison_runs_isolated_dry_run_and_stack(monkeypatch, optional_environment):
    run = MagicMock(return_value={
        "inputAssetsTotal": 11,
        "assetsAfterTimeFilter": 4,
        "temporalClusters": 1,
        "candidateGroups": 1,
        "disjointTargets": 1,
        "stacksCreated": 1,
        "crossUserGroupsDetected": 1,
        "crossUserLocalTargets": 1,
        "inaccessibleAssets": 0,
    })
    monkeypatch.setattr(provision, "_run_stacker", run)
    assert provision.main() == 0
    summary = json.loads(optional_environment.read_text())
    assert summary["wikimedia"]["status"] == "passed"
    assert summary["provisioned"]["assets"] == 4
    assert [call.kwargs["dry_run"] for call in run.call_args_list] == [True, False]
    assert run.call_args_list[0].kwargs["since"] == run.call_args_list[1].kwargs["since"]
    assert len(summary["scenarios"]) == 2
    assert summary["ownerLocalStacks"][0]["assetCount"] == 2


def test_disabled_optional_check_does_not_download(monkeypatch):
    monkeypatch.delenv("IMMICH_TEST_WIKIMEDIA", raising=False)
    download = MagicMock(side_effect=AssertionError("Must not download"))
    monkeypatch.setattr(provision, "download_picture_of_the_day", download)
    summary = {"wikimedia": {"status": "not_run"}}
    environment = provision.ProvisionedEnvironment("", {}, {}, {}, {})
    provision._exercise_wikimedia(environment, summary)
    assert summary["wikimedia"]["status"] == "skipped"
    download.assert_not_called()
