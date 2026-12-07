from evaluation.load_test import percentile


def test_nearest_rank_percentile_handles_empty_and_small_samples():
    assert percentile([], .99) is None
    assert percentile([0.3, 0.1, 0.2], .99) == 0.3
    assert percentile(list(range(1, 101)), .99) == 99
