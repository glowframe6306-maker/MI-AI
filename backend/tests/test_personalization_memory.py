import pytest


def test_memory_extracts_name_without_sensitive_data():
    app_module = pytest.importorskip("backend.app")

    candidate = app_module.memory_extract_candidate("My name is Ahmed.")

    assert candidate["category"] == "identity"
    assert candidate["key"] == "name"
    assert candidate["value"] == "Ahmed"


def test_memory_extract_rejects_credentials():
    app_module = pytest.importorskip("backend.app")

    assert app_module.memory_extract_candidate("My password is example-secret") is None
    assert app_module.memory_is_sensitive("My OTP is 123456")


def test_special_memory_explicit_request_is_detected():
    app_module = pytest.importorskip("backend.app")

    key, value = app_module.memory_special_value(
        "Remember this: I prefer Python for backend work."
    )

    assert key == "important_instruction"
    assert value == "I prefer Python for backend work"


def test_special_memory_rejects_sensitive_information():
    app_module = pytest.importorskip("backend.app")

    assert app_module.memory_special_value(
        "Remember this: my password is secret"
    ) == ("", "")


def test_personalization_defaults_cover_required_preferences():
    app_module = pytest.importorskip("backend.app")

    defaults = app_module.personalization_defaults()

    assert defaults["automatic_memory_enabled"] is True
    assert defaults["personality"] == "Friendly"
    assert "custom_instructions" in defaults
    assert "response_length" in defaults


def test_personalization_and_memory_routes_require_authentication():
    app_module = pytest.importorskip("backend.app")
    client = app_module.app.test_client()

    personalization = client.get("/api/personalization")
    memories = client.get("/api/personalization/memories")
    activity = client.get("/api/personalization/activity")

    assert personalization.status_code == 401
    assert memories.status_code == 401
    assert activity.status_code == 401
