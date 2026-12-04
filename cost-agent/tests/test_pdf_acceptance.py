"""PDF 인수 채점: 텍스트판은 엑셀과 같게 채점된다 (스캔판은 받지 않는다)."""
import importlib.util

import pytest

from tests.conftest import BUILDERS, ROOT

_spec = importlib.util.spec_from_file_location("score_detailed_samples", ROOT / "scripts" / "score_detailed_samples.py")
_m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_m)
score = _m.score


@pytest.mark.parametrize("name", list(BUILDERS))
def test_text_pdf_scores_like_xlsx(name, pdf_samples, detailed, service):
    r = score(pdf_samples[name]["text"], detailed[name][1], service)
    assert r["errors"] == [], r["errors"]
    assert r["run_ratio"] == pytest.approx(1.0, abs=0.01)
    assert r["acq"][0] == pytest.approx(r["acq"][1], rel=0.01, abs=1)

