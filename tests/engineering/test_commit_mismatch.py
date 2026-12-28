from gtaf_factory.orchestrator.engineer.run import commit_mismatch


def test_first_iteration_must_commit_exactly_the_checked_files() -> None:
    assert not commit_mismatch(
        iteration=1, truncated=False, committed={"a", "b"}, checked={"a", "b"}, files_changed=2
    )
    assert commit_mismatch(
        iteration=1, truncated=False, committed={"a"}, checked={"a", "b"}, files_changed=1
    )


def test_a_file_put_back_to_its_base_state_is_not_a_mismatch() -> None:
    # Iteration 2 moved the change from event-details-layout.jsx to layout.jsx: the first file
    # is in the change set (it changed since iteration 1) but has no diff against the base now.
    assert not commit_mismatch(
        iteration=2,
        truncated=False,
        committed={"button.jsx", "layout.jsx", "test.js"},
        checked={"button.jsx", "layout.jsx", "test.js", "event-details-layout.jsx"},
        files_changed=4,
    )


def test_a_commit_with_a_different_file_count_is_a_mismatch() -> None:
    assert commit_mismatch(
        iteration=2, truncated=False, committed={"a"}, checked={"a", "b"}, files_changed=1
    )
    assert commit_mismatch(
        iteration=2, truncated=True, committed={"a"}, checked={"a"}, files_changed=1
    )
