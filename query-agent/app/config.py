"""환경변수 설정. 접속 정보는 .env(로컬) 또는 Kubernetes Secret(배포)으로만 받는다."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
DEFAULT_SCHEMA_DOC = ROOT.parent / "collector/src/gpu_collector/sql/agent_views.md"


def load_env_file(path: Path = ENV_FILE) -> None:
    """로컬 개발용 .env를 읽는다. 이미 설정된 환경변수는 덮어쓰지 않는다."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip().removeprefix("export ").strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    database_url: str
    schema_doc: Path
    timeout_ms: int = 5000  # statement_timeout. 뷰 조회는 0.1~0.2초
    max_rows: int = 100  # 이보다 많으면 잘렸다고 알린다

    @classmethod
    def from_env(cls) -> "Settings":
        load_env_file()
        url = os.getenv("QUERY_DATABASE_URL") or os.getenv("DATABASE_URL")
        if not url:
            raise RuntimeError("QUERY_DATABASE_URL이 없습니다")
        return cls(
            database_url=url,
            schema_doc=Path(os.getenv("SCHEMA_DOC") or DEFAULT_SCHEMA_DOC),
            timeout_ms=int(os.getenv("QUERY_TIMEOUT_MS", "5000")),
            max_rows=int(os.getenv("QUERY_MAX_ROWS", "100")),
        )
