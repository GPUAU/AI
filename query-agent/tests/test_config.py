from app import config, tools


def test_mcp_side_reads_only_db_keys(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("QUERY_DATABASE_URL=postgresql://x\nOPENAI_API_KEY=sk-test\nLANGSMITH_API_KEY=ls-test\n")
    import os
    fresh = {k: v for k, v in os.environ.items()
             if k not in ("QUERY_DATABASE_URL", "OPENAI_API_KEY", "LANGSMITH_API_KEY")}
    monkeypatch.setattr(os, "environ", fresh)  # 다른 테스트에 새지 않게 따로 둔다
    config.load_env_file(env, only=config.DB_KEYS)
    assert os.environ["QUERY_DATABASE_URL"] == "postgresql://x"
    assert "OPENAI_API_KEY" not in os.environ and "LANGSMITH_API_KEY" not in os.environ


def test_child_env_has_only_embedding_key():
    # 임베딩용 OpenAI 키만 넘기고 LLM 모델·추적 키는 안 넘긴다
    assert not {k for k in tools.CHILD_ENV if k.startswith(("LANGSMITH", "LANGCHAIN"))}
    assert {k for k in tools.CHILD_ENV if k.startswith("OPENAI")} == {"OPENAI_API_KEY"}
