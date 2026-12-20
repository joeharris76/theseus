    assert [item["state"] for item in harness.github.review_statuses(harness.review(63).plan["head_sha"])] == [
        "failure"
    ]
        [
            {
                "decision": "SHIP",
                "summary": "D1 is gone.",
                "files_examined": ["tools/moved.py"],
                "priors": {"D1": {"status": "fixed", "evidence": "tools/moved.py:2 compares by equality."}},
            }
        ]