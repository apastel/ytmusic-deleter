import pytest
import requests
from ytmusic_deleter import update_checker


@pytest.mark.parametrize(
    ("current_version", "latest_tag", "expected"),
    [
        ("4.4.2", "4.4.3", "4.4.3"),
        ("4.4.3", "4.4.3", None),
        ("4.4.3.dev4+gabcdef", "v4.4.3", "v4.4.3"),
        ("4.4.4", "4.4.3", None),
    ],
)
def test_check_for_update_compares_release_versions(monkeypatch, current_version, latest_tag, expected):
    def fake_get(*args, **kwargs):
        assert kwargs["timeout"] == 5

        class Response:
            @staticmethod
            def raise_for_status():
                pass

            @staticmethod
            def json():
                return {"tag_name": latest_tag}

        return Response()

    monkeypatch.setattr(update_checker.requests, "get", fake_get)

    assert update_checker.check_for_update(current_version) == expected


def test_check_for_update_rejects_missing_release_tag(monkeypatch):
    class Response:
        @staticmethod
        def raise_for_status():
            pass

        @staticmethod
        def json():
            return {}

    monkeypatch.setattr(update_checker.requests, "get", lambda *args, **kwargs: Response())

    with pytest.raises(ValueError, match="tag_name"):
        update_checker.check_for_update("4.4.2")


def test_check_for_update_propagates_request_errors(monkeypatch):
    def fail_request(*args, **kwargs):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(update_checker.requests, "get", fail_request)

    with pytest.raises(requests.Timeout):
        update_checker.check_for_update("4.4.2")
