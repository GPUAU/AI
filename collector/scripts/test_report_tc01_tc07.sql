-- 테스트·결함 조치 결과서 TC-01(FR-01)·TC-07(NFR-01) 운영 DB 확인 쿼리. 읽기 전용이다.
--
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f collector/scripts/test_report_tc01_tc07.sql
--   (운영 RDS는 사설이라 EKS airflow-scheduler Pod 안에서:
--    kubectl -n u1-3 exec -i deploy/airflow-scheduler -c scheduler -- sh -c 'psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f -' < collector/scripts/test_report_tc01_tc07.sql)
--
-- 날짜는 KST 기준. 결과 표를 그대로 결과서 TC-01·TC-07 '실제 결과'에 옮긴다.
BEGIN TRANSACTION READ ONLY;
SET LOCAL TIME ZONE 'Asia/Seoul';
\pset footer off

\echo '=== TC-01-1 공급사별 최근 7일 일별 가격 관측 수 (0이면 그날 수집 성공 없음) ==='
WITH days AS (SELECT d::date AS day FROM generate_series(current_date - 6, current_date, interval '1 day') d),
obs AS (
    SELECT pr.provider_id, ob.collected_at::date AS day, count(*) AS n
    FROM price_observation ob
    JOIN offer o USING (offer_id)
    JOIN product p USING (product_id)
    JOIN provider pr ON pr.provider_id = p.provider_id
    WHERE ob.collected_at >= current_date - 6
    GROUP BY 1, 2
)
SELECT pr.provider_name AS 공급사,
       string_agg(to_char(d.day, 'MM-DD') || '=' || coalesce(obs.n, 0), '  ' ORDER BY d.day) AS 일별_관측수,
       count(*) FILTER (WHERE coalesce(obs.n, 0) > 0) AS 성공일수_7일중
FROM provider pr CROSS JOIN days d
LEFT JOIN obs ON obs.provider_id = pr.provider_id AND obs.day = d.day
GROUP BY pr.provider_name
ORDER BY pr.provider_name;

\echo '=== TC-01-1 판정: 7일 모두 성공한 공급사 수 (기준: 3곳 이상) ==='
WITH daily AS (
    SELECT p.provider_id, ob.collected_at::date AS day
    FROM price_observation ob JOIN offer o USING (offer_id) JOIN product p USING (product_id)
    WHERE ob.collected_at >= current_date - 6
    GROUP BY 1, 2
)
SELECT count(*) AS 매일_성공_공급사수,
       CASE WHEN count(*) >= 3 THEN 'Pass' ELSE 'Fail' END AS 판정
FROM (SELECT provider_id FROM daily GROUP BY provider_id HAVING count(DISTINCT day) = 7) t;

\echo '=== TC-01-2 출처 대조 표본: 공급사별 최근 관측 3건 (원문 가격·환산 단가·출처 URL을 가격 페이지와 직접 대조) ==='
SELECT 공급사, 모델, 상품, 계약, 원문가격, usd_gpu_시간, 수집시각, 출처
FROM (
    SELECT pr.provider_name AS 공급사, g.model_name AS 모델, p.original_product_name AS 상품,
           o.contract_type || coalesce('/' || o.commitment_months || 'm', '') AS 계약,
           ob.raw_price_text AS 원문가격, round(n.effective_usd_gpu_hour, 4) AS usd_gpu_시간,
           to_char(ob.collected_at, 'MM-DD HH24:MI') AS 수집시각,
           (SELECT se.source_url FROM source_evidence se WHERE se.check_id = ob.check_id ORDER BY se.evidence_id LIMIT 1) AS 출처,
           row_number() OVER (PARTITION BY pr.provider_id ORDER BY ob.collected_at DESC, ob.observation_id DESC) AS rn
    FROM price_observation ob
    JOIN offer o USING (offer_id) JOIN product p USING (product_id)
    JOIN provider pr ON pr.provider_id = p.provider_id
    JOIN gpu_model g ON g.gpu_model_id = p.gpu_model_id
    LEFT JOIN price_normalization n ON n.observation_id = ob.observation_id AND n.result_status = 'success'
) t
WHERE rn <= 3
ORDER BY 공급사, 수집시각 DESC;

\echo '=== TC-01-3 / TC-07-1 가격 관측의 수집 시각·출처 URL 누락 (기준: 누락 0건, 100%) ==='
SELECT count(*) AS 가격관측_전체,
       count(*) FILTER (WHERE ob.collected_at IS NULL) AS 수집시각_누락,
       count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM source_evidence se
                                          WHERE se.check_id = ob.check_id AND nullif(btrim(se.source_url), '') IS NOT NULL)) AS "출처URL_누락",
       count(*) FILTER (WHERE ob.raw_price_text IS NULL) AS 원문가격_없음_참고
FROM price_observation ob;

\echo '=== TC-07-2 환산 결과의 규칙 버전·계산 입력, 원화 환산의 환율 근거 누락 (기준: 0건) ==='
SELECT 'USD/GPU·시간 환산' AS 구분, count(*) AS 전체,
       count(*) FILTER (WHERE r.rule_version IS NULL) AS 규칙버전_누락,
       count(*) FILTER (WHERE n.calculation_inputs = '{}'::jsonb) AS 계산입력_비어있음
FROM price_normalization n LEFT JOIN normalization_rule r USING (rule_id)
UNION ALL
SELECT '원화 환산', count(*),
       count(*) FILTER (WHERE e.exchange_rate_id IS NULL),
       count(*) FILTER (WHERE e.source_url IS NULL OR e.collected_at IS NULL)
FROM krw_conversion k LEFT JOIN exchange_rate e USING (exchange_rate_id);

\echo '=== TC-07-3 관측은 고치거나 지우지 않음: 추가 전용 트리거와 정정 기록 ==='
SELECT (SELECT count(*) FROM pg_trigger WHERE tgname = 'price_observation_append_only' AND NOT tgisinternal) AS 추가전용_트리거,
       (SELECT count(*) FROM price_observation WHERE corrects_observation_id IS NOT NULL) AS 정정_관측수;

ROLLBACK;
