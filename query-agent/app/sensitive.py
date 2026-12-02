"""민감 입력 검사. BE agent-messages(AgentMessageService.SENSITIVE)에서 가져온 규칙.
BE와 다른 점: '비공개' 한 단어는 막지 않는다. 공개 상태 질문("VR200 가격 비공개야?")이 막혀서다(2026-12-02).
내부 가격을 뜻하는 '비공개 계약·단가·요율·견적·할인·제안'과 '비공개 가격 + 숫자'는 막는다.
한계: "가격 비공개 계약 유형은?"처럼 공개 상태 질문인데 '비공개 계약'이 붙으면 막힌다(드묾).

외부 LLM에 보내기 전에 막아야 하므로 그래프·추적 전에 부른다. 막힌 질문 원문은 남기지 않는다.
"""

from __future__ import annotations

import re
import unicodedata

SENSITIVE = re.compile(
    r"원가|구매가|매입가|마진|비밀번호|비공개\s*(?:계약|단가|요율|견적|할인|제안)|비공개\s*가격\s*(?:은|는|이|가)?\s*[$₩0-9]|내부\s*계약|협상가|비밀키|api[ _-]*key|password|secret|sk-[a-z0-9_-]{8,}"
    r"|\birr\b|\b(?:internal|confidential)\s+(?:(?:purchase|contract)\s+)?(?:costs?|prices?|rates?)\b"
    r"|\b(?:purchase price|profit margins?)\b"
)

BLOCKED_ANSWER = ("원가·마진·IRR 같은 내부 정보는 챗봇에 입력하지 않도록 막고 있습니다. "
                  "원가를 넣어 제안가를 계산하려면 원가 계산 화면을 이용해 주세요. "
                  "공개된 시장 가격은 원가 정보 없이 물어보시면 답할 수 있습니다.")


def is_sensitive(text: str) -> bool:
    return bool(SENSITIVE.search(unicodedata.normalize("NFKC", text).lower()))
