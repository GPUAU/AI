"""환경변수 설정. 접속 정보는 .env(로컬) 또는 Kubernetes Secret(배포)으로만 받는다."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
DEFAULT_SCHEMA_DOC = ROOT.parent / "collector/src/gpu_collector/sql/agent_views.md"


DB_KEYS = frozenset({"QUERY_DATABASE_URL", "DATABASE_URL", "SCHEMA_DOC", "QUERY_TIMEOUT_MS", "QUERY_MAX_ROWS"})


def load_env_file(path: Path = ENV_FILE, only: frozenset[str] | None = None) -> None:
    """로컬 개발용 .env를 읽는다. 이미 설정된 환경변수는 덮어쓰지 않는다. only가 있으면 그 키만."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip().removeprefix("export ").strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ and (only is None or key in only):
            os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    database_url: str
    schema_doc: Path
    timeout_ms: int = 5000  # statement_timeout. 뷰 조회는 0.1~0.2초
    max_rows: int = 100  # 이보다 많으면 잘렸다고 알린다

    @classmethod
    def from_env(cls) -> "Settings":
        load_env_file(only=DB_KEYS)  # MCP 서버는 DB 설정만 읽는다(LLM·추적 키를 갖지 않는다)
        url = os.getenv("QUERY_DATABASE_URL") or os.getenv("DATABASE_URL")
        if not url:
            raise RuntimeError("QUERY_DATABASE_URL이 없습니다")
        return cls(
            database_url=url,
            schema_doc=Path(os.getenv("SCHEMA_DOC") or DEFAULT_SCHEMA_DOC),
            timeout_ms=int(os.getenv("QUERY_TIMEOUT_MS", "5000")),
            max_rows=int(os.getenv("QUERY_MAX_ROWS", "100")),
        )


@dataclass(frozen=True)
class LLMSettings:
    """모델 이름은 코드에 두지 않는다. 로컬은 .env, 배포는 Deployment env로 받는다."""
    api_key: str
    model: str  # 기본: 템플릿·SQL 생성, 답변
    router_model: str  # 라우터·뷰 선택(짧은 판단). 없으면 model
    timeout: float = 60.0

    @classmethod
    def from_env(cls) -> "LLMSettings":
        load_env_file()
        missing = [k for k in ("OPENAI_API_KEY", "OPENAI_MODEL") if not os.getenv(k)]
        if missing:
            raise RuntimeError(f"환경변수가 없습니다: {', '.join(missing)}")
        from . import tracing
        tracing.configure()  # .env를 읽은 뒤에 켠다
        model = os.environ["OPENAI_MODEL"]
        return cls(api_key=os.environ["OPENAI_API_KEY"], model=model,
                   router_model=os.getenv("ROUTER_MODEL") or model,
                   timeout=float(os.getenv("LLM_TIMEOUT", "60")))
