"""The API gives its pooled database connections back when it shuts down."""

from fastapi.testclient import TestClient
from vera_api.app import create_app
from vera_api.config import Settings


def test_shutdown_closes_pooled_connections(db_url: str) -> None:
    app = create_app(Settings(database_url=db_url, env="synthetic"))
    pool = app.state.session_factory.kw["bind"].pool
    with TestClient(app) as client:
        assert client.post("/api/demo/reset").status_code == 200
        assert pool.checkedin() > 0
        used_pool = pool
    assert used_pool.checkedin() == 0
