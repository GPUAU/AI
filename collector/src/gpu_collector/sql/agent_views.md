# agent 스키마 설명서 (LLM용)

query-agent가 SQL을 만들 때 읽는 설명서. 뷰 정의는 `agent_views.sql`.
스키마 노드는 "뷰 목록"만 보고 뷰를 고르고, SQL 생성 노드는 고른 뷰의 절을 받는다.

## 뷰 목록

| 뷰 | 한 행 | 이런 질문에 | 주요 컬럼 | 이어 붙일 키 |
| --- | --- | --- | --- | --- |
| `agent.offer_latest` | 오퍼(상품 × 계약 조건) 하나의 최신 가격 | 지금 가격, 최저가 사업자, 가격 분포, 사업자·국가 비교, 상품 사양(vCPU·RAM·VRAM 등), 가격 출처 | provider_name, model_name, country_code, contract_type, effective_usd_gpu_hour, effective_krw_gpu_hour | offer_id, product_id |
| `agent.price_history` | 가격 관측 1건 | 지난주·지난달 대비 변동, 추이 | provider_name, model_name, country_code, contract_type, collected_date_kst, effective_usd_gpu_hour | offer_id, product_id |
| `agent.offer_disappeared` | 최신 가격표에서 빠진 오퍼 | 가격표에서 빠진 상품 | provider_name, model_name, country_code, contract_type, last_seen_date | offer_id |
| `agent.commitment_discount` | 약정 오퍼 하나와 같은 상품의 온디맨드 비교 | 약정 할인율, 온디맨드 → 장기계약 환산. 할인율·약정가가 "공개됐는지"·"왜 없는지"는 `disclosure_status` | provider_name, model_name, country_code, commitment_months, payment_option, discount_rate, discount_status | product_id, commitment_offer_id |
| `agent.disclosure_status` | 사업자 × 모델 × 계약의 공개 상태 | 가격·약정가·할인율의 공개 여부("비공개야?", "왜 없어?", 견적 문의·가격표에 없음), 추적하는 사업자·모델 목록, VR200·GB300 랙 상태. 가격·가격 출처는 없다 | provider_name, model_name, contract_type, status, last_checked_at, status_reason, source_url | provider_name, model_name, contract_type |

- 가격 뷰 4개는 사업자·모델·국가 컬럼이 있어 대부분 혼자 답할 수 있다. `commitment_discount`는 약정만 담아 `contract_type` 컬럼이 없다(약정 조건은 `commitment_months`·`payment_option`). 이어 붙이는 건 한 질문에 두 종류(예: 지금 가격과 변동)가 필요할 때만.

## 공통 규칙

**가격 단위**
- 모든 가격은 GPU 1장·1시간 기준이다(`*_gpu_hour`). GPU 수로 다시 나누지 않는다. "GPU당"은 이 단위를 말하는 것이지 1장 구성(`gpu_count = 1`)으로 거르라는 뜻이 아니다.
- 기본은 실효가 `effective_*`(선납금·약정 총액을 반영한 값)다. 명목가 `nominal_*`는 약정에서 대부분 비어 있다.
- 월 비용은 GPU당 시간 가격 × 730시간으로 계산한다(수집 데이터의 환산 규칙과 같은 기준). 답할 때 "월 730시간 기준"이라고 밝힌다.

**지금 가격을 물으면 이 조건을 붙인다**
```sql
listing_status = 'listed' AND is_fresh AND is_firm AND is_computed
```
- `listing_status`: `listed`(최신 가격표에 있음) / `disappeared`(있다가 빠짐) / `history_only`(과거 기록으로만 있음)
- `is_fresh`: 48시간 안에 확인된 가격 / `is_firm`: 확정가 / `is_computed`: USD/GPU·시간 환산 성공

**이력에서 가격을 쓸 때 붙이는 조건** (`price_history`)
```sql
price_certainty = 'firm' AND result_status = 'success' AND effective_usd_gpu_hour IS NOT NULL
```

**추정가와 확정가를 섞지 않는다**
- `price_certainty = 'estimate'`는 공개 할인율을 적용해 계산한 추정가다(Verda 약정 등). 확정가(`firm`)와 같이 평균 내지 않는다. 쓸 때는 "추정"이라고 밝힌다.

**집계할 때**
- 같은 상품이 GPU 1·2·4·8개 구성으로 GPU당 가격이 같은 행이 여러 개 있다. 그대로 평균 내면 구성이 많은 사업자로 쏠린다. **사업자별 최저가를 먼저 뽑고** 그 값들로 최소·중앙값·최대를 낸다(BE 시장가와 같은 방식).
- 계약 유형이 섞이면 가격 의미가 달라진다. `offer_latest`·`price_history`를 집계할 때는 `contract_type = '…'`로 하나를 고르거나 `GROUP BY contract_type`으로 나눈다(`IS NOT NULL`·여러 값 `IN`은 안 됨). 검증기가 막는다.
- 약정은 기간(`commitment_months`)과 선납 방식(`payment_option`)마다 가격·할인율이 다르다. 약정을 집계할 때는 둘 다 WHERE나 GROUP BY에 넣는다.
- 평균·최솟값·할인율 같은 계산은 SQL 안에서 끝낸다.

**SQL 작성 제약(검증기가 막는다)**
- SELECT 한 문장. 위 5개 뷰와 그 안에서 만든 CTE만 쓴다.
- 조인은 `JOIN … ON`/`USING`만. `FROM a, b`·`CROSS JOIN`·`NATURAL JOIN`은 안 된다.
- 함수는 집계·윈도·숫자·기본 문자·날짜 함수만. `generate_series` 같은 FROM 절 함수, `(식).이름` 표기는 안 된다.

**사업자 비교 범위**
- `region_code`는 사업자 고유 이름(`us-east-1`, `eu-north1`, `CANADA-1`, AWS 스팟은 `use1-az3` 같은 가용영역 ID)이라 사업자끼리 같은 값이 없다. 사업자를 비교할 때는 `country_code`(ISO 국가 코드)로 묶는다.
- `contract_product_type`, `intra_node_interconnect`, `spec_scope`, `storage_description`, `inter_node_network`는 사업자마다 표기가 다른 자유 텍스트다. 묶는 기준으로 쓰지 않는다. 보여 줄 때만 쓴다.
- Oracle은 리전 구분 없는 단일 가격이라 `region_code`·`country_code`가 NULL이다. 국가 비교에서는 빠지므로, 포함하려면 따로 "리전 공통"으로 밝힌다.

**원화**
- `offer_latest`의 원화는 최신 USD × 최신 USD→KRW 환율(한국수출입은행)이다. 답할 때 `fx_reference_date`(환율 기준일)를 같이 말한다.
- `price_history`의 원화는 관측 당시 환율로 저장된 값이다. 주말·공휴일 관측은 다음 영업일 환율이 들어올 때까지 비어 있을 수 있다.

**날짜**
- 시각 컬럼은 UTC(`timestamptz`)다. "오늘·지난주"는 KST로 계산한다: `(now() AT TIME ZONE 'Asia/Seoul')::date`.
- `price_history.collected_date_kst`는 이미 KST 날짜다.

**값 목록**

| 컬럼 | 값 |
| --- | --- |
| provider_name | AWS, Azure, Oracle, Scaleway, Nebius, Verda, Hyperstack |
| provider_type | `hyperscaler`(종합 클라우드), `gpu_specialist`(GPU 특화) |
| model_name | H100, H200, B200, B300, GB200, GB300, VR200 (세대: H100·H200=Hopper, B200·GB200=Blackwell, B300·GB300=Blackwell Ultra, VR200=Vera Rubin). VR200은 아직 가격 관측이 없다(공개 상태는 `disclosure_status`) |
| contract_type | `on_demand`, `spot`, `commitment`(약정) |
| commitment_months | 1, 3, 6, 12, 24, 36, 60 ("3년" = 36). 온디맨드·스팟은 NULL |
| payment_option | `all_upfront`(전액 선납), `partial_upfront`(일부 선납), `no_upfront`(선납 없음), NULL(모름) |
| system_type | `instance`(가상 인스턴스), `node`(베어메탈 노드) |
| service_option | `standard`, `confidential`(기밀 컴퓨팅) |
| gpu_count | 1, 2, 4, 8. 모르면 NULL(Hyperstack 일부) |
| price_certainty | `firm`(확정가), `estimate`(추정가) |
| source_type | `official_api`, `official_page`, `aggregator`(제3자 저장본, 예: Wayback) |

## agent.offer_latest

오퍼 하나의 최신 가격. 오퍼 = 상품(사업자 × 모델 × 구성 × 리전) × 계약 조건.

| 컬럼 | 뜻 |
| --- | --- |
| offer_id, product_id, provider_id | 식별자 |
| provider_name, provider_type | 사업자, 사업자 유형 |
| model_name, generation | GPU 모델, 세대 |
| system_type, service_option, gpu_count | 구성 |
| vram_gb_per_gpu, vcpu_count, ram_gb | GPU당 VRAM, 인스턴스 vCPU·RAM |
| intra_node_interconnect, interconnect_status, inter_node_network, spec_scope, storage_description | 사양 설명(자유 텍스트, 표시용) |
| region_code, country_code | 사업자 리전 이름, ISO 국가 코드 |
| contract_type, contract_product_type | 계약 유형(값 목록 참고), 사업자 상품명(표시용) |
| commitment_months, payment_option | 약정 기간(개월), 선납 방식 |
| minimum_quantity, minimum_quantity_unit | 최소 계약 수량 |
| observation_id, collected_at, checked_at | 최신 관측, 수집 시각, 확인 시각 |
| price_certainty, result_status, rule_version | 가격 확실성, 환산 결과(`success`·`assumption`·`not_computable`), 환산 규칙 |
| original_currency, original_time_unit, raw_price_text | 원본 통화·단위·원문 |
| effective_usd_gpu_hour, nominal_usd_gpu_hour | USD/GPU·시간 실효가, 명목가 |
| effective_krw_gpu_hour, nominal_krw_gpu_hour, krw_per_usd, fx_reference_date | 원화 가격, 쓴 환율, 환율 기준일 |
| source_type, source_url, primary_verified | 지금 가격의 출처 종류·수집 주소(API·문서 원본. 출처를 물으면 `listing_status = 'listed'`인 오퍼의 DISTINCT 출처). 제3자 저장본이면 공식 값과 같은지(true 같음 / false 그 사이 바뀜 / NULL 대조 불가) |
| listing_status, is_fresh, is_firm, is_computed | 공통 규칙 참고 |
| is_comparable | BE 시장 비교의 조건이 모두 알려진 오퍼. BE 화면과 같은 기준으로 비교할 때만 쓴다 |

## agent.price_history

가격 관측 1건. 일일 수집은 하루 1번, 스팟과 Verda는 1시간마다 바뀐 가격이 쌓인다.

| 컬럼 | 뜻 |
| --- | --- |
| observation_id, offer_id, product_id | 식별자 |
| provider_name, model_name, region_code, country_code, gpu_count, system_type | 상품 |
| contract_type, commitment_months, payment_option | 계약 |
| collected_at, collected_date_kst | 수집 시각(UTC), 수집 날짜(KST) |
| price_certainty, result_status | 확정가 여부, 환산 결과 |
| effective_usd_gpu_hour | USD/GPU·시간 실효가 |
| effective_krw_gpu_hour, fx_reference_date | 관측 당시 환율로 저장된 원화와 그 환율 기준일 |

- 변동은 오퍼별로 이전 관측과 비교한다: `lag(effective_usd_gpu_hour) OVER (PARTITION BY offer_id ORDER BY ...)`. 사업자 최저가끼리 비교하면 상품 구성이 바뀐 것이 가격 변동처럼 보인다.
- 스팟은 1시간마다 관측된다. 변동 횟수는 오퍼·날짜별 마지막 관측으로 하루 단위로 센다(아래 예시).
- "N일 전 가격"은 N일 전 날짜 이하의 마지막 관측이다. 그날 딱 맞는 관측이 없는 오퍼가 많아 당일로 거르면 빠진다.
- `price_history`는 한 질문에서 한 번만 읽는다. 모델·계약 조건으로 한 번 걸러 CTE로 두고, 과거·현재는 그 CTE에서 나눈다. 뷰라서 두 번 읽으면 시간 제한(5초)을 넘기기 쉽다.
- `lag()`는 기간 조건을 걸기 전에 계산하고, 기간 조건은 바깥에서 건다. 안쪽에서 걸면 기간 첫날의 변동이 빠진다.
- 스팟은 1시간마다 작게 바뀌어 관측이 많다. "지난주 대비"처럼 하루 단위로 볼 때는 오퍼·날짜별 마지막 관측을 먼저 고른다. 스팟과 온디맨드는 나눠서 보여 준다.

## agent.offer_disappeared

최신 가격표에서 빠진 오퍼. 일일 가격표에 올랐던 오퍼가 각 수집 대상의 마지막 일일 점검에서 보이지 않을 때 들어간다. 수집 실패는 판정에서 빠진다.

| 컬럼 | 뜻 |
| --- | --- |
| offer_id, provider_name, model_name, region_code, country_code, gpu_count, system_type | 오퍼 |
| contract_type, commitment_months, payment_option | 계약 |
| last_seen_date | 마지막으로 보인 날(KST) |
| checked_until | 빠진 것을 확인한 마지막 일일 점검 날짜(KST) |
| last_effective_usd_gpu_hour, last_collected_at | 마지막 가격과 그 수집 시각 |

- 단종 여부는 알 수 없다. "가격표에서 빠졌다"까지만 답한다.
- "최근 7일 안에 빠진" = 마지막으로 보인 날이 8일 안: `last_seen_date >= 오늘 - 8`.

## agent.commitment_discount

약정 오퍼 하나를 같은 상품의 온디맨드와 비교한 할인율. 규칙은 BE 상품 계약 비교와 같다.

| 컬럼 | 뜻 |
| --- | --- |
| product_id, commitment_offer_id, on_demand_offer_id | 식별자 |
| provider_name, model_name, region_code, country_code, gpu_count, system_type | 상품 |
| contract_product_type, commitment_months, payment_option | 약정 조건 |
| on_demand_usd_gpu_hour, commitment_usd_gpu_hour | 기준 온디맨드 가격, 약정 가격 |
| discount_rate | 할인율(0.25 = 25%). `discount_status`가 `ok`·`scenario`일 때만 값이 있다 |
| discount_status | 아래 표 |
| commitment_price_certainty, commitment_collected_at | 약정 가격의 확실성, 수집 시각 |

| discount_status | 뜻 |
| --- | --- |
| `ok` | 확정 할인율 |
| `scenario` | 공개 할인율을 적용한 추정가 기준. "추정"이라고 밝힌다 |
| `base_missing` | 비교할 온디맨드 가격이 없음 |
| `base_ambiguous` | 온디맨드 가격이 2개 이상이라 기준을 못 정함 |
| `not_listed`, `stale`, `price_unavailable` | 약정 가격이 가격표에 없음, 오래됨, 환산 불가 |
| `not_comparable` | 약정 기간·선납 방식을 모르거나 최소 수량·환산 규칙이 달라 비교할 수 없음 |

- 할인율을 물으면 `discount_status IN ('ok', 'scenario')`로 고르고 `discount_status`로 나눠서 보여 준다(확정과 추정을 섞지 않는다). "확정"만 물으면 `ok`만.
- 할인율은 선납 방식마다 다르다. 평균을 낼 때는 `payment_option`별로 나눈다.

## agent.disclosure_status

사업자 × 모델 × 계약의 공개 상태. 가격이 없는 이유와 추적 여부를 답한다. 가격은 없다(가격은 `offer_latest`).
추적 대상이 있는 조합만 나온다. **행이 없으면 추적하지 않는 조합**이다.

| 컬럼 | 뜻 |
| --- | --- |
| provider_name, model_name | 사업자, 모델 |
| contract_type | `on_demand`, `spot`, `commitment`, NULL(모델 단위: NVL72 랙 수기 확인·가격표 등재 확인) |
| status | 아래 표 |
| listed_offers, firm_offers | 지금 가격표에 있는 오퍼 수(48시간 안 확인), 그중 확정가 |
| last_checked_at | 상태를 판정한 마지막 점검 시각. 랙 수기 확인은 월 1회라 오래될 수 있다 |
| status_reason | 그 점검의 사유(예: "장기 약정 할인은 법인 대상 영업 문의") |
| source_url | 공개 상태를 판정한 점검의 근거 링크(공식 우선). 가격 출처는 `offer_latest.source_url` |
| target_scope | 무엇을 본 상태인지(VM인지 NVL72 랙인지) |

| status | 뜻 |
| --- | --- |
| `public` | 확정가가 지금 가격표에 있음 |
| `estimate_only` | 추정가만 있음(공개 할인율 적용, Verda 약정) |
| `contact_sales` | 견적 문의 |
| `not_disclosed` | 비공개(발표만 있고 가격 없음) |
| `login_required` | 로그인해야 보임 |
| `stale` | 가격표에 있던 가격이 48시간 넘게 확인되지 않음(수집 지연) |
| `not_listed` | 가격표·가격 API에 없음 |
| `public_not_collected` | 공개됐지만 수집하지 못함 |
| `unknown` | 추적하지만 완료된 점검이 없음 |

- 계약 NULL 행은 모델 단위 상태다. GB300 랙은 견적 문의인데 같은 사업자의 GB300 VM은 공개일 수 있다. 섞지 않고 `target_scope`로 구분해 보여 준다.
- "VR200 가격", "VR200 가격 공개한 곳 있어?"처럼 모델 상태를 물으면 계약·`status` 조건 없이 그 모델의 행을 모두 본다. 공개한 곳이 없다는 것도 답이다.

## 예시

질문: 미국에서 H100 온디맨드를 가장 싸게 파는 곳은?
```sql
WITH cur AS (
  SELECT * FROM agent.offer_latest
  WHERE listing_status = 'listed' AND is_fresh AND is_firm AND is_computed
    AND model_name = 'H100' AND contract_type = 'on_demand' AND country_code = 'US'
), rep AS (
  SELECT provider_name, min(effective_usd_gpu_hour) AS usd FROM cur GROUP BY provider_name
)
SELECT provider_name, round(usd, 2) AS usd_gpu_hour FROM rep ORDER BY usd;
```

질문: 지난 일주일 B200 가격은 얼마나 바뀌었나?
```sql
WITH daily AS (            -- 오퍼·날짜별 마지막 관측(스팟의 시간별 변동을 하루 단위로)
  SELECT DISTINCT ON (offer_id, collected_date_kst)
         offer_id, provider_name, country_code, contract_type, collected_date_kst, effective_usd_gpu_hour
  FROM agent.price_history
  WHERE model_name = 'B200' AND price_certainty = 'firm' AND result_status = 'success'
    AND effective_usd_gpu_hour IS NOT NULL
  ORDER BY offer_id, collected_date_kst, collected_at DESC
), d AS (                  -- lag()는 기간 조건 전에 계산
  SELECT *, lag(effective_usd_gpu_hour) OVER (PARTITION BY offer_id ORDER BY collected_date_kst) AS prev_usd
  FROM daily
)
SELECT contract_type, count(*) AS changes,
       round(avg((effective_usd_gpu_hour / prev_usd - 1) * 100), 2) AS avg_change_pct
FROM d
WHERE prev_usd IS NOT NULL AND prev_usd <> effective_usd_gpu_hour
  AND collected_date_kst >= (now() AT TIME ZONE 'Asia/Seoul')::date - 7
GROUP BY contract_type ORDER BY contract_type;
```

질문: 사업자별 3년 약정 확정 할인율은?
```sql
SELECT provider_name, payment_option, count(*) AS offers, round(avg(discount_rate) * 100, 1) AS avg_discount_pct
FROM agent.commitment_discount
WHERE commitment_months = 36 AND discount_status = 'ok'
GROUP BY provider_name, payment_option ORDER BY provider_name, avg_discount_pct DESC;
```

질문: 지난주 이후 가격표에서 빠진 상품은?
```sql
SELECT provider_name, model_name, country_code, contract_type, last_seen_date
FROM agent.offer_disappeared
WHERE last_seen_date >= (now() AT TIME ZONE 'Asia/Seoul')::date - 8
ORDER BY last_seen_date DESC;
```

질문: VR200 가격 공개됐어?
```sql
SELECT provider_name, contract_type, status, last_checked_at, status_reason, source_url
FROM agent.disclosure_status
WHERE model_name = 'VR200'
ORDER BY provider_name, contract_type NULLS FIRST;
```
