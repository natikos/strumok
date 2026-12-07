from app.core.config import settings


class TestAppConfig:
    def test_reports_test_mode_without_a_session(self, client, monkeypatch) -> None:
        monkeypatch.setattr(settings, "test_mode", True)
        response = client.get("/app-config")
        assert response.status_code == 200
        assert response.json() == {"test_mode": True}

    def test_reports_test_mode_off(self, client) -> None:
        assert client.get("/app-config").json() == {"test_mode": False}
