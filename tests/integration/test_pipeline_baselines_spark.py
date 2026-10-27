"""baselines.compute on a local Spark session (compute only; no file writes)."""

import os
import sys
from collections.abc import Iterator
from typing import Any

import pytest

from pipelines.baselines import compute
from pipelines.common import spark

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def session() -> Iterator[Any]:
    os.environ.setdefault("PYSPARK_PYTHON", sys.executable)
    s = spark("test-baselines")
    yield s
    s.stop()


def test_median_mad_p95_are_exact(session: Any) -> None:
    values = [10.0, 11.0, 12.0, 13.0, 100.0]  # one outlier: median/MAD ignore it
    rows = [("checkout", "p95_ms", v) for v in values] + [("cart", "rps", 2.0)] * 4
    df = session.createDataFrame(rows, "service string, metric string, value double")
    out = {(r.service, r.metric): r.asDict() for r in compute(df).collect()}
    p95 = out[("checkout", "p95_ms")]
    assert p95["median"] == 12.0
    assert p95["mad"] == 1.0  # |devs| = 2,1,0,1,88 -> median 1
    assert p95["n"] == 5
    assert p95["p95"] > 13.0
    flat = out[("cart", "rps")]
    assert (flat["median"], flat["mad"], flat["n"]) == (2.0, 0.0, 4)
