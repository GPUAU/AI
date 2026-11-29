"""승인 보고서 문장 자동 윤문: 가림 → LLM 1회 → 코드 검사 → 되돌림 (실패하면 템플릿 문장 그대로)."""
import json
import re

from app.agent import polish as P
from app.agent import verify as V
from app.agent.report_html import build_report_html, report_sentences
from tests.test_verify import done_session

SENT = "원가 $1.90에 제안가 $4.00이면 이익률 53%를 확보합니다(손익분기 가동률 33%, 가정 70%)."


def test_mask_hides_numbers_names_and_restores_exactly():
    masked, vals = P.mask("H200 504장 서비스, 청구서 bill_a.xlsx의 '합계금액(원)' 열과 " + SENT)
    assert not re.search(r"\d", P.TOKEN.sub("", masked))
    assert "H200" not in masked and "bill_a.xlsx" not in masked and "합계금액" not in masked
    assert P.restore(masked, vals) == "H200 504장 서비스, 청구서 bill_a.xlsx의 '합계금액(원)' 열과 " + SENT


def test_mask_keeps_grouped_numbers_as_one_value():
    masked, vals = P.mask("원가 항목 537,141,920원, 환율 1,400.0원, 기준일 2026-11-23입니다.")
    assert vals == ["537,141,920", "1,400.0", "2026-11-23"] and "⟦0⟧원" in masked


def test_mask_hides_site_and_company_names(monkeypatch):
    monkeypatch.setattr(P, "sensitive_terms", lambda: ["울산", "에스케이텔레콤"])
    masked, _ = P.mask("울산 사업장 에스케이텔레콤 청구서입니다.")
    assert "울산" not in masked and "에스케이텔레콤" not in masked


def test_guard_accepts_light_edit_and_rejects_meaning_changes():
    src, _ = P.mask("금융비용(이자)은 원가에 포함되지 않아, 실제 이익률은 위보다 낮을 수 있습니다.")
    assert P.guard(src, src.replace("포함되지 않아,", "포함되지 않아").replace("위보다", "이보다"))
    assert not P.guard(src, src.replace("낮을 수 있습니다", "낮습니다"))       # 완곡(수 있) 소실
    assert not P.guard(src, src.replace("않아", "아"))                           # 부정 소실
    assert not P.guard(src, src + " 이익률은 10%입니다.")                        # 새 숫자
    m2, _ = P.mask(SENT)
    assert not P.guard(m2, P.TOKEN.sub("", m2, count=1))                          # 가린 값 누락
    assert not P.guard(m2, "전혀 다른 문장으로 바꿔 버렸습니다 " + " ".join(P.TOKEN.findall(m2)))  # 과윤문


def _fake(edit):
    """LLM 대역: 받은 내용을 기록하고, edit(id, text)로 고친 결과를 돌려준다."""
    sent = {}

    def complete(system, user, schema):
        sent["system"], sent["user"] = system, user
        items = json.loads(user)["items"]
        return json.dumps({"items": [{"id": it["id"], "text": edit(it["id"], it["text"])} for it in items]}, ensure_ascii=False)
    return complete, sent


def test_polish_sends_masked_text_once_and_keeps_only_safe_edits():
    sentences = [SENT, "금융비용(이자)은 원가에 포함되지 않아, 실제 이익률은 위보다 낮을 수 있습니다."]
    complete, sent = _fake(lambda i, t: P.TOKEN.sub("", t, count=1) if i == 0 else t.replace("않아,", "않아").replace("위보다", "이보다"))
    res = P.polish_sentences(sentences, complete)
    assert not re.search(r"\d", P.TOKEN.sub("", json.loads(sent["user"])["items"][0]["text"]))  # 숫자는 가려서 보냄
    assert "AI 티" in sent["system"] or "윤문" in sent["system"]
    assert SENT not in res["map"]                                                  # 가린 값을 잃은 문장은 버림
    assert res["map"][sentences[1]] == "금융비용(이자)은 원가에 포함되지 않아 실제 이익률은 이보다 낮을 수 있습니다."
    assert (res["applied"], res["total"]) == (1, 2) and res["error"] is None


def test_polish_failure_keeps_templates():
    def boom(*_):
        raise RuntimeError("401")
    res = P.polish_sentences([SENT], boom)
    assert res["map"] == {} and res["applied"] == 0 and "401" in res["error"]


def test_report_uses_polished_sentences_and_verify_still_passes(tmp_path, detailed_doc):
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    before = build_report_html(s)
    sents = report_sentences(s)
    risk = next(x for x in sents if "높게 보일 수 있습니다" in x)
    assert risk in sents and all("<" not in x for x in sents)
    complete, _ = _fake(lambda i, t: t.replace("높게 보일 수 있습니다", "부풀려 보일 수 있습니다"))
    s.report_polish = P.polish_sentences(sents, complete)
    after = build_report_html(s)
    assert "부풀려 보일 수 있습니다" in after and "부풀려" not in before
    assert "AI로 윤문" in after and "AI 서술 없음" in before
    assert "부풀려" not in build_report_html(s, polish=False)
    assert V.verify(s)[1] == []                                                    # 검증은 윤문 전 문장으로


def test_report_step_polishes_when_completion_is_set(tmp_path, detailed_doc, monkeypatch):
    from app.agent.orchestrator import CostAgent
    complete, sent = _fake(lambda i, t: t)
    monkeypatch.setattr(CostAgent, "polish_completion", staticmethod(complete), raising=False)
    _, s = done_session(tmp_path, detailed_doc("bill_r1_kr_metered_krw.xlsx"))
    assert s.report_ready and s.report_polish and s.report_polish["total"] > 0 and "user" in sent
