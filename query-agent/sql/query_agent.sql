-- query-agent 쿼리 템플릿 저장소. agent 스키마(LLM이 조회하는 공개 뷰)와 나눈다.
-- run_query는 search_path=agent에 공개 뷰 4개만 허용하므로 LLM이 이 테이블을 읽지 못한다.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS query_agent;

CREATE TABLE IF NOT EXISTS query_agent.sql_template (
  id              bigserial PRIMARY KEY,
  question        text NOT NULL,          -- 처음 저장된 질문(다시 쓴 질문)
  question_masked text NOT NULL,          -- 값을 빈칸으로 바꾼 질문. 이것을 임베딩한다
  embedding       vector NOT NULL,        -- 차원은 모델마다 달라 고정하지 않는다(템플릿이 적어 색인 없이 검색)
  embedding_model text NOT NULL,          -- 검색은 같은 모델로 만든 벡터끼리만
  sql_template    text NOT NULL,          -- 값을 :model 같은 자리표시자로 비운 SQL
  views           text[] NOT NULL,
  key_conditions  jsonb NOT NULL,         -- 벡터로 구분 안 되는 조건(계약 유형·통화). 같아야 맞음
  sql_hash        text NOT NULL UNIQUE,   -- pglast fingerprint(값과 무관한 구조 해시)
  status          text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
  example_sql     text,                   -- 저장할 때 실제로 실행된 SQL(승인할 때 확인용)
  created_at      timestamptz NOT NULL DEFAULT now(),
  reviewed_at     timestamptz
);
