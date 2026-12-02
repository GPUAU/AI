# 공개 상태 뷰 설계

2026-12-02. `agent.disclosure_status`. 구현: `agent_views.sql` 6번. RDS 적용 2026-12-02(운영 Pod에 새 SQL을 넣어 `template_admin views`, 74행·0.5초). query-agent 코드는 배포 전. 평가는 [평가 문서](query-agent-evaluation.md) "공개 상태 뷰".

## 왜

- 지금 뷰는 가격이 있는 오퍼만 보여 준다. 가격이 없는 이유(견적 문의, 비공개, 가격표에 없음)는 수집 점검에만 있다.
- 그래서 "VR200 가격"에 query-agent가 "수집 데이터에 없는 모델"이라고 답한다. 실제로는 추적 중이고 AWS·Azure·Nebius·Verda 모두 비공개(`not_disclosed`, 11-18 수기 확인)다.
- FE 패널이 query-agent로만 가면(GPUAU/FE#112) 이 질문을 BE가 대신 받아 주지 않는다.
- 과제 원문 요구: VR200 NVL72는 공개 상태 추적(없다는 것도 결과), 견적 문의는 상태로.
- BE·FE 어디에도 이 상태를 보여 주는 곳이 없다. 기준은 우리가 먼저 정한다.

## 데이터 (12-02 덤프)

공개 상태는 수집 대상(`collection_target`) 단위로 기록된다. 대상 = 사업자 × 모델 × 출처 × 범위(계약).

| 대상 종류 | 예 | 점검 키 | 계약(`contract_filter`) |
| --- | --- | --- | --- |
| 가격 수집 | AWS 온디맨드 API, Nebius 스팟 API | `daily:`·`hourly:` | on_demand·spot·commitment·reservations·reserved_instances·savings_plans |
| 약정 상태 기록 | Nebius 장기 약정 "영업 문의" | `daily:` | commitment |
| 등재 확인 | AWS GetProducts에 GB300이 있는지 | `daily:` | on_demand 또는 없음 |
| 랙 수기 확인(월 1회) | GB300·VR200 NVL72 공개 상태 | `manual-status:` | 없음 |
| 과거 이력 | Wayback·스냅샷·SkyPilot | `wayback:`·`snapshot:`·`history:`·`series:`·`skypilot:` | 여러 가지 |
| 사양 문서 | VM 크기 문서 | `spec:`(product) | 없음 |

공개 상태 값: `public`, `contact_sales`(63), `not_disclosed`(7), `unknown`(+ `not_found` 2,192, `collection_failed` 162, `validation_failed` 20).

## 뷰

한 행 = 사업자 × 모델 × 계약. 추적 대상이 있는 조합만 나온다(없으면 "추적하지 않음").

| 컬럼 | 뜻 |
| --- | --- |
| `provider_name`, `model_name` | |
| `contract_type` | `on_demand` / `spot` / `commitment`(reservations·reserved_instances·savings_plans 포함) / NULL(모델 단위: 랙 수기 확인·등재 확인) |
| `status` | 아래 판정 |
| `listed_offers` | 지금 가격표에 있고 48시간 안에 확인된 오퍼 수(`offer_latest`) |
| `firm_offers` | 그중 확정가 |
| `last_checked_at` | 판정에 쓴 마지막 점검 시각 |
| `status_reason` | 그 점검의 사유(예: "약정가 미공개: 장기 약정 할인은 법인 대상 영업 문의") |
| `source_url` | 그 점검의 근거 출처. `source_evidence`에서 공식(`official`)·1차 확인 우선 |
| `target_scope` | 판정에 쓴 대상 설명(`scope_description`). GB200·GB300처럼 VM과 NVL72 랙이 같이 있을 때 무엇을 본 상태인지 |

판정 순서(위가 우선):

| `status` | 조건 |
| --- | --- |
| `public` | 확정가 오퍼가 지금 가격표에 있음(`listed`·`is_fresh`·`is_firm`·`is_computed`) |
| `estimate_only` | 가격표에 있지만 추정가만(Verda 약정 600개). 추정가는 환산 상태가 `assumption`이라 `is_computed`를 요구하지 않고, 가격이 비어 있으면 뺀다 |
| `contact_sales` · `not_disclosed` · `login_required` | 현재 대상들의 마지막 완료 점검이 이 값 |
| `stale` | 가격표에 있던 오퍼가 48시간 넘게 확인 안 됨(수집 장애) |
| `not_listed` | 마지막 완료 점검이 `not_found`(가격표·API에 없음). 사라진 오퍼는 `offer_disappeared` |
| `public_not_collected` | 점검은 공개라는데 수집된 오퍼가 없음(AWS GB200 랙 Capacity Blocks: 공개가지만 계정 한도로 미수집) |
| `unknown` | 대상은 있는데 완료된 점검이 없음(수집 실패만) |

- 현재 대상 = 점검 키가 `daily:`·`hourly:`·`manual-status:`인 점검이 있는 대상. 과거 이력·사양 대상은 빼서 옛 상태가 섞이지 않게 한다.
- 마지막 완료 점검: 대상마다 `scope_completed`이고 `success`·`not_found`인 것 중 가장 늦은 것을 먼저 고른다. 수집 실패는 뺀다(가격표 상태와 같은 규칙).
- 한 조합에 대상이 여럿이면(예: Azure VR200 = 월 1회 수기 확인 + 매일 등재 확인) 대상별 마지막 점검 중 공개 상태가 확인된 것(`success`)을 `not_found`보다 우선하고, 그 안에서는 가장 늦은 것을 쓴다. "조합의 마지막 점검 하나"로 고르면 매일 도는 등재 확인의 `not_found`가 수기 확인의 비공개를 덮는다(시험 쿼리에서 확인). 비공개라도 더 늦은 공개 점검은 덮지 못한다.
- 계약 NULL 조인은 `IS NOT DISTINCT FROM`으로 한다.
- 계약 NULL 행은 랙 수기 확인·등재 확인만으로 판정한다. 계약 행과 섞지 않는다(예: Nebius GB300 랙은 견적 문의, Nebius B300 온디맨드는 공개).
- 수기 확인은 월 1회라 `last_checked_at`이 오래될 수 있다. 답변이 확인 시각을 밝힌다.
- 현재 키 점검이 하나도 없는 새 대상은 첫 점검 뒤에 나타난다.

시험 쿼리 결과(12-02 덤프, 뷰는 안 만듦, 주요 행만 표에): 74행. public 46, not_listed 8, contact_sales 7, not_disclosed 7, estimate_only 5, public_not_collected 1.

| 사업자 | 모델 | 계약 | status | 근거(사유 요약) |
| --- | --- | --- | --- | --- |
| AWS·Azure·Nebius·Verda | VR200 | (NULL) | not_disclosed | 배포 계획만 발표, 수기 확인 11-18 |
| AWS·Azure | GB300 | (NULL) | not_disclosed | 수기 확인 11-18 |
| Nebius·Verda | GB300 | (NULL) | contact_sales | 랙 단위 가격 견적 문의 |
| Azure | GB300 | on_demand·spot·commitment | not_listed | Retail Prices API에 VM 없음 |
| Nebius | B200·B300·H100·H200 | commitment | contact_sales | 장기 약정 영업 문의 |
| Verda | B200·B300·GB300·H100·H200 | commitment | estimate_only | 공개 할인율 추정가 |
| AWS | GB200 | (NULL) | public_not_collected | Capacity Blocks |
| Oracle | GB300 | on_demand | public | |

## 함께 바꿀 것

| 곳 | 변경 |
| --- | --- |
| `agent_views.sql` | 뷰 추가. 확정 뷰(#26) 변경이라 확인 필요, RDS 적용은 승인 후 `template_admin views` |
| `agent_views.md` | 뷰 절과 예시(VR200 상태, 견적 문의 사업자, 추적 목록) |
| `sqlguard.VIEWS`, `schema_doc.VIEWS`, `prompts.VIEW_NAMES` | 뷰 이름 추가 |
| 라우터 지시문 | 데이터 범위에 "공개 상태(견적 문의·비공개·추적 여부)" 추가. 이 질문은 모델이 없어도 sql |
| 0건 점검(`graph.missing_values`) | 데이터에 없는 모델이면 이 뷰로 "추적 중·비공개"와 "추적 안 함"을 가른다 |
| 평가 | 문항 추가: VR200 상태, Nebius 약정, GB300 공개 사업자, 추적 사업자·모델 목록 |

구현하며 정한 것

- 0건 점검(`graph.disclosure`): 결과가 0건이면 SQL의 모델·사업자·계약 조건으로 공개 상태를 찾아 답변에 "공개 상태(코드 확인)"로 넘긴다. 계약 NULL(모델 단위) 행도 같이 본다. `public` 행은 넘기지 않는다. 공개 상태가 있는 모델·사업자는 "데이터에 없는 값"에서 뺀다.
- 지금 상태를 묻는 뷰(`offer_latest`·`commitment_discount`·`disclosure_status`)를 쓴 SQL에만 붙인다. 변동·사라진 오퍼 0건은 공개 상태와 무관하다(agy 검토). 이력과 지금 가격을 조인한 SQL에는 붙인다. 빼면 "VR200 지난주보다 올랐어?" 0건에서 VR200이 다시 "데이터에 없는 값"이 된다(agy는 빼자고 했지만, 잡음보다 이 오답이 더 나빠서 둠).
- 국가·리전 조건이 있는데 공개 행이 있으면 붙이지 않는다. 0건의 원인이 위치라서다(예: 한국 H100 약정에 Nebius 견적 문의가 붙지 않게, agy 검토).
- 공개 상태 뷰를 `status`로 걸러 0건이 된 SQL에도 붙인다(평가 q40에서 VR200이 "데이터에 없는 값"이 된 사례).
- 출처 노드(`lookup_sources`)는 이 뷰에 붙이지 않는다. 뷰에 근거 링크(`source_url`)가 있다.
- 검증기의 계약 유형 규칙(`MIXED_CONTRACT_VIEWS`)에 넣지 않는다. 가격 컬럼이 없어 상태별 개수를 세는 집계는 막을 이유가 없다.

## BE와 맞출 것 (따로)

BE 대조 검사에서 찾은 숨은 차이 2개(공개 상태로 오퍼 제외, 공개 출처 요건)는 이 뷰가 아니라 `offer_latest` 문제다. BE는 오퍼마다 "마지막 공개 점검 뒤 대상 단위 not_found·비공개 점검 + 그 점검의 공식 근거에 이 오퍼가 명시"로 판정한다(`MarketOfferRepository`의 `d`). 그대로 옮기면 뷰가 크게 복잡해진다. 지금 데이터엔 해당이 없으니 옮기지 않고, BE 대조 검사 스크립트를 레포에 넣어 정기적으로 돌려 차이가 생기면 그때 맞춘다.

## 정한 것 (agy 검토)

1. 계약 NULL(모델 단위) 행은 따로 둔다. 랙 수기 확인과 VM 가격 대상이 섞이지 않게 하고, `target_scope`로 무엇을 본 상태인지 보인다.
2. `estimate_only`는 `public`과 나눈다. 시장 비교는 확정가만 쓴다는 원칙(설명서 공통 규칙)과 맞춘다.
3. 추적하지 않는 조합은 행으로 두지 않는다. 사업자 7 × 모델 7 × 계약 대부분이 `not_tracked`라 노이즈가 크고 오답을 부른다. 설명서에 "행이 없으면 추적 대상이 아님"으로 적는다.


## 부록: 시험 쿼리

구현 때 `agent_views.sql`의 뷰로 옮긴다. 조회만 한다.

```sql
WITH tgt AS (
  SELECT t.target_id, t.scope_description, p.provider_name, g.model_name,
         CASE WHEN t.contract_filter IN ('reservations','reserved_instances','savings_plans','commitment') THEN 'commitment'
              ELSE t.contract_filter END AS contract_type
  FROM public.collection_target t JOIN public.provider p USING (provider_id) JOIN public.gpu_model g USING (gpu_model_id)
  WHERE t.enabled
    AND EXISTS (SELECT 1 FROM public.collection_check c WHERE c.target_id = t.target_id
                AND c.deduplication_key ~ '^(daily|hourly|manual-status):')
),
per_target AS (   -- 대상마다 마지막 완료 점검
  SELECT DISTINCT ON (tg.target_id) tg.target_id, tg.scope_description, tg.provider_name, tg.model_name, tg.contract_type,
         c.check_id, c.disclosure_status, c.processing_status, c.checked_at, c.reason
  FROM tgt tg JOIN public.collection_check c ON c.target_id = tg.target_id
  WHERE c.check_scope = 'target' AND c.scope_completed AND c.processing_status IN ('success','not_found')
    AND c.deduplication_key ~ '^(daily|hourly|manual-status):'
  ORDER BY tg.target_id, c.checked_at DESC, c.check_id DESC
),
last_check AS (   -- 조합 안에서: 공개 상태가 확인된 점검(success)을 not_found보다 우선, 그 안에서는 최신
  SELECT DISTINCT ON (provider_name, model_name, contract_type) *
  FROM per_target
  ORDER BY provider_name, model_name, contract_type, (processing_status = 'success') DESC, checked_at DESC, check_id DESC
),
evidence AS (
  SELECT DISTINCT ON (e.check_id) e.check_id, e.source_url
  FROM public.source_evidence e JOIN last_check l ON l.check_id = e.check_id
  ORDER BY e.check_id, (e.evidence_role = 'official') DESC, e.primary_verified DESC NULLS LAST, e.source_url
),
combo AS (SELECT DISTINCT provider_name, model_name, contract_type FROM tgt),
offers AS (
  SELECT provider_name, model_name, contract_type,
         count(*) FILTER (WHERE listing_status='listed' AND is_fresh AND effective_usd_gpu_hour IS NOT NULL
                                AND (is_computed OR NOT is_firm)) AS listed,  -- 추정가는 환산 상태가 assumption, 가격 없는 건 뺀다
         count(*) FILTER (WHERE listing_status='listed' AND is_fresh AND is_computed AND is_firm) AS firm,
         count(*) FILTER (WHERE listing_status='listed' AND NOT is_fresh) AS stale
  FROM agent.offer_latest GROUP BY 1,2,3
)
SELECT c.provider_name, c.model_name, coalesce(c.contract_type,'(모델)') AS contract,
  CASE WHEN o.firm > 0 THEN 'public'
       WHEN o.listed > 0 THEN 'estimate_only'
       WHEN l.disclosure_status IN ('contact_sales','not_disclosed','login_required') THEN l.disclosure_status
       WHEN o.stale > 0 THEN 'stale'
       WHEN l.processing_status = 'not_found' THEN 'not_listed'
       WHEN l.disclosure_status = 'public' THEN 'public_not_collected'
       ELSE 'unknown' END AS status,
  coalesce(o.listed,0) listed, coalesce(o.firm,0) firm, l.checked_at::date checked, left(l.reason,30) reason,
  left(l.scope_description,30) scope, left(ev.source_url,45) source_url
FROM combo c
LEFT JOIN last_check l ON l.provider_name=c.provider_name AND l.model_name=c.model_name AND l.contract_type IS NOT DISTINCT FROM c.contract_type
LEFT JOIN evidence ev ON ev.check_id = l.check_id
LEFT JOIN offers o ON o.provider_name=c.provider_name AND o.model_name=c.model_name AND o.contract_type IS NOT DISTINCT FROM c.contract_type
ORDER BY 2,1,3;
```
