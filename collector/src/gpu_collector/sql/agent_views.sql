-- 조회용 View (이슈 #26, 2026-11-30 확정). query-agent의 run_query와 대시보드가 원본 테이블 대신 읽는다.
-- 기준은 BE MarketOfferService·MarketOfferRepository와 맞춘다. 로컬(RDS 11-29 덤프)에서 평가 38문항으로 검증했다.
-- 2026-12-02: 공개 상태(disclosure_status) 추가. 가격 뷰 4개는 그대로.
-- 적용: kubectl exec -n u1-3 deploy/query-agent -- python -m app.template_admin views (한 트랜잭션)
-- 되돌리기: DROP SCHEMA agent, agent_internal CASCADE (public 원본 테이블은 건드리지 않는다)

-- agent: run_query가 보는 공개 뷰만 둔다(search_path=agent). 내부용 뷰는 agent_internal.
CREATE SCHEMA IF NOT EXISTS agent;
CREATE SCHEMA IF NOT EXISTS agent_internal;

-- 컬럼이 바뀌어도 적용되게 지우고 다시 만든다(CREATE OR REPLACE는 컬럼을 중간에 넣지 못함).
-- 읽기 전용 역할을 받으면 맨 끝에 GRANT를 추가한다(지우고 다시 만들면 권한도 사라진다).
DROP VIEW IF EXISTS agent.disclosure_status, agent.commitment_discount, agent.price_history,
  agent.offer_disappeared, agent.offer_latest, agent_internal.offer_listing;

-- 0. 오퍼의 가격표 상태 (오퍼·대상당 1행, 내부용)
-- 점검 날짜는 deduplication_key의 날짜(Airflow --date, KST)를 쓴다. 세션 TimeZone에 흔들리지 않는다.
-- 일일 점검('daily:')은 가격표 전체를 보고, 시간별 점검('hourly:')은 바뀐 것만 남긴다.
--   마지막으로 보인 날 = 일일·시간별 성공 점검 중 가장 늦은 날
--   대상의 기준일     = 그 대상의 마지막 완료된 일일 점검(scope_completed, success·not_found). 수집 실패는 빠진다.
CREATE VIEW agent_internal.offer_listing AS
WITH chk AS (
  SELECT c.offer_id, c.target_id, c.check_scope, c.processing_status, c.scope_completed,
         substring(c.deduplication_key FROM '^(?:daily|hourly):(\d{4}-\d{2}-\d{2})')::date AS run_date,
         c.deduplication_key LIKE 'daily:%' AS is_daily
  FROM public.collection_check c
  WHERE c.deduplication_key ~ '^(daily|hourly):'
),
target_last AS (
  SELECT target_id, max(run_date) AS last_daily_date
  FROM chk
  WHERE is_daily AND check_scope = 'target' AND scope_completed AND processing_status IN ('success', 'not_found')
  GROUP BY target_id
),
offer_seen AS (
  SELECT offer_id, target_id, max(run_date) AS last_seen_date, bool_or(is_daily) AS had_daily
  FROM chk
  WHERE check_scope = 'offer' AND processing_status = 'success'
  GROUP BY offer_id, target_id
)
SELECT s.offer_id, s.target_id, s.last_seen_date, t.last_daily_date, s.had_daily,
       (s.last_seen_date >= t.last_daily_date) AS seen_in_latest
FROM offer_seen s JOIN target_last t ON t.target_id = s.target_id;

-- 2. 오퍼별 최신 가격 (오퍼당 1행)
-- 최신 = 성공 점검의 관측 중 가장 늦은 것(BE와 같음). 정정된 관측은 빼고, 적용 시작이 미래인 관측도 뺀다.
-- 환산은 규칙 버전이 하나인 관측만 쓴다(BE와 같음).
CREATE VIEW agent.offer_latest AS
WITH corrected AS (
  SELECT DISTINCT corrects_observation_id AS observation_id
  FROM public.price_observation WHERE corrects_observation_id IS NOT NULL
),
norm AS (
  SELECT pn.observation_id, min(pn.normalization_id) AS normalization_id
  FROM public.price_normalization pn GROUP BY pn.observation_id HAVING count(*) = 1
),
obs AS (
  SELECT o.offer_id, o.observation_id, o.check_id, o.collected_at, c.checked_at, o.price_certainty,
         o.original_currency, o.original_time_unit, o.raw_price_text
  FROM public.price_observation o
  JOIN public.collection_check c ON c.check_id = o.check_id AND c.processing_status = 'success'
  WHERE (o.effective_from IS NULL OR o.effective_from <= now())
    AND NOT EXISTS (SELECT 1 FROM corrected x WHERE x.observation_id = o.observation_id)
),
latest AS (
  SELECT DISTINCT ON (offer_id) * FROM obs ORDER BY offer_id, collected_at DESC, observation_id DESC
),
-- 원화: BE(Spring)와 같은 방식. 최신 USD × 최신 USD→KRW 환율(한국수출입은행, 기준일 ≤ 오늘 KST).
-- 저장된 원화 환산(krw_conversion)은 관측 당시 환율이라 이력(price_history)에만 쓴다.
fx AS (
  SELECT e.rate, e.reference_date
  FROM public.exchange_rate e JOIN public.data_source s ON s.source_id = e.source_id
  WHERE e.base_currency = 'USD' AND e.quote_currency = 'KRW'
    AND e.reference_date <= (now() AT TIME ZONE 'Asia/Seoul')::date
    AND (lower(s.base_url) LIKE '%koreaexim.go.kr%' OR lower(e.source_url) LIKE '%koreaexim.go.kr%')
  ORDER BY e.reference_date DESC, e.collected_at DESC, e.exchange_rate_id DESC
  LIMIT 1
),
listing AS (
  SELECT offer_id, bool_or(seen_in_latest) AS listed, bool_or(had_daily) AS had_daily
  FROM agent_internal.offer_listing GROUP BY offer_id
)
SELECT
  f.offer_id, p.product_id, v.provider_id,
  v.provider_name, v.provider_type,
  g.model_name, g.generation,
  p.system_type, p.service_option, p.gpu_count, p.vram_gb_per_gpu, p.vcpu_count, p.ram_gb,
  p.intra_node_interconnect, p.interconnect_status, p.inter_node_network, p.spec_scope, p.storage_description,
  p.region_code, p.country_code,
  f.contract_type, f.contract_product_type, f.commitment_months, f.payment_option,
  f.minimum_quantity, f.minimum_quantity_unit,
  l.observation_id, l.collected_at, l.checked_at, l.price_certainty,
  l.original_currency, l.original_time_unit, l.raw_price_text,
  pn.effective_usd_gpu_hour, pn.nominal_usd_gpu_hour, pn.result_status, r.rule_version,
  pn.effective_usd_gpu_hour * fx.rate AS effective_krw_gpu_hour,
  pn.nominal_usd_gpu_hour * fx.rate   AS nominal_krw_gpu_hour,
  fx.rate AS krw_per_usd, fx.reference_date AS fx_reference_date,
  s.source_type, s.source_url, s.primary_verified,
  -- 가격표 상태: listed(최신 가격표에 있음) / disappeared(있다가 빠짐) / history_only(과거 백필로만 있음)
  CASE WHEN ls.listed THEN 'listed' WHEN ls.had_daily THEN 'disappeared' ELSE 'history_only' END AS listing_status,
  (l.checked_at >= now() - interval '48 hours')                              AS is_fresh,
  (l.price_certainty = 'firm')                                                AS is_firm,
  (pn.result_status = 'success' AND pn.effective_usd_gpu_hour IS NOT NULL)    AS is_computed,
  -- BE groupKey: 비교 조건이 모두 알려진 오퍼만 같은 조건끼리 비교할 수 있다
  (    nullif(v.provider_type, '') IS NOT NULL AND nullif(p.country_code, '') IS NOT NULL
   AND nullif(p.region_code, '') IS NOT NULL AND nullif(p.system_type, '') IS NOT NULL
   AND nullif(p.service_option, '') IS NOT NULL AND p.gpu_count IS NOT NULL
   AND nullif(f.contract_product_type, '') IS NOT NULL AND nullif(p.intra_node_interconnect, '') IS NOT NULL
   AND lower(concat_ws('|', v.provider_type, p.country_code, p.region_code, p.system_type, p.service_option,
                       f.contract_type, f.contract_product_type, p.intra_node_interconnect)) !~ '(^|\|)(unknown|unconfirmed)(\||$)'
   AND p.interconnect_status = 'confirmed'
   AND (v.provider_type <> 'hyperscaler' OR (p.vcpu_count IS NOT NULL AND p.ram_gb IS NOT NULL))
   AND (f.contract_type <> 'commitment' OR (f.commitment_months IS NOT NULL AND f.payment_option IS NOT NULL))
   AND (f.minimum_quantity IS NULL OR nullif(f.minimum_quantity_unit, '') IS NOT NULL)) AS is_comparable
FROM latest l
JOIN public.offer f     ON f.offer_id = l.offer_id
JOIN public.product p   ON p.product_id = f.product_id
JOIN public.provider v  ON v.provider_id = p.provider_id
JOIN public.gpu_model g ON g.gpu_model_id = p.gpu_model_id
LEFT JOIN norm nm ON nm.observation_id = l.observation_id
LEFT JOIN public.price_normalization pn ON pn.normalization_id = nm.normalization_id
LEFT JOIN public.normalization_rule r ON r.rule_id = pn.rule_id
LEFT JOIN fx ON true  -- 환율이 없어도 행은 남긴다(원화만 NULL)
LEFT JOIN listing ls ON ls.offer_id = l.offer_id
LEFT JOIN LATERAL (
  SELECT ds.source_type, se.source_url, se.primary_verified
  FROM public.source_evidence se JOIN public.data_source ds ON ds.source_id = se.source_id
  WHERE se.check_id = l.check_id AND se.evidence_role IN ('official', 'aggregator')
  ORDER BY (se.evidence_role = 'official') DESC, se.evidence_id
  LIMIT 1
) s ON true;

-- 3. 가격표에서 사라진 오퍼 (오퍼당 1행)
-- 일일 가격표에 한 번이라도 올랐던 오퍼가(had_daily) 어느 대상의 최신 일일 점검에도 없을 때.
-- 과거 백필(Wayback 등)로만 있는 오퍼는 들지 않는다(offer_latest의 listing_status = 'history_only').
CREATE VIEW agent.offer_disappeared AS
WITH d AS (
  SELECT offer_id, max(last_seen_date) AS last_seen_date, max(last_daily_date) AS checked_until
  FROM agent_internal.offer_listing
  GROUP BY offer_id
  HAVING bool_or(had_daily) AND NOT bool_or(seen_in_latest)
)
SELECT d.offer_id, ol.provider_name, ol.model_name, ol.region_code, ol.country_code, ol.gpu_count, ol.system_type,
       ol.contract_type, ol.commitment_months, ol.payment_option,
       d.last_seen_date, d.checked_until,
       ol.effective_usd_gpu_hour AS last_effective_usd_gpu_hour, ol.collected_at AS last_collected_at
FROM d JOIN agent.offer_latest ol ON ol.offer_id = d.offer_id;

-- 4. 가격 이력 (관측당 1행). 변동·추이 질문용.
CREATE VIEW agent.price_history AS
WITH norm AS (
  SELECT pn.observation_id, min(pn.normalization_id) AS normalization_id
  FROM public.price_normalization pn GROUP BY pn.observation_id HAVING count(*) = 1
),
krw AS (
  SELECT DISTINCT ON (kc.normalization_id) kc.normalization_id, kc.effective_krw_gpu_hour, er.reference_date
  FROM public.krw_conversion kc JOIN public.exchange_rate er ON er.exchange_rate_id = kc.exchange_rate_id
  ORDER BY kc.normalization_id, er.reference_date DESC, kc.conversion_id DESC
)
SELECT
  o.observation_id, f.offer_id, p.product_id,
  v.provider_name, g.model_name, p.region_code, p.country_code, p.gpu_count, p.system_type,
  f.contract_type, f.commitment_months, f.payment_option,
  o.collected_at, (o.collected_at AT TIME ZONE 'Asia/Seoul')::date AS collected_date_kst, o.price_certainty,
  pn.effective_usd_gpu_hour, pn.result_status,
  k.effective_krw_gpu_hour, k.reference_date AS fx_reference_date
FROM public.price_observation o
JOIN public.collection_check c ON c.check_id = o.check_id AND c.processing_status = 'success'
JOIN public.offer f     ON f.offer_id = o.offer_id
JOIN public.product p   ON p.product_id = f.product_id
JOIN public.provider v  ON v.provider_id = p.provider_id
JOIN public.gpu_model g ON g.gpu_model_id = p.gpu_model_id
LEFT JOIN norm nm ON nm.observation_id = o.observation_id
LEFT JOIN public.price_normalization pn ON pn.normalization_id = nm.normalization_id
LEFT JOIN krw k ON k.normalization_id = pn.normalization_id
WHERE (o.effective_from IS NULL OR o.effective_from <= now())
  AND NOT EXISTS (SELECT 1 FROM public.price_observation x WHERE x.corrects_observation_id = o.observation_id);

-- 5. 같은 상품의 온디맨드 대비 약정 할인율 (약정 오퍼당 1행). BE 상품 계약 비교(contractDiscountReason)와 같은 규칙.
-- 기준 온디맨드: 그 상품에서 최신 가격 조건(가격표에 있음·48시간·확정가·환산 성공)을 만족하는 것이 정확히 1개.
-- ok 조건: 약정도 최신 가격 조건을 만족하고, 약정 기간·선납 방식이 알려졌고, 최소 수량·단위와 환산 규칙 버전이 기준과 같을 때.
-- scenario: 공개 할인율을 적용한 추정가(estimate). 약정 조건이 알려지고 최소 수량이 같을 때만.
CREATE VIEW agent.commitment_discount AS
WITH ol AS (SELECT * FROM agent.offer_latest),
base_all AS (
  SELECT * FROM ol
  WHERE contract_type = 'on_demand' AND listing_status = 'listed' AND is_fresh AND is_firm AND is_computed
    AND effective_usd_gpu_hour > 0
),
base AS (
  SELECT product_id, count(*) AS n FROM base_all GROUP BY product_id
),
c AS (
  SELECT ol.*,
         coalesce(ol.commitment_months > 0
                  AND ol.payment_option IN ('all_upfront', 'partial_upfront', 'no_upfront'), false) AS known_terms
  FROM ol WHERE ol.contract_type = 'commitment'
)
SELECT
  c.product_id, c.offer_id AS commitment_offer_id, b.offer_id AS on_demand_offer_id,
  c.provider_name, c.model_name, c.region_code, c.country_code, c.gpu_count, c.system_type,
  c.contract_product_type, c.commitment_months, c.payment_option,
  b.effective_usd_gpu_hour AS on_demand_usd_gpu_hour,
  c.effective_usd_gpu_hour AS commitment_usd_gpu_hour,
  CASE WHEN st.status IN ('ok', 'scenario') THEN round(1 - c.effective_usd_gpu_hour / b.effective_usd_gpu_hour, 4) END
    AS discount_rate,
  st.status AS discount_status,
  c.price_certainty AS commitment_price_certainty,
  c.collected_at AS commitment_collected_at
FROM c
LEFT JOIN base n ON n.product_id = c.product_id
LEFT JOIN base_all b ON b.product_id = c.product_id AND n.n = 1
CROSS JOIN LATERAL (
  SELECT (b.minimum_quantity IS NOT DISTINCT FROM c.minimum_quantity
          AND upper(b.minimum_quantity_unit) IS NOT DISTINCT FROM upper(c.minimum_quantity_unit)
          AND (c.minimum_quantity IS NULL OR nullif(c.minimum_quantity_unit, '') IS NOT NULL)) AS same_minimum
) m
CROSS JOIN LATERAL (
  SELECT CASE
    WHEN n.n IS NULL THEN 'base_missing'
    WHEN n.n > 1 THEN 'base_ambiguous'
    WHEN c.listing_status <> 'listed' THEN 'not_listed'
    WHEN NOT c.is_fresh THEN 'stale'
    WHEN c.price_certainty = 'estimate' THEN
      CASE WHEN c.known_terms AND m.same_minimum AND c.effective_usd_gpu_hour IS NOT NULL
           THEN 'scenario' ELSE 'not_comparable' END
    WHEN NOT (c.is_firm AND c.is_computed) THEN 'price_unavailable'
    WHEN NOT c.known_terms OR NOT m.same_minimum
         OR nullif(b.rule_version, '') IS NULL OR b.rule_version IS DISTINCT FROM c.rule_version THEN 'not_comparable'
    ELSE 'ok'
  END AS status
) st;

-- 6. 공개 상태 (사업자 × 모델 × 계약당 1행). 가격이 없는 이유(견적 문의·비공개·가격표에 없음)와 추적 여부.
-- 설계: docs/query-agent-disclosure-view-design.md. 추적 대상(collection_target)이 있는 조합만 나온다.
-- 계약: reservations·reserved_instances·savings_plans는 commitment로 묶는다. NULL = 모델 단위(랙 수기 확인·등재 확인).
-- 현재 대상 = 일일·시간별·수기 확인(manual-status) 점검이 있는 대상. 과거 이력·사양 대상은 옛 상태가 섞여 뺀다.
-- 대상마다 마지막 완료 점검(success·not_found, 수집 실패 제외)을 고르고, 한 조합에 대상이 여럿이면
-- 공개 상태가 확인된 점검(success)을 not_found보다 우선한다(매일 등재 확인의 not_found가 월 1회 수기 확인을 덮지 않게).
CREATE VIEW agent.disclosure_status AS
WITH tgt AS (
  SELECT t.target_id, t.scope_description, p.provider_name, g.model_name,
         CASE WHEN t.contract_filter IN ('reservations', 'reserved_instances', 'savings_plans', 'commitment') THEN 'commitment'
              ELSE t.contract_filter END AS contract_type
  FROM public.collection_target t
  JOIN public.provider p  ON p.provider_id = t.provider_id
  JOIN public.gpu_model g ON g.gpu_model_id = t.gpu_model_id
  WHERE t.enabled
    AND EXISTS (SELECT 1 FROM public.collection_check c
                WHERE c.target_id = t.target_id AND c.deduplication_key ~ '^(daily|hourly|manual-status):')
),
per_target AS (
  SELECT DISTINCT ON (tg.target_id) tg.target_id, tg.scope_description, tg.provider_name, tg.model_name, tg.contract_type,
         c.check_id, c.disclosure_status, c.processing_status, c.checked_at, c.reason
  FROM tgt tg JOIN public.collection_check c ON c.target_id = tg.target_id
  WHERE c.check_scope = 'target' AND c.scope_completed AND c.processing_status IN ('success', 'not_found')
    AND c.deduplication_key ~ '^(daily|hourly|manual-status):'
  ORDER BY tg.target_id, c.checked_at DESC, c.check_id DESC
),
last_check AS (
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
         -- 추정가는 환산 상태가 assumption이라 is_computed를 요구하지 않는다. 가격이 비면 뺀다
         count(*) FILTER (WHERE listing_status = 'listed' AND is_fresh AND effective_usd_gpu_hour IS NOT NULL
                            AND (is_computed OR NOT is_firm)) AS listed,
         count(*) FILTER (WHERE listing_status = 'listed' AND is_fresh AND is_firm AND is_computed) AS firm,
         count(*) FILTER (WHERE listing_status = 'listed' AND NOT is_fresh) AS stale
  FROM agent.offer_latest GROUP BY provider_name, model_name, contract_type
)
SELECT
  c.provider_name, c.model_name, c.contract_type,
  CASE WHEN o.firm > 0 THEN 'public'
       WHEN o.listed > 0 THEN 'estimate_only'
       WHEN l.disclosure_status IN ('contact_sales', 'not_disclosed', 'login_required') THEN l.disclosure_status
       WHEN o.stale > 0 THEN 'stale'
       WHEN l.processing_status = 'not_found' THEN 'not_listed'
       WHEN l.disclosure_status = 'public' THEN 'public_not_collected'
       ELSE 'unknown' END AS status,
  coalesce(o.listed, 0) AS listed_offers,
  coalesce(o.firm, 0)   AS firm_offers,
  l.checked_at          AS last_checked_at,
  l.reason              AS status_reason,
  ev.source_url,
  l.scope_description   AS target_scope
FROM combo c
LEFT JOIN last_check l ON l.provider_name = c.provider_name AND l.model_name = c.model_name
                      AND l.contract_type IS NOT DISTINCT FROM c.contract_type
LEFT JOIN evidence ev  ON ev.check_id = l.check_id
LEFT JOIN offers o     ON o.provider_name = c.provider_name AND o.model_name = c.model_name
                      AND o.contract_type IS NOT DISTINCT FROM c.contract_type;
