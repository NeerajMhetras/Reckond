from math import log2

import pytest

from app.benchmarks.offline import RATINGS, compare_baselines, metrics_at_k, split


def test_hand_computed_metrics():
    assert metrics_at_k(["B", "C", "D"], {"A", "B"}, 3) == pytest.approx(
        {"precision": 1/3, "recall": .5, "ndcg": 1/(1+1/log2(3))})
    assert metrics_at_k([1], {1}, 3)["precision"] == 1/3
    assert metrics_at_k([1], set(), 1) == dict(precision=0, recall=None, ndcg=None)
    with pytest.raises(ValueError):
        metrics_at_k([1, 1], {1}, 2)
    with pytest.raises(ValueError):
        metrics_at_k([], {}, 0)


def test_boundary_and_future_mutations():
    train, truth = split("validation", 1)
    assert truth == {3}
    assert all(row[0] < 10 for group in (train.ratings, train.catalog, train.logs) for row in group)
    assert set(item[3] for item in train.catalog) == {"movie", "book", "series", "game"}
    assert not any(row[1] == 8 for row in train.catalog)
    assert split("validation", 1, ratings=RATINGS + ((10, 1, 8, 10), (20, 1, 3, 1))) == (train, truth)
    assert split("validation", 1, ratings=RATINGS + ((19, 1, 3, None),)) == (train, set())
    test, truth = split("test", 2)
    assert truth == {7} and (2, 1) not in {(u, i) for _, u, i, _ in test.ratings}


@pytest.mark.parametrize("uid,ids,scores", [
    (1, [1, 2, 3], [9.2, 1.75, 10]),
    (2, [3, 7, 4], [1, .5126931018514596, .41016503496298207]),
    (3, [3, 4, 7], [1, .5008583924491323, 0]),
])
def test_phase6_goldens(uid, ids, scores):
    report = compare_baselines("validation", uid)
    assert report == compare_baselines("validation", uid)
    assert report["phase6"]["ids"] == ids
    assert report["phase6"]["scores"] == pytest.approx(scores)
    if uid == 1:
        assert report["phase6"] == report["popularity"]
    else:
        assert report["phase6"] != report["popularity"]
