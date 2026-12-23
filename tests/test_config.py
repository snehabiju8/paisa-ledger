from app.config import Settings


def test_redis_url_defaults_and_reads_from_env(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert Settings(_env_file=None).redis_url == "redis://localhost:6379/0"

    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/1")
    assert Settings(_env_file=None).redis_url == "redis://redis:6379/1"
