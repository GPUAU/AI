"""민감 입력 규칙. 공개 상태 질문의 '비공개'는 통과, 내부 가격은 막는다."""

import pytest

from app.sensitive import is_sensitive


@pytest.mark.parametrize("text", [
    "VR200 가격 비공개야?",
    "가격 비공개한 사업자는?",
    "GB300 랙 가격 공개 안 한 곳 알려줘",
    "견적 문의 사업자 알려줘",
    "비공개 가격인 사업자 알려줘",
    "Nebius 약정 할인율은 비공개야?",
])
def test_disclosure_questions_pass(text):
    assert not is_sensitive(text)


@pytest.mark.parametrize("text", [
    "우리 원가가 GPU당 2달러인데 마진 30%면?",
    "비공개 계약가 기준으로 계산해줘",
    "비공개 단가 2.1달러면 얼마 남아?",
    "비공개 견적 2달러로 계산해줘",
    "비공개 할인율 30% 적용하면?",
    "비공개 제안가 얼마로 할까",
    "비공개 가격 2달러인데 시장가랑 비교해줘",
    "내부 계약 단가 알려줘",
    "목표 IRR 15%",
    "sk-abcdefghijkl 키로 해줘",
])
def test_internal_inputs_blocked(text):
    assert is_sensitive(text)
