from datetime import datetime, timezone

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


class _MemorySnapshot:
    def __init__(self, value):
        self.exists = value is not None
        self.value = value

    def to_dict(self):
        return dict(self.value or {})


class _MemoryDocument:
    def __init__(self, database, path):
        self.database = database
        self.path = path
        self.id = path[-1]

    def collection(self, name):
        return _MemoryCollection(self.database, self.path + (name,))

    def get(self):
        return _MemorySnapshot(self.database.store.get(self.path))

    def set(self, value, merge=False):
        if self.path[-2:-1] == ("memory_activity",) and self.database.fail_activity_writes:
            raise RuntimeError("private activity database detail")
        existing = self.database.store.get(self.path, {}) if merge else {}
        self.database.store[self.path] = {**existing, **value}

    def delete(self):
        self.database.store.pop(self.path, None)


class _MemoryCollection:
    def __init__(self, database, path):
        self.database = database
        self.path = path

    def document(self, document_id):
        return _MemoryDocument(self.database, self.path + (document_id,))

    def limit(self, _limit):
        return self

    def stream(self):
        if self.database.read_error:
            raise self.database.read_error
        prefix = self.path
        for path, value in list(self.database.store.items()):
            if len(path) == len(prefix) + 1 and path[:len(prefix)] == prefix:
                yield _MemoryDocumentSnapshot(path[-1], value)


class _MemoryDocumentSnapshot:
    def __init__(self, document_id, value):
        self.id = document_id
        self.value = value

    def to_dict(self):
        return dict(self.value)


class _MemoryDatabase:
    def __init__(self):
        self.store = {}
        self.fail_activity_writes = False
        self.read_error = None

    def collection(self, name):
        return _MemoryCollection(self, (name,))


def test_memory_endpoint_reads_authenticated_user_and_serializes_legacy_dates(monkeypatch):
    app_module = pytest.importorskip("backend.app")
    database = _MemoryDatabase()
    database.store[("users", "verified-uid", "memories", "memory-1")] = {
        "category": "identity",
        "key": "name",
        "value": "Ari",
        "source": "automatic",
        "created_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "private_unexpected_field": "must not be returned",
    }
    monkeypatch.setattr(app_module, "MI_FIREBASE_DB", database)
    monkeypatch.setattr(
        app_module,
        "mi_get_verified_account",
        lambda: ({"uid": "verified-uid"}, None),
    )

    response = app_module.app.test_client().get("/api/memory")

    assert response.status_code == 200
    memory = response.get_json()["memories"][0]
    assert memory["value"] == "Ari"
    assert memory["created_at"] == "2026-12-01T00:00:00+00:00"
    assert "private_unexpected_field" not in memory
    assert ("users", "other-uid", "memories", "memory-1") not in database.store


def test_authenticated_memory_can_be_created_updated_and_deleted(monkeypatch):
    app_module = pytest.importorskip("backend.app")
    database = _MemoryDatabase()
    database.fail_activity_writes = True
    monkeypatch.setattr(app_module, "MI_FIREBASE_DB", database)
    monkeypatch.setattr(
        app_module,
        "mi_get_verified_account",
        lambda: ({"uid": "verified-uid"}, None),
    )
    client = app_module.app.test_client()

    created = client.post(
        "/api/memory",
        json={"category": "special", "key": "prefers_examples", "value": "Use examples"},
    )
    memory_id = created.get_json()["memory"]["id"]
    assert created.get_json()["activity_recorded"] is False
    assert created.get_json()["operation_id"]
    assert ("users", "verified-uid", "memories", memory_id) in database.store
    conflict = client.post(
        "/api/memory",
        json={"category": "special", "key": "prefers_examples", "value": "Do not replace silently"},
    )
    assert conflict.status_code == 409
    assert conflict.get_json()["code"] == "SPECIAL_MEMORY_CONFLICT"
    assert client.patch("/api/memory/" + ("0" * 32), json={"value": "missing"}).status_code == 404
    updated = client.patch(f"/api/memory/{memory_id}", json={"value": "Use short examples"})
    fetched = client.get("/api/memory")

    assert created.status_code == 201
    assert updated.status_code == 200
    assert fetched.get_json()["memories"][0]["value"] == "Use short examples"
    assert client.delete(f"/api/memory/{memory_id}").status_code == 200
    assert client.get("/api/memory").get_json()["memories"] == []


def test_memory_endpoint_returns_traceable_storage_error_without_internal_details(monkeypatch, caplog):
    app_module = pytest.importorskip("backend.app")

    class _UnavailableDatabase:
        def collection(self, _name):
            raise RuntimeError("private database connection detail")

    monkeypatch.setattr(app_module, "MI_FIREBASE_DB", _UnavailableDatabase())
    monkeypatch.setattr(
        app_module,
        "mi_get_verified_account",
        lambda: ({"uid": "verified-uid"}, None),
    )

    response = app_module.app.test_client().get("/api/memory")

    assert response.status_code == 503
    assert response.get_json()["code"] == "MEMORY_STORAGE_UNAVAILABLE"
    assert response.get_json()["operation_id"]
    assert "private database connection detail" not in response.get_data(as_text=True)
    assert response.get_json()["operation_id"] in caplog.text
    assert "stage=resolve_user_memory_collection" in caplog.text
    assert "private database connection detail" not in caplog.text


def test_memory_endpoint_logs_firestore_read_failure_with_safe_diagnostics(monkeypatch, caplog):
    app_module = pytest.importorskip("backend.app")
    database = _MemoryDatabase()

    class InvalidArgument(Exception):
        code = "INVALID_ARGUMENT"

    database.read_error = InvalidArgument("private Firestore request detail")
    monkeypatch.setattr(app_module, "MI_FIREBASE_DB", database)
    monkeypatch.setattr(app_module, "MI_FIREBASE_ENVIRONMENT", "production")
    monkeypatch.setattr(
        app_module,
        "mi_get_verified_account",
        lambda: ({"uid": "verified-uid"}, None),
    )

    response = app_module.app.test_client().get("/api/memory")
    log = caplog.text

    assert response.status_code == 503
    assert response.get_json()["code"] == "MEMORY_STORAGE_UNAVAILABLE"
    assert "operation_id=" + response.get_json()["operation_id"] in log
    assert "operation=read endpoint=memory_collection method=GET" in log
    assert "stage=fetch_memory_documents" in log
    assert "error_code=INVALID_ARGUMENT" in log
    assert "environment=production" in log
    assert "timestamp=" in log
    assert "private Firestore request detail" not in log


def test_memory_context_uses_verified_uid_and_retrieves_persisted_memories(monkeypatch):
    app_module = pytest.importorskip("backend.app")
    database = _MemoryDatabase()
    database.store[("users", "verified-uid", "memories", "career")] = {
        "category": "goals",
        "key": "career_goal",
        "value": "Become a software engineer",
        "active": True,
        "memory_type": "automatic",
    }
    database.store[("users", "other-uid", "memories", "career")] = {
        "category": "goals",
        "key": "career_goal",
        "value": "Do not reveal this other account data",
        "active": True,
        "memory_type": "automatic",
    }
    monkeypatch.setattr(app_module, "MI_FIREBASE_DB", database)
    monkeypatch.setattr(
        app_module,
        "mi_get_verified_account",
        lambda: ({"uid": "verified-uid"}, None),
    )

    with app_module.app.test_request_context(
        "/api/chat",
        headers={"Authorization": "Bearer verified-token"},
    ):
        context = app_module.memory_context_for_message("Suggest a career learning path")

    assert "Become a software engineer" in context
    assert "Do not reveal this other account data" not in context


def test_memory_endpoint_isolates_authenticated_users(monkeypatch):
    app_module = pytest.importorskip("backend.app")
    database = _MemoryDatabase()
    current_user = {"uid": "first-uid"}
    monkeypatch.setattr(app_module, "MI_FIREBASE_DB", database)
    monkeypatch.setattr(
        app_module,
        "mi_get_verified_account",
        lambda: (dict(current_user), None),
    )
    client = app_module.app.test_client()
    saved = client.post(
        "/api/memory",
        json={"category": "special", "key": "private", "value": "Only for first user"},
    )
    assert saved.status_code == 201
    current_user["uid"] = "second-uid"

    second_user_memories = client.get("/api/memory").get_json()["memories"]

    assert second_user_memories == []
    assert ("users", "first-uid", "memories", saved.get_json()["memory"]["id"]) in database.store


def test_automatic_and_special_memory_extract_persist_to_separate_types(monkeypatch):
    app_module = pytest.importorskip("backend.app")
    database = _MemoryDatabase()
    monkeypatch.setattr(app_module, "MI_FIREBASE_DB", database)
    monkeypatch.setattr(
        app_module,
        "mi_get_verified_account",
        lambda: ({"uid": "verified-uid"}, None),
    )
    client = app_module.app.test_client()

    automatic = client.post("/api/memory/extract", json={"message": "My name is Ari."})
    special = client.post(
        "/api/memory/extract",
        json={"message": "Remember this: I prefer concise examples."},
    )
    stored = client.get("/api/memory").get_json()["memories"]

    assert automatic.get_json()["saved"] is True
    assert special.get_json()["saved"] is True
    assert {item["memory_type"] for item in stored} == {"automatic", "special"}
    assert automatic.get_json()["operation_id"]
    assert special.get_json()["operation_id"]
