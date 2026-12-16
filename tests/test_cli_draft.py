from app.entrypoints.draft import draft_summary
from app.schemas.run_config import RunConfig


def test_wait_sources_and_repeated_consent_are_preserved():
    steps = [
        {"stage": "assembly", "allow_local_execution": flag} for flag in (False, True)
    ]
    config = RunConfig.model_validate({"requested_stages": steps})
    summary = draft_summary(config)
    assert summary["requested_stages"] == steps
    assert summary["requires_tty"]
    assert summary["review_waits"]["assembly"] == {"seconds": 300, "source": "default"}
    assert summary["settings"]["assembly"]["explicit"] == []
    config = RunConfig.model_validate(
        {
            "requested_stages": steps,
            "review_policy": {
                "max_blocked_seconds": 0,
                "stages": {"assembly": {"max_blocked_seconds": -1}},
            },
        }
    )
    assert draft_summary(config)["review_waits"]["assembly"] == {
        "seconds": -1,
        "source": "stage",
    }
    config.review_policy.stages.clear()
    assert not draft_summary(config)["requires_tty"]
    assert draft_summary(config)["review_waits"]["assembly"]["source"] == "global"


def test_validation_does_not_echo_unexpected_credentials(tmp_path, capsys):
    import json

    from app.entrypoints.run import main

    manifest = tmp_path / "manifest.yaml"
    config = tmp_path / "config.json"
    args = ["validate", "--manifest", str(manifest), "--run-config", str(config)]
    manifest.write_text('{"session_id":"check","assets":[]}')
    config.write_text('{"requested_stages":[],"api_key":"secret-fixture"}')
    assert main(args) == 1
    message = json.loads(capsys.readouterr().out)["error"]
    assert "api_key" in message and "secret-fixture" not in message
    manifest.write_text("session_id: [secret-fixture\n")
    assert main(args) == 1
    message = json.loads(capsys.readouterr().out)["error"]
    assert "YAML" in message and "secret-fixture" not in message
