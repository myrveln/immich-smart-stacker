import json

from tests.integration.provision import _write_summary


def test_write_summary_reports_versions_counters_and_owner_assertions(monkeypatch, tmp_path):
    summary = {
        "status": "passed",
        "applicationRelease": {
            "tag": "v1.0.0",
            "image": "ghcr.io/myrveln/immich-smart-stacker@sha256:" + "a" * 64,
        },
        "serverVersion": "4.0.1",
        "apiStatus": {"GET /server/version": "passed"},
        "provisioned": {"users": 3, "assets": 7},
        "scenarios": [
            {
                "name": "user_b_timeline_enabled_dry_run",
                "counters": {
                    "inputAssetsTotal": 6,
                    "candidateGroups": 1,
                    "crossUserGroupsDetected": 1,
                    "crossUserLocalTargets": 1,
                    "stacksCreated": 1,
                    "inaccessibleAssets": 0,
                },
            }
        ],
        "ownerLocalStacks": [
            {"owner": "user_b", "stackCount": 1, "assetCount": 2, "ownerLocal": True}
        ],
    }
    json_path = tmp_path / "summary.json"
    markdown_path = tmp_path / "step-summary.md"
    monkeypatch.setenv("IMMICH_TEST_SUMMARY_FILE", str(json_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(markdown_path))

    _write_summary(summary)

    assert json.loads(json_path.read_text(encoding="utf-8")) == summary
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "v1.0.0" in markdown
    assert "4.0.1" in markdown
    assert "| user_b_timeline_enabled_dry_run | 6 | 1 | 1 | 1 | 1 | 0 |" in markdown
    assert "| user_b | 1 | 2 | PASS |" in markdown
