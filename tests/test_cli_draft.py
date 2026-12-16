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
