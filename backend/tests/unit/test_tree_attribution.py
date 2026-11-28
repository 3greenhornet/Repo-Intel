"""Saabas tree-path attribution (FIX-UI-10): contributions + base reproduce the model output."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

np = pytest.importorskip("numpy")
ensemble = pytest.importorskip("sklearn.ensemble")

from app.core.analysis.quality_predictor import tree_path_attributions  # noqa: E402


def _data(seed=0, n=300, d=6):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, d))
    y = (X[:, 0] + 0.5 * X[:, 2] > 0).astype(int)
    return X, y


def test_gradient_boosting_attributions_sum_to_log_odds():
    X, y = _data()
    m = ensemble.GradientBoostingClassifier(n_estimators=40, max_depth=3, random_state=0).fit(X, y)
    for row in X[:10]:
        contrib, base, units = tree_path_attributions(m, list(row))
        assert units == "log-odds"
        assert base + sum(contrib) == pytest.approx(m.decision_function([row])[0], abs=1e-9)
    # the informative feature dominates
    contrib, _, _ = tree_path_attributions(m, list(X[0]))
    assert int(np.argmax(np.abs(contrib))) in (0, 2)


def test_random_forest_attributions_sum_to_probability():
    X, y = _data(1)
    m = ensemble.RandomForestClassifier(n_estimators=25, max_depth=4, random_state=0).fit(X, y)
    for row in X[:10]:
        contrib, base, units = tree_path_attributions(m, list(row))
        assert units.startswith("probability")
        assert base + sum(contrib) == pytest.approx(m.predict_proba([row])[0][1], abs=1e-9)


def test_unsupported_model_raises():
    with pytest.raises(TypeError):
        tree_path_attributions(object(), [0.0])
