import json

import pytest

from desk import evaluate

CASES = json.loads(evaluate.CASES.read_text())


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_eval_case(url, case):
    assert evaluate.run_case(url, case) == []
