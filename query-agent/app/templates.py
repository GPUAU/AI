"""쿼리 템플릿 저장소: 값 가림, 임베딩, 검색·저장. MCP 서버가 쓴다(설계 문서 "쿼리 템플릿").

검색 순서: 질문의 값을 빈칸으로 → 임베딩 → approved 템플릿과 코사인 유사도 → 기준값 이상이고 key_conditions가 같은 것.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from pglast.parser import ParseError, fingerprint
from psycopg_pool import AsyncConnectionPool

from .sqlguard import PLACEHOLDER

COUNTRIES = {  # 질문에 나오는 국가 이름(+ ISO 코드) → 빈칸
    "미국": "US", "한국": "KR", "국내": "KR", "영국": "GB", "일본": "JP", "독일": "DE", "프랑스": "FR",
    "캐나다": "CA", "네덜란드": "NL", "스웨덴": "SE", "핀란드": "FI", "아일랜드": "IE", "인도": "IN",
    "싱가포르": "SG", "호주": "AU", "브라질": "BR", "이스라엘": "IL", "아이슬란드": "IS", "노르웨이": "NO",
}
ISO_CODES = sorted(set(COUNTRIES.values()) - {"IN", "IS", "NO"})  # 영어 낱말과 겹치는 코드는 이름으로만
NUMBER_UNITS = [  # (패턴, 빈칸). 앞에서부터 바꾼다
    # 리전 코드: us-east-1, eu-north1, CANADA-1, use1-az3 (숫자가 들어 있고 하이픈으로 이어진 낱말)
    (r"(?<![A-Za-z0-9-])(?=[A-Za-z0-9-]*\d)[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+(?![A-Za-z0-9-])", "{region}"),
    (r"\d+(?:\.\d+)?\s*년", "{months}"),
    (r"\d+\s*(?:개월|달)", "{months}"),
    (r"(?<![가-힣])(?:한|두|세|여섯)\s*달", "{months}"),  # 앞이 한글이면 낱말 일부("가능한 달")
    (r"\d+\s*(?:장|gpu|GPU)", "{gpu_count}"),
    (r"\d+\s*(?:일|주)", "{days}"),
    (r"(?<![가-힣])(?:하루|이틀|사흘|나흘|일주일)", "{days}"),
    (r"\d+(?:\.\d+)?\s*%", "{percent}"),
]


def mask_question(question: str, models: set[str], providers: set[str]) -> str:
    """값(모델·사업자·국가·숫자)을 빈칸으로. 템플릿이 재사용하는 것은 질문의 모양이다."""
    out = question
    for pattern, slot in NUMBER_UNITS[:1]:  # 리전 코드가 모델명(H100 등)보다 먼저
        out = re.sub(pattern, slot, out)
    for name, slot in [*((m, "{model}") for m in models), *((p, "{provider}") for p in providers),
                       *((c, "{country}") for c in COUNTRIES)]:
        out = re.sub(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", slot, out, flags=re.IGNORECASE)
    for code in ISO_CODES:  # 대문자만(소문자 us 등은 영어 낱말과 겹친다), 숫자 뒤는 단위("180 GB")
        out = re.sub(rf"(?<![A-Za-z0-9])(?<!\d )(?<!\d){code}(?![A-Za-z0-9])", "{country}", out)
    for pattern, slot in NUMBER_UNITS[1:]:
        out = re.sub(pattern, slot, out)
    return re.sub(r"\s+", " ", out).strip()


def sql_hash(sql_template: str, conditions: dict | None = None) -> str:
    """값·자리표시자와 무관한 구조 해시 + 조건. 같은 패턴이 값만 달라 중복 저장되지 않게 한다.
    fingerprint는 'on_demand'·'spot' 같은 상수도 지우므로 조건을 붙여야 스팟 템플릿이 온디맨드에 묻히지 않는다."""
    try:
        base = fingerprint(PLACEHOLDER.sub("NULL", sql_template))
    except ParseError:
        base = "text:" + re.sub(r"\s+", " ", sql_template.strip().lower())
    return base + ":" + json.dumps(conditions or {}, sort_keys=True)


FILTER_KEYS = ("model", "provider", "country", "commitment_months", "payment_option", "gpu_count")


def key_conditions(context: dict | None) -> dict:
    """벡터로는 구분이 안 되는 조건. "온디맨드 가격"과 "스팟 가격"은 문장이 거의 같고,
    "미국 H100 최저가"와 "H100 최저가"는 거르는 조건 수가 다르다."""
    context = context or {}
    return {"contract_type": context.get("contract_type"), "currency": context.get("currency") or "USD",
            "filters": sorted(k for k in FILTER_KEYS if context.get(k) is not None)}


def to_vector(values: list[float]) -> str:
    return "[" + ",".join(f"{v:.7g}" for v in values) + "]"


class Embedder:
    def __init__(self, api_key: str, model: str):
        from openai import AsyncOpenAI

        self.client = AsyncOpenAI(api_key=api_key, timeout=20, max_retries=2)
        self.model = model

        self.cache: dict[str, list[float]] = {}  # 미적중 질문은 곧 저장되므로 같은 문장을 다시 임베딩하지 않는다

    async def embed(self, text: str) -> tuple[list[float], dict]:
        if text in self.cache:
            return self.cache[text], {"model": self.model, "tokens": 0, "ms": 0, "cached": True}
        started = time.monotonic()
        resp = await self.client.embeddings.create(model=self.model, input=text)
        meta = {"model": self.model, "tokens": resp.usage.total_tokens,
                "ms": round((time.monotonic() - started) * 1000)}
        if len(self.cache) > 500:
            self.cache.clear()
        self.cache[text] = resp.data[0].embedding
        return resp.data[0].embedding, meta


@dataclass
class TemplateStore:
    pool: AsyncConnectionPool  # 쓰기 가능한 풀(run_query 풀과 나눔)
    embedder: Embedder | None
    min_similarity: float = 0.85
    vocab: tuple[set[str], set[str]] | None = None

    async def load_vocab(self) -> tuple[set[str], set[str]]:
        if self.vocab is None:
            async with self.pool.connection() as conn, conn.cursor() as cur:  # 관측이 없는 모델(VR200)도 들어 있다
                await cur.execute("SELECT model_name FROM public.gpu_model")
                models = {r[0] for r in await cur.fetchall()}
                await cur.execute("SELECT provider_name FROM public.provider")
                providers = {r[0] for r in await cur.fetchall()}
            self.vocab = (models, providers)
        return self.vocab

    async def mask(self, question: str) -> str:
        models, providers = await self.load_vocab()
        return mask_question(question, models, providers)

    async def search(self, question: str, context: dict | None) -> dict:
        if self.embedder is None:
            return {"template": None, "reason": "임베딩 설정 없음(EMBEDDING_MODEL)"}
        masked = await self.mask(question)
        vector, meta = await self.embedder.embed(masked)
        want = key_conditions(context)
        async with self.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """SELECT id, question_masked, sql_template, views, key_conditions,
                          1 - (embedding <=> %(v)s::vector) AS similarity
                   FROM query_agent.sql_template
                   WHERE status = 'approved' AND embedding_model = %(m)s AND key_conditions = %(k)s::jsonb
                   ORDER BY embedding <=> %(v)s::vector LIMIT 5""",
                {"v": to_vector(vector), "m": self.embedder.model, "k": json.dumps(want)})
            rows = await cur.fetchall()
        candidates = [{"id": r[0], "question_masked": r[1], "similarity": round(float(r[5]), 4)} for r in rows]
        hit = next((r for r in rows if float(r[5]) >= self.min_similarity), None)
        template = ({"id": hit[0], "sql_template": hit[2], "views": list(hit[3]),
                     "similarity": round(float(hit[5]), 4)} if hit else None)
        return {"template": template, "question_masked": masked, "candidates": candidates, "embedding": meta}

    async def save(self, question: str, context: dict | None, sql_template: str, views: list[str],
                   example_sql: str) -> dict:
        """pending으로 저장한다. 같은 구조가 이미 있으면 그대로 둔다(재시도해도 중복 없음)."""
        if self.embedder is None:
            return {"saved": False, "reason": "임베딩 설정 없음(EMBEDDING_MODEL)"}
        masked = await self.mask(question)
        vector, meta = await self.embedder.embed(masked)
        async with self.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """INSERT INTO query_agent.sql_template
                     (question, question_masked, embedding, embedding_model, sql_template, views,
                      key_conditions, sql_hash, example_sql)
                   VALUES (%s, %s, %s::vector, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (sql_hash) DO NOTHING RETURNING id""",
                (question, masked, to_vector(vector), self.embedder.model, sql_template, views,
                 json.dumps(key_conditions(context)), sql_hash(sql_template, key_conditions(context)), example_sql))
            row = await cur.fetchone()
        return {"saved": row is not None, "id": row[0] if row else None, "question_masked": masked,
                "embedding": meta}
