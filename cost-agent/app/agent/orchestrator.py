"""원가 에이전트.

목표: 청구서 한 장으로 '근거 있는 제안가와 견적 근거서'를 만든다.
다음 단계는 코드(상태기계)가 정하고, LLM은 판단이 필요한 곳(분류·재분류)에서만 부른다.
스스로 점검해 다시 시도하고(총액 불일치 → 재분류, 시장 범위 이탈 → 마진 조정 후 재계산),
사람만 정할 수 있는 것은 질문 카드로 묻는다.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from ..be_client import BackendClient, BackendError, build_request
from ..benchmarks import GPU_UNIT_PRICE_USD, cost_check, gpu_checks, inhouse_suggestion, missing_suggestion
from .sources import grade_of
from ..models import (
    BillDraft,
    CostItemDraft,
    Currency,
    ExtractedDocument,
    IssueLevel,
    ItemStatus,
    ItemType,
    LineRole,
    Period,
    SimulationInput,
)
from ..service import BillService
from ..validation import BILL_CORE_ITEMS
from .approval import fix_todo
from .market import margin_for_price, market_view, offer_prices
from .sheetflow import SheetFlow
from .models import (
    STEP_TITLES,
    AgentSession,
    Answer,
    BoardStep,
    Event,
    FieldSpec,
    Goal,
    Option,
    Question,
    Status,
    Step,
    TermPrice,
)

MAX_REMAP = 2
BACK = "__back__"  # Answer.choice: 이전 단계로 돌아가기
ITEM_KO = {"ELECTRICITY": "전기료", "RACK_FACILITY": "랙·상면", "RENT": "임차료", "NETWORK_STORAGE": "네트워크·스토리지",
           "OPERATIONS": "운영·유지보수", "MEMORY": "메모리", "GPU": "GPU 임차", "ACQUISITION": "취득비", "OTHER": "기타"}


def _same_value(a, b) -> bool:
    """FE는 숫자를 Number()로 보낸다 (19152000 vs 19152000.0). 숫자로 읽히면 숫자로 비교한다."""
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


class AgentError(RuntimeError):
    pass


class CostAgent(SheetFlow):
    polish_completion = None

    def __init__(self, bills: BillService, backend: BackendClient, fields_completion=None):
        self.bills = bills
        self.backend = backend
        self.sessions: dict[str, AgentSession] = {}
        self._docs: dict[str, ExtractedDocument] = {}
        self._hits: dict[str, list] = {}  # 세션 → 부서 문서에서 뽑은 칸 값 (기준표 재구성용)
        self.fields_completion = fields_completion  # 부서 문서 칸 위치 매핑용 LLM (없으면 규칙만)
        self.polish_completion = type(self).polish_completion  # 보고서 문장 윤문용 LLM (없으면 템플릿 문장 그대로)

    # ------------------------------------------------------------------ 진입점
    def start(self, doc: ExtractedDocument, goal: Goal) -> AgentSession:
        return self.start_many([doc], goal)

    def start_many(self, docs: list[ExtractedDocument], goal: Goal) -> AgentSession:
        """문서 여러 개(부서 문서·청구서). 청구서 한 장이면 기존 흐름 그대로."""
        if not docs:
            raise AgentError("문서를 하나 이상 올려 주세요.")
        s = AgentSession(id=uuid.uuid4().hex[:12], goal=goal,
                         board=[BoardStep(key=k, title=t) for k, t in STEP_TITLES.items()])
        self.sessions[s.id] = s
        self._log(s, Step.ANALYZE, "think", f"목표: 청구서로 원가·제안가·{'/'.join(map(str, goal.terms_years))}년 가격과 근거서를 만든다.")
        self._prepare_docs(s, docs)
        return self._run(s)

    def answer(self, session_id: str, ans: Answer) -> AgentSession:
        s = self.get(session_id)
        q = s.question
        if q is None or q.id != ans.question_id:
            raise AgentError("지금 답할 질문이 아닙니다.")
        s.question = None
        if ans.choice == BACK:  # 이전 단계로 돌아가 다시 고친다 (보고서 단계까지 가지 않고)
            try:
                self._answer_back(s, q)
            except AgentError:
                s.question = q
                raise
            return self._run(s)
        handler = getattr(self, f"_answer_{q.step.value.lower()}")
        try:
            handler(s, q, ans)
        except AgentError:
            s.question = q  # 잘못된 입력이면 같은 질문을 다시 보여 준다
            raise
        s.answered.append(q.step.value)
        return self._run(s)

    def get(self, session_id: str) -> AgentSession:
        if session_id not in self.sessions:
            raise KeyError(session_id)
        return self.sessions[session_id]

    # ------------------------------------------------------------------ 상태기계
    def _run(self, s: AgentSession) -> AgentSession:
        guard = 0
        while s.step != Step.DONE and s.question is None:
            guard += 1
            if guard > 20:
                raise AgentError("진행 단계가 반복되어 멈췄습니다.")
            getattr(self, f"_step_{s.step.value.lower()}")(s)
        return s

    def _go(self, s: AgentSession, step: Step) -> None:
        s.step = step
        if step != Step.DONE:
            self._board(s, step, Status.RUNNING)

    # 1) 청구서 분석 ------------------------------------------------------
    def _step_analyze(self, s: AgentSession) -> None:
        if s.draft is None:
            self._do_ingest(s)
        d = s.draft
        if d.currency is None:
            s.question = self._q_currency(s)
            return
        if self._needs_interpret(s):
            s.question = self._q_interpret(s)
            return
        rec = d.reconciliation
        if rec.matched is False and s.remap_tries < MAX_REMAP:
            self._do_remap(s)
            return  # 다시 점검
        if rec.matched is False:
            s.question = self._q_mismatch(s)
            return
        self._finish_analyze(s)
        self._go(s, Step.MISSING)

    # 단계 동작 (워크플로·그래프 에이전트가 함께 쓴다) ---------------------
    def _do_ingest(self, s: AgentSession) -> None:
        self._board(s, Step.ANALYZE, Status.RUNNING)
        self._log(s, Step.ANALYZE, "tool", "청구서를 읽고 각 줄을 원가 항목으로 분류합니다 (금액·숫자는 가리고 AI에 전송).")
        s.draft = self.bills.ingest(self._docs[s.id])
        d = s.draft
        via = {"llm": "AI", "rules": "키워드 규칙", "template": "저장된 양식 템플릿"}.get(d.mapper, d.mapper)
        self._log(s, Step.ANALYZE, "result", f"{via}로 {sum(1 for l in d.lines if l.role == LineRole.COST)}개 원가 줄을 분류했습니다.")

    def _do_remap(self, s: AgentSession, hypothesis: str = "") -> bool:
        """총액이 안 맞을 때 피드백을 붙여 다시 분류한다. AI 분류를 쓸 수 없으면 False."""
        d = s.draft
        s.remap_tries += 1
        self._log(s, Step.ANALYZE, "think",
                  f"원가 합계가 청구 총액과 맞지 않습니다. 분류를 다시 검토합니다 ({s.remap_tries}/{MAX_REMAP}회).")
        feedback = self._remap_feedback(d) + (f"\n[에이전트 가설] {hypothesis}" if hypothesis else "")
        redone = self.bills.remap(d.id, feedback)
        if redone is not None:
            self._set_draft(s, redone)
            self._log(s, Step.ANALYZE, "result",
                      "재분류 결과 총액이 일치합니다." if redone.reconciliation.matched else "재분류 후에도 총액이 맞지 않습니다.")
            return True
        self._log(s, Step.ANALYZE, "warn", "AI 재분류를 쓸 수 없어 (규칙·템플릿 분류) 담당자 확인으로 넘깁니다.")
        s.remap_tries = MAX_REMAP
        return False

    def _finish_analyze(self, s: AgentSession) -> None:
        d = s.draft
        rec = d.reconciliation
        errors = [i for i in d.issues if i.level == IssueLevel.ERROR]
        status = Status.WARNING if errors or rec.matched is None else Status.DONE
        summary = ("총액 대조 일치" if rec.matched else "총액 줄 없음") + (f" · 재분류 {s.remap_tries}회" if s.remap_tries else "")
        # 여러 문서 세션: 청구서 밖 비용(누락 핵심 항목·취득비)은 기준표 단계가 문서 전체로 판단한다
        sheet_only = {"MISSING_CORE_ITEM", "ACQUISITION_OUTSIDE_BILL"} if s.sheet is not None else set()
        self._board(s, Step.ANALYZE, status, summary,
                    [i.message for i in d.issues if i.level != IssueLevel.INFO and i.code not in sheet_only][:5])

    def _q_currency(self, s: AgentSession) -> Question:
        self._board(s, Step.ANALYZE, Status.WAITING, "통화 확인 대기")
        self._log(s, Step.ANALYZE, "ask", "청구서에서 통화(원·달러) 표시를 찾지 못해 담당자에게 확인합니다.")
        return Question(id=self._qid(), step=Step.ANALYZE, title="청구서 금액의 통화를 알려 주세요",
                        text="머리글이나 금액에 원·달러 표시가 없어 판단하지 못했어요. 잘못 고르면 원가가 크게 틀립니다.",
                        options=[Option(value="currency:KRW", label="원 (KRW)"),
                                 Option(value="currency:USD", label="달러 (USD)")])

    def _needs_interpret(self, s: AgentSession) -> bool:
        d = s.draft
        return d is not None and not s.interpret_ok and bool(d.interpretations or d.bench)

    @staticmethod
    def _impact_text(impact: float | None) -> str:
        if impact is None:
            return "연간 원가에 주는 영향을 계산하지 못했어요 — 꼭 확인해 주세요"
        if 0.995 <= impact <= 1.005:
            return "연간 원가에는 영향이 없어요"
        return f"놓치면 연간 원가가 {impact:.3g}배로 잡혀요"

    def _q_interpret(self, s: AgentSession) -> Question:
        d = s.draft
        self._board(s, Step.ANALYZE, Status.WAITING, "청구서 해석 확인 대기")
        self._log(s, Step.ANALYZE, "ask",
                  f"청구서를 읽으며 바꾼 해석 {len(d.interpretations)}개와 국내 GPUaaS 참고치와 다른 값 {len(d.bench)}개를 담당자에게 확인합니다.")
        fields = [FieldSpec(name=f"interp:{i.code}", label=i.message, type="select", value="on",
                            options=[Option(value="on", label="적용"), Option(value="off", label="적용 안 함")],
                            hint=self._impact_text(i.impact)) for i in d.interpretations]
        fields += [FieldSpec(name=f"bench:{b.code}", label=b.message, type="select", value="ok",
                             options=[Option(value="ok", label="확인했음"), Option(value="stop", label="청구서 다시 보기")],
                             hint=b.source) for b in d.bench]
        return Question(id=self._qid(), step=Step.ANALYZE, title="청구서를 이렇게 읽었어요. 맞는지 확인해 주세요",
                        text="회색 값은 에이전트가 제안한 해석이에요. 아니면 '적용 안 함'으로 바꾸세요.",
                        fields=fields, submit_label="이대로 계속")

    @staticmethod
    def _set_draft(s: AgentSession, d) -> None:
        """초안을 바꾼다. 새 해석이나 기준선 경고가 생겼으면 해석 확인을 다시 받는다."""
        def keys(x):
            return ({i.code for i in x.interpretations} | {b.code for b in x.bench}) if x else set()
        if keys(d) - keys(s.draft):
            s.interpret_ok = False
        s.draft = d

    def _answer_interpret(self, s: AgentSession, q: Question, ans: Answer) -> None:
        v = {f.name: ans.values.get(f.name, f.value) for f in q.fields}
        off = {k.split(":", 1)[1] for k, val in v.items() if k.startswith("interp:") and val == "off"}
        stop = [k for k, val in v.items() if k.startswith("bench:") and val == "stop"]
        s.draft = self.bills.set_interpretations(s.draft.id, off)
        n_on = sum(1 for k in v if k.startswith("interp:")) - len(off)
        self._log(s, Step.ANALYZE, "answer", f"해석 {n_on}개 적용 · {len(off)}개 해제" + (" · 청구서 다시 보기" if stop else ""))
        if stop:
            self._board(s, Step.ANALYZE, Status.ERROR, "담당자가 청구서 다시 보기를 골라 중단")
            s.step = Step.DONE
            return
        s.interpret_ok = True

    def _q_mismatch(self, s: AgentSession) -> Question:
        rec = s.draft.reconciliation
        self._board(s, Step.ANALYZE, Status.WAITING, "총액 불일치 · 확인 필요")
        self._log(s, Step.ANALYZE, "ask", "분류를 다시 검토해도 총액이 맞지 않아 담당자에게 확인합니다.")
        return Question(
            id=self._qid(), step=Step.ANALYZE, title="청구 총액과 원가 합계가 맞지 않아요",
            text=f"원가 합계가 청구서 총액과 {rec.difference:+,.0f} 차이 납니다. 빠진 줄이나 잘못 분류된 줄이 있을 수 있어요. "
                 "아래 분류표에서 고친 뒤 다시 시작하거나, 차이를 알고 그대로 진행할 수 있어요.",
            options=[Option(value="proceed", label="차이를 확인했고 그대로 진행"),
                     Option(value="stop", label="여기서 멈추고 분류표 수정")])

    def _answer_analyze(self, s: AgentSession, q: Question, ans: Answer) -> None:
        if q.fields and q.fields[0].name.startswith(("interp:", "bench:")):
            self._answer_interpret(s, q, ans)
            return
        if (ans.choice or "").startswith("currency:"):
            cur = Currency(ans.choice.split(":", 1)[1])
            self._set_draft(s, self.bills.set_currency(s.draft.id, cur))
            self._log(s, Step.ANALYZE, "answer", f"통화: {cur.value}")
            return
        if ans.choice not in ("proceed", "stop"):
            raise AgentError("선택지에서 골라 주세요.")
        self._log(s, Step.ANALYZE, "answer", "그대로 진행" if ans.choice == "proceed" else "분류표 수정을 위해 중단")
        if ans.choice == "proceed":
            s.mismatch_ok = True
            self._board(s, Step.ANALYZE, Status.WARNING, "총액 불일치를 알고 진행")
            self._go(s, Step.MISSING)
        else:
            self._board(s, Step.ANALYZE, Status.ERROR, "담당자가 중단 · 분류표 수정 후 다시 시작")
            s.step = Step.DONE

    @staticmethod
    def _remap_feedback(d: BillDraft) -> str:
        r = d.reconciliation
        direction = "크다" if (r.difference or 0) > 0 else "작다"
        lines = [f"- {l.ref}: {l.role.value}" + (f"/{l.item_type.value}" if l.item_type else "")
                 for l in d.lines if l.role != LineRole.IGNORE]
        return (f"원가(COST)로 분류한 줄의 합계가 청구 총액보다 {direction}. "
                "소계·부가세·총액·할인 줄을 원가로 넣었거나, 원가 줄을 제외(IGNORE)했거나, 금액 칸을 잘못 골랐을 수 있다. "
                "아래 현재 판단을 검토해 모든 줄을 다시 분류하라.\n" + "\n".join(lines))

    # 2) 누락 확인 --------------------------------------------------------
    def _missing_groups(self, s: AgentSession) -> list[tuple[str, tuple[ItemType, ...]]]:
        if s.sheet is not None:  # 여러 문서 세션: 기준표의 빈 핵심 칸·충돌 칸
            return self._sheet_missing(s)
        missing = set(s.draft.missing_items) if s.draft else set()
        return [(name, types) for name, types in BILL_CORE_ITEMS.items()
                if missing.intersection(types) and name not in s.missing_answers]

    def _step_missing(self, s: AgentSession) -> None:
        groups = self._missing_groups(s)
        if not groups:
            self._finish_missing(s)
            self._go(s, Step.ASSUMPTIONS)
            return
        s.question = self._q_missing(s, [name for name, _ in groups])

    NOTE_WORDS = ("직접 계약", "별도 계약", "별도 청구", "고객사 부담")
    GROUP_WORDS = {"전력": ("전력", "전기", "power"), "공간·상면": ("상면", "랙", "공간"),
                   "네트워크": ("회선", "네트워크", "인터넷", "ix", "cross connect", "크로스커넥트"),
                   "운영·유지보수": ("운영", "관제", "유지보수")}

    def _note_hint(self, s: AgentSession, group: str) -> str | None:
        """청구서 비고에 '직접 계약'처럼 그 항목을 따로 낸다는 말이 있으면 그 줄을 돌려준다."""
        doc = self._docs.get(s.id)
        for r in doc.rows if doc else []:
            t = " ".join(c for c in r.cells if c)
            low = t.lower()
            if any(w in t for w in self.NOTE_WORDS) and any(w in low for w in self.GROUP_WORDS.get(group, ())):
                return f"{r.ref} '{t[:40]}'"
        return None

    def _q_missing(self, s: AgentSession, names: list[str]) -> Question:
        """빠진 핵심 항목을 카드 한 장에 모아 묻는다. 입력칸 이름은 '역할:그룹'."""
        if s.sheet is not None:
            return self._q_sheet(s, names)
        d = s.draft
        present = sorted({c.item_type.value for c in d.cost_items if c.status == ItemStatus.USER_INPUT
                          and c.item_type != ItemType.ACQUISITION})
        cur = (d.currency or Currency.KRW).value
        fields: list[FieldSpec] = []
        for g in names:
            note = self._note_hint(s, g)
            hint = (f"비고 {note}에 따로 계약한다고 적혀 있어 '별도 계약'을 골라 뒀어요" if note
                    else "모르면 '이번엔 제외'를 고르면 결과에 '불완전 원가'로 표시돼요")
            suggest = missing_suggestion(g, d.currency, d.contract)
            fields += [
                FieldSpec(name=f"choice:{g}", label=f"'{g}' 비용", type="select", value="amount", hint=hint,
                          options=[Option(value="amount", label="별도 계약 금액 입력"),
                                   Option(value="included", label="다른 요금에 포함됨"),
                                   Option(value="exclude", label="이번엔 제외")]),
                FieldSpec(name=f"amount:{g}", label="금액", required=False, value=suggest, show_for=["amount"],
                          hint="예시값 · 현대차증권 표 16·18 (계약전력 기준, 월) · 실제 계약 금액으로 바꾸세요" if suggest else ""),
                FieldSpec(name=f"currency:{g}", label="통화", type="select", value=cur, show_for=["amount"],
                          options=[Option(value="KRW", label="원"), Option(value="USD", label="달러")]),
                FieldSpec(name=f"period:{g}", label="기간", type="select", value="MONTH", show_for=["amount"],
                          options=[Option(value="MONTH", label="월"), Option(value="YEAR", label="연")]),
                FieldSpec(name=f"parent:{g}", label="포함된 요금", type="select", show_for=["included"],
                          value=present[0] if present else None,
                          options=[Option(value=p, label=ITEM_KO.get(p, p)) for p in present]),
            ]
        for f in fields:  # 이전 단계로 돌아와 다시 묻는 경우: 넣었던 답을 그대로 채워 둔다
            role, _, g = f.name.partition(":")
            rec = s.prev_missing_answers.get(g)
            if rec and rec.get(role if role != "choice" else "choice") is not None:
                f.value = rec["choice"] if role == "choice" else rec.get(role)
        self._board(s, Step.MISSING, Status.WAITING, f"빠진 큰 비용 {len(names)}개 확인 대기")
        self._log(s, Step.MISSING, "ask", f"청구서에 {', '.join(names)} 비용이 없습니다. 큰 비용이 빠지면 원가 전체를 믿을 수 없어 담당자에게 확인합니다.")
        return Question(id=self._qid(), step=Step.MISSING, title=f"청구서에 없는 큰 비용이 {len(names)}개 있어요",
                        text="다른 계약으로 따로 내는지, 다른 요금에 포함됐는지 항목마다 알려 주세요.",
                        fields=fields, submit_label="이대로 계속")

    def _finish_missing(self, s: AgentSession) -> None:
        if s.sheet is not None:
            self._finish_sheet(s)
            return
        n = len(s.missing_answers)
        self._board(s, Step.MISSING, Status.DONE if not n else Status.WARNING,
                    "빠진 큰 비용 없음" if not n else f"{n}건 담당자 확인 완료",
                    [f"{k}: {self._missing_text(v)}" for k, v in s.missing_answers.items()])

    def _answer_missing(self, s: AgentSession, q: Question, ans: Answer) -> None:
        if s.sheet is not None:
            self._answer_sheet(s, q, ans)
            return
        groups = [f.name.split(":", 1)[1] for f in q.fields if f.name.startswith("choice:")]
        defaults = {f.name: f.value for f in q.fields}
        recs: dict[str, dict] = {}
        for g in groups:
            if ans.choice and not any(k.startswith("choice:") for k in ans.values):
                # 예전 형식(선택 하나 + amount·currency·period·parent)으로 답하면 모든 항목에 적용한다
                v = {"choice": ans.choice, **{k: ans.values.get(k, defaults.get(f"{k}:{g}"))
                                               for k in ("amount", "currency", "period", "parent")}}
            else:
                v = {k: ans.values.get(f"{k}:{g}", defaults.get(f"{k}:{g}"))
                     for k in ("choice", "amount", "currency", "period", "parent")}
            rec = {"choice": v["choice"], "types": [t.value for t in BILL_CORE_ITEMS[g]],
                   "currency": v["currency"], "period": v["period"], "parent": v["parent"]}
            if v["choice"] == "amount":
                if _same_value(v["amount"], defaults.get(f"amount:{g}")) and defaults.get(f"amount:{g}") is not None:
                    rec["source"] = "예시값"
                try:
                    rec["amount"] = float(v["amount"])
                except (TypeError, ValueError) as exc:
                    raise AgentError(f"'{g}' 금액을 숫자로 입력하세요.") from exc
                if rec["amount"] < 0:
                    raise AgentError("금액은 0 이상이어야 합니다.")
            elif v["choice"] == "included" and not v["parent"]:
                raise AgentError(f"'{g}'가 포함된 요금을 고르세요.")
            elif v["choice"] not in ("amount", "included", "exclude"):
                raise AgentError("선택지에서 골라 주세요.")
            recs[g] = rec
        for g, rec in recs.items():  # 모두 검사한 뒤에 반영한다 (잘못된 입력이면 아무것도 바꾸지 않음)
            s.missing_answers[g] = rec
            self._log(s, Step.MISSING, "answer", f"{g}: {self._missing_text(rec)}")

    @staticmethod
    def _missing_text(rec: dict) -> str:
        if rec["choice"] == "amount":
            return f"별도 계약 {rec['amount']:,.0f} {rec.get('currency', '')} / {'월' if rec.get('period') == 'MONTH' else '연'}"
        if rec["choice"] == "included":
            return f"{ITEM_KO.get(rec.get('parent'), rec.get('parent'))} 요금에 포함"
        return "이번엔 제외 (불완전 원가)"

    # 3) 가정값 -----------------------------------------------------------
    def _step_assumptions(self, s: AgentSession) -> None:
        if s.assumptions.get("confirmed"):
            self._go(s, Step.SIMULATE)
            return
        s.question = self._q_assumptions(s)

    def _q_assumptions(self, s: AgentSession) -> Question:
        try:
            models = self.backend.models()
        except BackendError:
            models = []
        fx_value, fx_hint = None, "원화 비용을 달러로 바꿀 때 사용"
        try:
            fx = self.backend.latest_fx()
            if fx:
                fx_value, fx_hint = float(fx["rate"]), f"한국수출입은행 {fx.get('referenceDate', '')} 기준 (BE 환율 API)"
        except BackendError:
            pass
        needs_fx = any(c.currency == Currency.KRW for c in s.draft.cost_items) or any(
            v.get("currency") == "KRW" for v in s.missing_answers.values())
        g = s.goal
        fields = [
            FieldSpec(name="model_id", label="GPU 모델", type="select", value=g.model_id,
                      options=[Option(value=m["id"], label=m["name"]) for m in models], hint="시장 가격 비교 기준"),
            FieldSpec(name="gpu_count", label="GPU 수", value=g.gpu_count, hint="이 청구서의 시설에서 운영할 GPU 수"),
            FieldSpec(name="acquisition_amount", label="서버·GPU 취득비",
                      value=g.gpu_count * GPU_UNIT_PRICE_USD if g.gpu_count else None,
                      hint=f"예시값 · 현대차증권 표 18 GPU 단가 ${GPU_UNIT_PRICE_USD:,.0f} × GPU 수 · 견적서 값으로 바꾸세요"),
            FieldSpec(name="acquisition_currency", label="취득비 통화", type="select", value="USD",
                      options=[Option(value="USD", label="달러"), Option(value="KRW", label="원")]),
            FieldSpec(name="depreciation_years", label="감가상각 연수", value=5,
                      hint="제안값 5년: 미래에셋 「AI Factory의 경제학」(2026-05) IT 장비 가정"),
            FieldSpec(name="utilization", label="유료 가동률 (%)", value=70,
                      hint="제안값 70%: 같은 보고서는 75% 가정 · 보수적으로 낮춤"),
            FieldSpec(name="pricing_method", label="마진 방식", type="select", value="REVENUE_MARGIN",
                      options=[Option(value="REVENUE_MARGIN", label="매출 기준 이익률"), Option(value="COST_MARKUP", label="원가 가산율")]),
            FieldSpec(name="target_rate", label="목표 마진 (%)", value=20, hint="제안값 20%: 같은 보고서의 목표 마진 예시"),
            self._inhouse_field(s),
        ]
        if needs_fx:
            fields.append(FieldSpec(name="fx_krw_per_usd", label="환율 (원/달러)", value=fx_value, hint=fx_hint))
        if s.sheet is not None:  # 기준표 값으로 미리 채우고 출처 문서를 근거로 보인다
            fields = self._sheet_prefill(s, fields)
        prev = s.assumptions or {}
        if prev:  # 다시 묻는 경우: 담당자가 넣었던 값을 그대로 채워 둔다
            back = {"utilization": lambda x: round(x * 100, 4), "target_rate": lambda x: round(x * 100, 4)}
            for f in fields:
                if prev.get(f.name) not in (None, ""):
                    f.value = back.get(f.name, lambda x: x)(prev[f.name])
                    if prev.get("sources", {}).get(f.name):  # 다시 열어도 그 값의 출처(담당자 입력 등)를 유지한다
                        f.hint = prev["sources"][f.name]
        self._board(s, Step.ASSUMPTIONS, Status.WAITING, "가정값 확인 대기")
        self._log(s, Step.ASSUMPTIONS, "ask", "청구서에 없는 값(GPU 수·취득비)과 가정값을 근거와 함께 제안합니다.")
        return Question(id=self._qid(), step=Step.ASSUMPTIONS, title="청구서에 없는 값을 확인해 주세요",
                        text="회색 제안값은 근거가 있는 출발점이에요. 실제 사업 조건에 맞게 고치세요.",
                        fields=fields, submit_label="이 값으로 계산")

    @staticmethod
    def _inhouse_field(s: AgentSession) -> FieldSpec:
        d = s.draft
        value = inhouse_suggestion(d.cost_items, d.currency, d.contract)
        hint = ("예시값: 현대차증권 표 18 기타 운영비(18억원/MW/년) − 청구서 네트워크·운영 · 이미 청구서 운영비에 들어 있으면 0"
                if value is not None else
                "청구서에 없는 운영 인력·영업·관리 비용 · 참고: 현대차증권 표 18 기타 운영비 18억원/MW/년")
        return FieldSpec(name="inhouse_annual", label="사내 인건비·판관비 (연간)", required=False, value=value, hint=hint)

    def _set_checks(self, s: AgentSession, step: Step, codes: set[str], found: list) -> None:
        """국내 GPUaaS 참고치와 다른 값을 바꿔 넣고 참고로 기록한다. 경고(!)나 판정에는 넣지 않는다."""
        s.checks = [c for c in s.checks if c.code not in codes] + found
        for c in found:
            self._log(s, step, "think", f"참고: {c.message}")

    def _answer_assumptions(self, s: AgentSession, q: Question, ans: Answer) -> None:
        v = {f.name: ans.values.get(f.name, f.value) for f in q.fields}
        try:
            a = {
                "model_id": str(v["model_id"]), "gpu_count": int(v["gpu_count"]),
                "acquisition_amount": float(v["acquisition_amount"]), "acquisition_currency": v["acquisition_currency"],
                "depreciation_years": int(v["depreciation_years"]), "utilization": float(v["utilization"]) / 100,
                "pricing_method": v["pricing_method"], "target_rate": float(v["target_rate"]) / 100,
                "fx_krw_per_usd": float(v["fx_krw_per_usd"]) if v.get("fx_krw_per_usd") not in (None, "") else None,
            }
        except (TypeError, ValueError, KeyError) as exc:
            raise AgentError("필수 값을 모두 숫자로 입력하세요.") from exc
        if not a["model_id"] or a["model_id"] == "None" or a["gpu_count"] <= 0 or not 0 < a["utilization"] <= 1:
            raise AgentError("GPU 모델, GPU 수(1 이상), 가동률(0~100%)을 확인하세요.")
        raw = v.get("inhouse_annual")
        try:
            a["inhouse_annual"] = 0.0 if raw in (None, "") else float(raw)
        except (TypeError, ValueError) as exc:
            raise AgentError("사내 인건비·판관비는 0 이상의 숫자로 입력하세요.") from exc
        if a["inhouse_annual"] < 0:
            raise AgentError("사내 인건비·판관비는 0 이상의 숫자로 입력하세요.")
        names = {o.value: o.label for o in q.fields[0].options}
        a["model_name"] = names.get(a["model_id"], a["model_id"])
        a["sources"] = {f.name: (f.hint if _same_value(ans.values.get(f.name, f.value), f.value) and f.hint else "담당자 입력")
                        for f in q.fields}
        a["grades"] = {k: grade_of(k, v) for k, v in a["sources"].items()}
        a["confirmed"] = True
        s.assumptions = a
        self._log(s, Step.ASSUMPTIONS, "answer",
                  f"{a['model_name']} {a['gpu_count']}장 · 취득비 {a['acquisition_amount']:,.0f} {a['acquisition_currency']} · "
                  f"가동률 {a['utilization']:.0%} · 목표 마진 {a['target_rate']:.0%}")
        self._set_checks(s, Step.ASSUMPTIONS, {"KW_PER_GPU"}, gpu_checks(s.draft.contract, a["gpu_count"]))
        if s.sheet is not None:
            self._set_checks(s, Step.ASSUMPTIONS, {"POWER_PER_GPU"}, self._power_check(s, a["gpu_count"]))
        ref = [f"참고: {c.message}" for c in s.checks if c.code in ("KW_PER_GPU", "POWER_PER_GPU")]  # 참고치와 다른 값: '!' 없이 기록만
        self._board(s, Step.ASSUMPTIONS, Status.DONE, f"{a['model_name']} {a['gpu_count']}장 · 마진 {a['target_rate']:.0%}", ref)

    # 4) 원가 계산 --------------------------------------------------------
    def _final_items(self, s: AgentSession) -> list[CostItemDraft]:
        if s.sheet is not None:
            return self._sheet_items(s)
        items = [c.model_copy() for c in s.draft.cost_items]
        have = {c.item_type for c in items}
        for rec in s.missing_answers.values():
            t = ItemType(rec["types"][0])
            if t in have:
                continue
            if rec["choice"] == "amount":
                amount = rec["amount"] * (12 if rec.get("period") == "MONTH" else 1)
                items.append(CostItemDraft(item_type=t, status=ItemStatus.USER_INPUT, amount=round(amount, 2),
                                           currency=Currency(rec.get("currency", "KRW")), period=Period.YEAR))
            elif rec["choice"] == "included":
                items.append(CostItemDraft(item_type=t, status=ItemStatus.INCLUDED_IN_OTHER,
                                           included_in=ItemType(rec["parent"])))
            else:
                items.append(CostItemDraft(item_type=t, status=ItemStatus.NOT_INCLUDED))
            have.add(t)
        inhouse = float((s.assumptions or {}).get("inhouse_annual") or 0)
        if inhouse > 0:  # 청구서 밖 사내 인건비·판관비는 운영비에 더한다 (BE는 같은 항목을 한 번만 받는다)
            cur = s.draft.currency or Currency.KRW
            ops = next((c for c in items if c.item_type == ItemType.OPERATIONS), None)
            other = next((c for c in items if c.item_type == ItemType.OTHER), None)
            if ops and ops.status == ItemStatus.USER_INPUT and ops.currency == cur:
                ops.amount = round((ops.amount or 0) + inhouse, 2)
            elif ops is None or ops.status != ItemStatus.USER_INPUT:
                items = [c for c in items if c.item_type != ItemType.OPERATIONS]
                items.append(CostItemDraft(item_type=ItemType.OPERATIONS, status=ItemStatus.USER_INPUT,
                                           amount=round(inhouse, 2), currency=cur, period=Period.YEAR))
            elif other and other.status == ItemStatus.USER_INPUT and other.currency == cur:
                other.amount = round((other.amount or 0) + inhouse, 2)  # 운영비가 다른 통화면 기타로
            else:
                items = [c for c in items if c.item_type != ItemType.OTHER]
                items.append(CostItemDraft(item_type=ItemType.OTHER, status=ItemStatus.USER_INPUT,
                                           amount=round(inhouse, 2), currency=cur, period=Period.YEAR))
        return items

    def _step_simulate(self, s: AgentSession) -> None:
        self._go(s, Step.MARKET if self._do_simulate(s) else Step.ASSUMPTIONS)

    @staticmethod
    def _sim_input(s: AgentSession) -> SimulationInput:
        a = s.assumptions
        return SimulationInput(
            model_id=a["model_id"], gpu_count=a["gpu_count"], acquisition_amount=a["acquisition_amount"],
            acquisition_currency=Currency(a["acquisition_currency"]), depreciation_years=a["depreciation_years"],
            utilization=a["utilization"], pricing_method=a["pricing_method"], target_rate=a["target_rate"],
            fx_krw_per_usd=a.get("fx_krw_per_usd"))

    def _do_simulate(self, s: AgentSession) -> bool:
        """BE 원가 계산. 실패하면 가정값을 미확정으로 돌리고 False."""
        s.final_items = self._final_items(s)
        inp = self._sim_input(s)
        self._log(s, Step.SIMULATE, "tool", "BE 원가 계산 API를 호출합니다 (계산식은 BE 한 곳에만 있음).")
        try:
            s.request = build_request(s.final_items, inp)
            s.simulation = self.backend.simulate(s.request)
        except BackendError as exc:
            detail = "; ".join(f"{e.get('field')}: {e.get('reason')}" for e in (exc.errors or []) if isinstance(e, dict))
            self._board(s, Step.SIMULATE, Status.ERROR, "원가 계산 실패", [str(exc), detail] if detail else [str(exc)])
            self._log(s, Step.SIMULATE, "warn", f"원가 계산 실패: {exc} {detail}")
            s.assumptions["confirmed"] = False
            return False
        r = s.simulation
        self._set_checks(s, Step.SIMULATE, {"COST_PER_GPU_HOUR"}, cost_check(float(r["hourlyCost"])))
        missing = [ITEM_KO.get(m, m) for m in r.get("missingItems", []) if m != "FINANCING"]
        self._log(s, Step.SIMULATE, "result",
                  f"원가 ${float(r['hourlyCost']):.3f} · 제안가 ${float(r['candidatePrice']):.3f} /GPU·시간")
        self._board(s, Step.SIMULATE, Status.WARNING if missing else Status.DONE,
                    f"원가 ${float(r['hourlyCost']):.2f} · 제안가 ${float(r['candidatePrice']):.2f}",
                    [f"BE가 미반영으로 본 항목: {', '.join(missing)}"] if missing else [])
        s.sim_basis = self._sim_basis(s)
        if s.sheet is not None:
            self._plan_check(s)
        return True

    @staticmethod
    def _sim_basis(s: AgentSession) -> str:
        """원가 계산에 쓴 입력의 지문. 가정값·누락 답이 바뀌면 다시 계산해야 한다."""
        import json
        a = {k: v for k, v in s.assumptions.items() if k not in ("sources", "confirmed")}
        return json.dumps([a, s.missing_answers, s.sheet_answers], sort_keys=True, default=str)

    # 5) 시장 비교 --------------------------------------------------------
    def _step_market(self, s: AgentSession) -> None:
        if self._do_market(s) and not s.margin_adjusted:
            s.question = self._q_market(s)
            return
        self._finish_market(s)
        self._go(s, Step.TERMS)

    def _do_market(self, s: AgentSession) -> bool:
        """시장 공개가격과 비교한다. 제안가가 시장 범위를 벗어나면 True."""
        a, r = s.assumptions, s.simulation
        cand = float(r["candidatePrice"])
        self._log(s, Step.MARKET, "tool", f"{a['model_name']} 온디맨드 공개 가격을 조회합니다.")
        try:
            samples = offer_prices(self.backend.offers(a["model_id"]))
        except BackendError as exc:
            samples = []
            self._log(s, Step.MARKET, "warn", f"시장 가격 조회 실패: {exc}")
        s.market = market_view(a["model_name"], samples, cand)
        s.market_basis = s.sim_basis
        m = s.market
        if not m.count:
            return False
        self._log(s, Step.MARKET, "result", f"공개가격 {m.count}개(사업자 {m.providers}곳) · {m.position}")
        return cand > m.max or cand < m.min

    def _finish_market(self, s: AgentSession) -> None:
        m = s.market
        if not m or not m.count:
            self._board(s, Step.MARKET, Status.WARNING, "비교할 공개 가격 없음")
            return
        cand = float(s.simulation["candidatePrice"])
        out_of_range = cand > m.max or cand < m.min
        self._board(s, Step.MARKET, Status.DONE if not out_of_range else Status.WARNING, m.position,
                    [f"최저 ${m.min:.2f} · 중앙 ${m.median:.2f} · 최고 ${m.max:.2f}"])

    def _q_market(self, s: AgentSession) -> Question:
        a, r, m = s.assumptions, s.simulation, s.market
        cand = float(r["candidatePrice"])
        need = margin_for_price(float(r["hourlyCost"]), m.median, a["pricing_method"])
        self._board(s, Step.MARKET, Status.WAITING, m.position)
        above = cand > m.max
        self._log(s, Step.MARKET, "think",
                  f"제안가가 시장 {'최고가보다 높아' if above else '최저가보다 낮아'} 마진 조정을 제안합니다.")
        opts = [Option(value="keep", label="그대로 유지", description="근거서에 시장 범위 밖이라고 표시")]
        if need is not None and 0 < need < 0.95:
            opts.insert(0, Option(value="median", label=f"시장 중앙값에 맞추기 (마진 {need:.0%})",
                                  description=f"제안가를 ${m.median:.2f} 근처로 다시 계산"))
        elif above:
            # 원가 자체가 시장 중앙값보다 높다: 마진으로는 못 맞춘다 → 가정(취득비·가동률 등)을 다시 본다
            opts.insert(0, Option(value="assumptions", label="가정값 다시 확인",
                                  description=f"원가 ${float(r['hourlyCost']):.2f}가 시장 중앙값보다 높아 마진 조정으로는 맞출 수 없어요"))
        return Question(
            id=self._qid(), step=Step.MARKET,
            title=f"제안가가 시장 {'최고가보다 높아요' if above else '최저가보다 낮아요'}",
            text=f"제안가 ${cand:.2f} · 공개가격 ${m.min:.2f}~${m.max:.2f} (중앙값 ${m.median:.2f}). "
                 + ("이 가격이면 수주가 어렵거나, 원가 가정을 다시 봐야 할 수 있어요." if above
                    else "마진을 더 확보할 여지가 있어요."),
            options=opts)

    def _answer_market(self, s: AgentSession, q: Question, ans: Answer) -> None:
        s.margin_adjusted = True
        if ans.choice == "assumptions":
            self._log(s, Step.MARKET, "answer", "원가 가정값을 다시 확인합니다.")
            s.assumptions["confirmed"] = False
            s.goal.model_id, s.goal.gpu_count = s.assumptions.get("model_id"), s.assumptions.get("gpu_count")
            self._board(s, Step.MARKET, Status.PENDING, "가정값 재확인 후 다시 비교")
            self._go(s, Step.ASSUMPTIONS)
        elif ans.choice == "median":
            a, r = s.assumptions, s.simulation
            need = margin_for_price(float(r["hourlyCost"]), s.market.median, a["pricing_method"])
            old = a["target_rate"]
            a["target_rate"] = round(need, 4)
            a.setdefault("sources", {})["target_rate"] = f"시장 중앙값에 맞춰 에이전트가 조정 (원래 {old:.0%})"
            self._log(s, Step.MARKET, "answer", f"마진을 {old:.0%} → {need:.0%}로 바꿔 다시 계산합니다.")
            self._board(s, Step.ASSUMPTIONS, Status.DONE, f"{a['model_name']} {a['gpu_count']}장 · 마진 {need:.0%} (시장 조정)")
            self._go(s, Step.SIMULATE)
        else:
            self._log(s, Step.MARKET, "answer", "제안가를 그대로 유지합니다.")
            self._board(s, Step.MARKET, Status.WARNING, s.market.position + " · 유지")
            self._go(s, Step.TERMS)

    # 6) 기간별 가격 ------------------------------------------------------
    def _step_terms(self, s: AgentSession) -> None:
        if not s.goal.terms_years:
            self._board(s, Step.TERMS, Status.DONE, "요청 없음")
            self._go(s, Step.REVIEW)
            return
        s.question = self._q_terms(s)

    def _q_terms(self, s: AgentSession) -> Question:
        self._board(s, Step.TERMS, Status.WAITING, "할인율 입력 대기")
        self._log(s, Step.TERMS, "ask", "장기계약 할인율은 입찰 상황마다 달라 담당자에게 받습니다.")
        defaults = {3: 8, 5: 12}  # 사업기획팀 기준 약정 할인 (3년 8%, 5년 12%)
        defaults.update({int(y): round(d * 100, 4) for y, d in s.prev_discounts.items()})  # 돌아와서 다시 물으면 넣었던 값
        return Question(
            id=self._qid(), step=Step.TERMS, title="장기계약 할인율을 정해 주세요",
            text="단독 입찰이면 낮게, 경쟁 입찰이면 높게 잡는 경우가 많아요. 회색 값은 예시입니다.",
            fields=[FieldSpec(name=f"discount_{y}", label=f"{y}년 계약 할인율 (%)", value=defaults.get(y, 10),
                              hint="예시값 · 실제 입찰 조건으로 수정") for y in s.goal.terms_years],
            submit_label="기간별 가격 계산")

    def _answer_terms(self, s: AgentSession, q: Question, ans: Answer) -> None:
        cand = float(s.simulation["candidatePrice"])
        s.terms = []
        for y in s.goal.terms_years:
            try:
                d = float(ans.values.get(f"discount_{y}", next(f.value for f in q.fields if f.name == f"discount_{y}"))) / 100
            except (TypeError, ValueError) as exc:
                raise AgentError("할인율을 숫자로 입력하세요.") from exc
            if not 0 <= d < 1:
                raise AgentError("할인율은 0~100% 사이여야 합니다.")
            s.terms.append(TermPrice(years=y, discount_rate=d, price=round(cand * (1 - d), 4)))
        self._log(s, Step.TERMS, "answer", " · ".join(f"{t.years}년 할인 {t.discount_rate:.0%}" for t in s.terms))
        self._price_terms(s)
        self._go(s, Step.REVIEW)

    def _price_terms(self, s: AgentSession) -> None:
        """담당자가 정한 할인율로 기간별 가격을 (다시) 계산한다. 제안가가 바뀌면 다시 부른다."""
        cand = float(s.simulation["candidatePrice"])
        s.terms = [TermPrice(years=t.years, discount_rate=t.discount_rate, price=round(cand * (1 - t.discount_rate), 4))
                   for t in s.terms]
        cost = float(s.simulation["hourlyCost"])
        below = [t for t in s.terms if t.price < cost]
        self._log(s, Step.TERMS, "result", " · ".join(f"{t.years}년 ${t.price:.3f}" for t in s.terms))
        self._board(s, Step.TERMS, Status.WARNING if below else Status.DONE,
                    " · ".join(f"{t.years}년 ${t.price:.2f}" for t in s.terms),
                    [f"{t.years}년 가격이 원가(${cost:.2f})보다 낮습니다" for t in below])

    # 7) 승인 검토 --------------------------------------------------------
    @staticmethod
    def _review_basis(s: AgentSession) -> str:
        import json
        return json.dumps([s.sim_basis, s.market_basis, [(t.years, t.price) for t in s.terms], s.missing_answers],
                          sort_keys=True, default=str)

    def _review_current(self, s: AgentSession) -> bool:
        return s.approval is not None and s.review_basis == self._review_basis(s)

    @staticmethod
    def _pending_findings(s: AgentSession) -> list:
        return [f for f in (s.approval.findings if s.approval else []) if not f.reason]

    def _needs_review_card(self, s: AgentSession) -> bool:
        """발견 사항이 남았거나, 보고서 표지 기재 정보를 아직 받지 않았으면 승인 전 확인 카드를 띄운다."""
        return bool(self._pending_findings(s)) or s.report_meta is None

    def _step_review(self, s: AgentSession) -> None:
        if not self._review_current(s):
            self._do_review(s)
        if self._needs_review_card(s):
            s.question = self._q_review(s)
            return
        self._go(s, Step.REPORT)

    def _do_review(self, s: AgentSession) -> None:
        from .approval import benchmark_shares, breakdown, breakeven, findings, sensitivity, verdict
        from .models import Approval
        r, a = s.simulation, s.assumptions
        cost, cand = float(r["hourlyCost"]), float(r["candidatePrice"])
        s.fix_context = []  # 고치러 갔다가 돌아와 다시 검토한다
        self._board(s, Step.REVIEW, Status.RUNNING)
        self._log(s, Step.REVIEW, "tool", "원가를 항목별로 나누고, 손익분기·민감도(가정을 하나씩 바꿔 원가 서버 재계산)·국내 GPUaaS 참고치와의 원가 구성비를 봅니다.")
        rows, ok = breakdown(s.request or {}, r, a.get("fx_krw_per_usd"))
        for row in rows:
            row.refs = sorted({ref for it in s.final_items if it.item_type.value in row.item_types for ref in it.source_refs})
        prices = {"candidate": cand, **{f"{t.years}y": t.price for t in s.terms}}
        has_krw = any(c.currency == Currency.KRW for c in s.final_items if c.status == ItemStatus.USER_INPUT)
        sens = sensitivity(self._sim_input(s), s.final_items, self.backend.simulate, a.get("grades", {}), has_krw, cand)
        ap = Approval(breakdown=rows, breakdown_ok=ok,
                      breakeven=breakeven(float(a["utilization"]), cost, prices), sensitivity=sens,
                      benchmark=benchmark_shares(rows))
        before = {(f.code, f.message): (f.reason, f.decision) for f in (s.approval.findings if s.approval else [])}
        ap.applied = list(s.approval.applied) if s.approval else []  # 제안대로 고친 기록은 다시 검토해도 남긴다
        ap.findings = findings(s, ap)
        for f in ap.findings:  # 같은 발견 사항(코드와 내용이 같음)이면 담당자가 고른 결정·사유를 유지한다
            f.reason, f.decision = before.get((f.code, f.message), ("", ""))
        ap.verdict, ap.reasons = verdict(ap.findings)
        s.approval, s.review_basis = ap, self._review_basis(s)
        codes = ", ".join(f.code for f in ap.findings) or "없음"
        self._log(s, Step.REVIEW, "result", f"판정 {ap.verdict} · 발견 사항 {len(ap.findings)}개 ({codes})")
        self._board(s, Step.REVIEW, Status.DONE if ap.verdict == "승인 권고" else Status.WARNING,
                    f"판정: {ap.verdict}", [f.message for f in ap.findings][:6])

    FIX_ORDER = ["MISSING", "ASSUMPTIONS", "MARKET", "TERMS"]

    # 막는 것(재검토)을 그대로 진행할 때 고르는 사유. '기타'만 짧은 글을 받는다
    REASON_CHIPS = [("strategic", "전략 가격"), ("market_entry", "시장 진입용"), ("customer_agreed", "고객 협의 완료"),
                    ("other", "기타")]
    NOTE_ACK = "참고 확인"
    # 보고서 표지 기재 정보 (이름, 라벨, 예시). 비우면 보고서에 기입 칸으로 남는다
    REPORT_FIELDS = [("report_doc_no", "문서번호", "예: 제 2026-123 호"), ("report_dept", "작성부서", "예: 사업기획팀"),
                     ("report_author", "작성자 (직급 성명)", "예: 매니저 홍길동"),
                     ("proposer_org", "제안사 (기업·기관명)", "예: ○○클라우드"),
                     ("proposer_contact", "제안사 담당자 (성명 / 연락처)", "예: 홍길동 / 02-000-0000"),
                     ("schedule_start", "추진 시작일", "YYYY-MM-DD"), ("schedule_end", "추진 종료일", "YYYY-MM-DD")]

    def _q_review(self, s: AgentSession) -> Question:
        """막는 것은 '제안대로 고치기 / 단계로 돌아가 고치기 / 이대로 진행(사유 칩)' 중 하나를 고르고, 참고는 확인만 한다."""
        fields: list[FieldSpec] = []
        findings = sorted(s.approval.findings, key=lambda f: f.kind != "block")  # 막는 것 먼저
        for f in findings:
            fixable = f.fix_step in self.FIX_ORDER
            step_title = STEP_TITLES.get(Step(f.fix_step), "") if fixable else ""
            meta = {"kind": f.kind, "level": f.level, "message": f.message, "suggestion": f.suggestion,
                    "fix_step": step_title, "todo": fix_todo(f) if fixable else ""}
            if f.kind == "block":
                opts = ([Option(value="apply", label="제안대로 고치기", description=f.suggestion["label"])] if f.suggestion else [])
                if fixable:
                    opts.append(Option(value="fix", label="돌아가서 고치기", description=f"'{step_title}' 단계로"))
                opts.append(Option(value="proceed", label="이대로 진행"))
                prev = f.decision if f.decision in {o.value for o in opts} else None
                fields += [
                    FieldSpec(name=f"finding:{f.code}", label=f.message, type="select", value=prev, options=opts, meta=meta),
                    FieldSpec(name=f"reason:{f.code}", label="진행 사유", type="select", required=False,
                              value=self._chip_of(f.reason), show_for=["proceed"],
                              options=[Option(value=k, label=v) for k, v in self.REASON_CHIPS]),
                    FieldSpec(name=f"reason_text:{f.code}", label="기타 사유", type="text", required=False,
                              value=f.reason.removeprefix("기타: ") if f.reason.startswith("기타: ") else None,
                              show_for=["other"]),
                ]
            else:
                opts = [Option(value="ack", label="확인")]
                if fixable:
                    opts.append(Option(value="fix", label="고치기", description=f"'{step_title}' 단계로"))
                fields.append(FieldSpec(name=f"finding:{f.code}", label=f.message, type="select", value="ack",
                                        options=opts, meta=meta, required=False))
        prev_meta = s.report_meta or {}
        fields += [FieldSpec(name=k, label=label, type="text", required=False, value=prev_meta.get(k) or None, hint=hint,
                             meta={"group": "report"}) for k, label, hint in self.REPORT_FIELDS]
        n_block = sum(1 for f in s.approval.findings if f.kind == "block")
        n_note = len(s.approval.findings) - n_block
        self._board(s, Step.REVIEW, Status.WAITING, f"판정: {s.approval.verdict} · 막는 것 {n_block}개 · 참고 {n_note}개")
        self._log(s, Step.REVIEW, "ask", f"승인 전에 막는 것 {n_block}개는 결정을, 참고 {n_note}개는 확인을 받습니다.")
        text = (f"막는 것 {n_block}개는 고칠지 그대로 진행할지 골라 주세요. 참고 {n_note}개는 보고서에 단서로 들어가요."
                if n_block else f"참고 {n_note}개는 보고서에 단서로 들어가요. 고칠 것만 골라 주세요." if n_note
                else "승인 전에 확인할 점은 없어요.")
        text += " 보고서 표지에 들어갈 작성부서·작성자·제안사·추진 일정을 적어 주세요 (비우면 기입 칸으로 남아요)."
        return Question(id=self._qid(), step=Step.REVIEW,
                        title=f"승인 전 확인 — 막는 것 {n_block}개 · 참고 {n_note}개", text=text,
                        fields=fields, submit_label="결정 완료하고 보고서 만들기")

    @classmethod
    def _chip_of(cls, reason: str) -> str | None:
        if reason.startswith("기타"):
            return "other"
        return next((k for k, v in cls.REASON_CHIPS if v == reason), None)

    def _answer_review(self, s: AgentSession, q: Question, ans: Answer) -> None:
        v = {f.name: ans.values.get(f.name, f.value) for f in q.fields}
        meta = {k: str(v.get(k) or "").strip() for k, _, _ in self.REPORT_FIELDS}
        for k in ("schedule_start", "schedule_end"):
            if meta[k]:
                try:
                    datetime.strptime(meta[k], "%Y-%m-%d")
                except ValueError as exc:
                    raise AgentError("추진 일정은 YYYY-MM-DD 형식으로 적어 주세요 (예: 2027-01-01).") from exc
        if meta["schedule_start"] and meta["schedule_end"] and meta["schedule_end"] < meta["schedule_start"]:
            raise AgentError("추진 종료일이 시작일보다 앞서요.")
        chips = dict(self.REASON_CHIPS)
        by_code = {f.code: f for f in s.approval.findings}
        decided: dict[str, tuple[str, str]] = {}  # code → (decision, reason)
        missing = []
        for code, f in by_code.items():
            choice = v.get(f"finding:{code}")
            raw = str(v.get(f"reason:{code}") or "").strip()
            if f.kind == "note":
                if choice == "fix" and f.fix_step in self.FIX_ORDER:
                    decided[code] = ("fix", "")
                else:
                    decided[code] = ("ack", raw if raw and raw not in chips else self.NOTE_ACK)
                continue
            if not choice and raw:  # 예전 화면: 사유 글만 보냄 → 그대로 진행
                choice = "proceed"
            if choice == "apply" and f.suggestion:
                decided[code] = ("apply", "")
            elif choice == "fix" and f.fix_step in self.FIX_ORDER:
                decided[code] = ("fix", "")
            elif choice == "proceed":
                if raw == "other" or raw == "기타":
                    text = str(v.get(f"reason_text:{code}") or "").strip()
                    if not text:
                        raise AgentError("'기타'를 골랐다면 사유를 짧게 적어 주세요.")
                    decided[code] = ("proceed", f"기타: {text}")
                elif raw in chips:
                    decided[code] = ("proceed", chips[raw])
                elif raw:
                    decided[code] = ("proceed", raw)  # 예전 형식의 자유 사유
                else:
                    raise AgentError("그대로 진행하려면 사유를 하나 골라 주세요.")
            else:
                missing.append(f)
        if missing:
            raise AgentError(f"막는 항목 {len(missing)}개의 처리 방법을 골라 주세요: " + ", ".join(f.message[:30] for f in missing))

        s.report_meta = meta
        applies = [by_code[c] for c, (d, _) in decided.items() if d == "apply"]
        fixes = [by_code[c] for c, (d, _) in decided.items() if d == "fix"]
        for code, (d, reason) in decided.items():
            by_code[code].decision, by_code[code].reason = d, reason
        self._log(s, Step.REVIEW, "answer",
                  f"제안대로 고치기 {len(applies)}개 · 돌아가서 고치기 {len(fixes)}개 · 그대로 진행 "
                  f"{sum(1 for d, _ in decided.values() if d == 'proceed')}개 · 참고 확인 {sum(1 for d, _ in decided.values() if d == 'ack')}개")
        for f in applies:  # 그 자리에서 고치고 다시 검토한다 (단계로 돌아가지 않음)
            self._apply_suggestion(s, f)
        if not fixes:
            return
        s.fix_context = [{"code": f.code, "message": f.message, "step": f.fix_step,
                          "step_title": STEP_TITLES.get(Step(f.fix_step), f.fix_step), "todo": fix_todo(f)} for f in fixes]
        steps = {f.fix_step for f in fixes}
        if "MISSING" in steps:
            for g in [g for g, rec in s.missing_answers.items()
                      if rec.get("choice") == "exclude" or rec.get("source") == "예시값"]:
                s.sheet_answers.pop(s.missing_answers[g].get("sheet_key", ""), None)
                del s.missing_answers[g]
        if "ASSUMPTIONS" in steps:
            s.assumptions["confirmed"] = False
        if "MARKET" in steps:
            s.margin_adjusted = False
        if "TERMS" in steps:
            s.prev_discounts = {t.years: t.discount_rate for t in s.terms}
            s.terms = []
        first = next(st for st in self.FIX_ORDER if st in steps)
        self._go(s, Step(first))

    # 이전 단계로 돌아가기 -----------------------------------------------------
    BACK_ORDER = [Step.MISSING, Step.ASSUMPTIONS, Step.MARKET, Step.TERMS, Step.REVIEW]

    def back_target(self, s: AgentSession, step: Step) -> Step | None:
        """이 질문에서 돌아갈 단계: 담당자가 이미 답한 단계 중 바로 앞의 것 (기준표·가정값·시장·할인율)."""
        if step not in self.BACK_ORDER:
            return None
        before = self.BACK_ORDER[:self.BACK_ORDER.index(step)]
        done = set(s.answered)
        return next((st for st in reversed(before) if st.value in done), None)

    def _answer_back(self, s: AgentSession, q: Question) -> None:
        """이전 단계로 돌아간다. 그 단계와 뒤 단계의 확정만 풀고, 다시 물을 때는 넣었던 값을 채워 둔다."""
        target = self.back_target(s, q.step)
        if target is None:
            raise AgentError("돌아갈 이전 단계가 없어요.")
        i = self.BACK_ORDER.index(target)
        if target == Step.MISSING:
            s.prev_sheet_answers, s.prev_missing_answers = dict(s.sheet_answers), dict(s.missing_answers)
            s.sheet_answers, s.missing_answers = {}, {}
            if s.sheet is not None:
                self._refresh_sheet(s)
        if i <= self.BACK_ORDER.index(Step.ASSUMPTIONS) and s.assumptions:
            s.assumptions["confirmed"] = False
        if i <= self.BACK_ORDER.index(Step.MARKET):
            s.margin_adjusted = False
        if i <= self.BACK_ORDER.index(Step.TERMS) and s.terms:
            s.prev_discounts = {t.years: t.discount_rate for t in s.terms}
            s.terms = []
        s.fix_context = []
        s.answered = [x for x in s.answered if x not in {st.value for st in self.BACK_ORDER[i:]}]
        for st in self.BACK_ORDER[i + 1:]:
            b = next((x for x in s.board if x.key == st), None)
            if b and b.status in (Status.WAITING, Status.RUNNING):
                self._board(s, st, Status.PENDING, "")
        self._log(s, q.step, "answer", f"담당자가 '{STEP_TITLES.get(target, target.value)}' 단계로 돌아가 다시 고칩니다.")
        self._go(s, target)

    def _apply_suggestion(self, s: AgentSession, f) -> None:
        """승인 검토가 제안한 값을 바로 적용한다 (지금은 기간별 할인율)."""
        sug = f.suggestion or {}
        new = {int(y): float(d) for y, d in (sug.get("terms") or {}).items()}
        if not new:
            return
        s.terms = [TermPrice(years=t.years, discount_rate=new.get(t.years, t.discount_rate), price=t.price) for t in s.terms]
        self._price_terms(s)
        s.approval.applied.append({"code": f.code, "message": f.message, "label": sug.get("label", ""),
                                   "effect": sug.get("effect", "")})
        self._log(s, Step.REVIEW, "result", f"제안대로 고침: {sug.get('label', '')} → {sug.get('effect', '')}")

    # 8) 근거서 -----------------------------------------------------------
    def _step_report(self, s: AgentSession) -> None:
        self._do_report(s)
        if s.checks_failed:  # 막다른 길이 되지 않게 가정값부터 다시 계산할 길을 준다
            s.question = self._q_verify(s)
            return
        self._go(s, Step.DONE)

    def _q_verify(self, s: AgentSession) -> Question:
        return Question(id=self._qid(), step=Step.REPORT, title="보고서 자동 검증에 실패했어요",
                        text="계산 결과와 맞지 않는 항목: " + ", ".join(s.checks_failed)
                             + ". 원가 서버 결과가 바뀌었을 수 있어요. 가정값부터 다시 계산해 주세요.",
                        options=[Option(value="assumptions", label="가정값부터 다시 계산")])

    def _answer_report(self, s: AgentSession, q: Question, ans: Answer) -> None:
        if ans.choice != "assumptions":
            raise AgentError("선택지에서 골라 주세요.")
        s.assumptions["confirmed"] = False
        self._log(s, Step.REPORT, "answer", "자동 검증 실패 → 가정값부터 다시 계산")
        self._go(s, Step.ASSUMPTIONS)

    def _do_report(self, s: AgentSession) -> None:
        r, a, m, d = s.simulation, s.assumptions, s.market, s.draft
        lines = [
            f"청구서 '{d.file_name}'을 {({'llm': 'AI', 'rules': '키워드 규칙', 'template': '저장된 양식'}).get(d.mapper, d.mapper)}로 분류했고 총액 대조는 "
            + ("일치" if d.reconciliation.matched else "불일치(담당자 확인 후 진행)" if d.reconciliation.matched is False else "불가")
            + (f", AI 재분류 {s.remap_tries}회" if s.remap_tries else "") + ".",
            f"{a['model_name']} {a['gpu_count']}장 기준 GPU·시간당 원가 ${float(r['hourlyCost']):.3f}, "
            f"제안가 ${float(r['candidatePrice']):.3f} (목표 마진 {a['target_rate']:.0%}).",
        ]
        if s.sheet is not None:
            lines[0] = (f"부서 문서 {len(s.docs)}개로 원가 기준표를 채웠어요 (담당자 확인 {len(s.sheet_answers)}칸). "
                        + ("청구서 총액 대조는 " + ("일치." if d.reconciliation.matched else "불일치(담당자 확인 후 진행)."
                                                 if d.reconciliation.matched is False else "불가.") if s.primary_bill else ""))
            if s.plan_check:
                lines.append(s.plan_check["message"] + ".")
        for k, v in s.missing_answers.items():
            if s.sheet is not None and v.get("sheet_key"):
                lines.append(f"기준표 '{k}' 칸은 담당자가 이번엔 제외했어요 (불완전 원가).")
                continue
            lines.append(f"청구서에 없던 '{k}'는 담당자 확인: {self._missing_text(v)}.")
        if m and m.count:
            lines.append(f"시장 공개가격 {m.count}개 기준 {m.position} (중앙값 ${m.median:.2f}).")
        if s.margin_adjusted and a.get("sources", {}).get("target_rate", "").startswith("시장 중앙값"):
            lines.append("제안가가 시장 범위를 벗어나 에이전트가 마진을 조정해 다시 계산했습니다.")
        for t in s.terms:
            lines.append(f"{t.years}년 계약가 ${t.price:.3f} (할인 {t.discount_rate:.0%}).")
        from . import verify as V
        if s.approval:
            lines.append(f"승인 검토 판정: {s.approval.verdict}.")
        s.checks_passed, s.checks_failed = V.verify(s)
        lines.append(f"자동 검증 {len(s.checks_passed)}/{len(V.CHECKS)} 통과.")
        s.summary = lines
        if s.checks_failed:  # 계산과 맞지 않는 보고서는 내보내지 않는다
            s.report_ready = False
            self._board(s, Step.REPORT, Status.ERROR, "자동 검증 실패: " + ", ".join(s.checks_failed))
            self._log(s, Step.REPORT, "warn", "보고서 자동 검증 실패: " + ", ".join(s.checks_failed))
            return
        s.report_ready = True
        self._polish_report(s)
        self._log(s, Step.REPORT, "result", "견적 근거서(엑셀)를 만들었습니다.")
        self._board(s, Step.REPORT, Status.DONE, "엑셀 다운로드 가능")

    def _polish_report(self, s: AgentSession) -> None:
        """승인 보고서 문장을 한 번 윤문해 세션에 둔다 (가린 사본만 LLM에 · 검사에 걸린 문장과 실패는 템플릿 그대로)."""
        s.report_polish = None
        complete = self.polish_completion
        if not complete:
            return
        from .polish import polish_sentences
        from .report_html import report_sentences
        s.report_polish = polish_sentences(report_sentences(s), complete)
        p = s.report_polish
        self._log(s, Step.REPORT, "tool", f"보고서 문장 윤문: {p['applied']}/{p['total']}문장 적용"
                  + (" (AI 호출 실패로 템플릿 문장 그대로)" if p["error"] else ""))

    # ------------------------------------------------------------------ 공통
    def _board(self, s: AgentSession, step: Step, status: Status, summary: str | None = None,
               details: list[str] | None = None) -> None:
        b = next(x for x in s.board if x.key == step)
        b.status = status
        if summary is not None:
            b.summary = summary
        if details is not None:
            b.details = details

    @staticmethod
    def _log(s: AgentSession, step: Step, kind: str, message: str) -> None:
        s.events.append(Event(step=step, kind=kind, message=message))

    @staticmethod
    def _qid() -> str:
        return uuid.uuid4().hex[:8]
