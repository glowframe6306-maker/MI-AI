import io
import re
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path

import pytest
from PIL import Image


class _MemoryConnection:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, query, params):
        if query.lstrip().startswith("SELECT"):
            return _MemoryResult(self.rows.get(params[0]))

        uid = params[0]
        if "''::bytea" in query:
            self.rows[uid] = (b"", "image/webp", True)
        else:
            self.rows[uid] = (bytes(params[1]), params[2], False)
        return _MemoryResult(None)


class _MemoryResult:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _MemoryPool:
    def __init__(self):
        self.rows = {}

    @contextmanager
    def connection(self, timeout=None):
        yield _MemoryConnection(self.rows)


class _UnavailablePool:
    @contextmanager
    def connection(self, timeout=None):
        raise RuntimeError("connection string must not appear in the response")
        yield


def _encoded_image(color, image_format="WEBP", size=(640, 480)):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format=image_format)
    return output.getvalue()


@pytest.fixture
def photo_api(monkeypatch):
    app_module = import_module("backend.app")
    photo_service = app_module.mi_profile_photos
    pool = _MemoryPool()
    real_pool_factory = photo_service._database_pool

    def verify_token(token):
        if not token.startswith("uid:"):
            return None, "Please sign in again."
        uid = token[4:]
        return {"uid": uid, "id": uid, "email": uid + "@example.test"}, None

    monkeypatch.setattr(app_module, "mi_verify_firebase_id_token", verify_token)
    monkeypatch.setattr(photo_service, "_database_pool", lambda: pool)
    app_module.app.config.update(TESTING=True)
    return app_module, photo_service, pool, real_pool_factory


def _put(client, image_data=None, content_type="image/webp", token="uid:user-a"):
    return client.put(
        "/api/profile/photo",
        data=image_data if image_data is not None else _encoded_image("red"),
        headers={"Authorization": "Bearer " + token, "Content-Type": content_type},
    )


def test_authenticated_upload_and_retrieval(photo_api):
    app_module, _, _, _ = photo_api
    client = app_module.app.test_client()

    uploaded = _put(client)
    retrieved = client.get(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-a"},
    )
    revalidated = client.get(
        "/api/profile/photo",
        headers={
            "Authorization": "Bearer uid:user-a",
            "If-None-Match": retrieved.headers["ETag"],
        },
    )

    assert uploaded.status_code == 200
    assert uploaded.mimetype == "image/webp"
    assert len(uploaded.data) <= 1024 * 1024
    assert retrieved.status_code == 200
    assert retrieved.data == uploaded.data
    assert retrieved.headers["Cache-Control"].startswith("private,")
    assert "authorization" in retrieved.headers["Vary"].lower()
    assert revalidated.status_code == 304


def test_upload_replaces_the_current_photo_atomically(photo_api):
    app_module, _, _, _ = photo_api
    client = app_module.app.test_client()

    first = _put(client, _encoded_image("red"))
    second = _put(client, _encoded_image("blue"))
    retrieved = client.get(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-a"},
    )

    assert first.status_code == second.status_code == 200
    assert retrieved.data == second.data
    assert retrieved.data != first.data


def test_remove_creates_persistent_tombstone_without_exposing_legacy_photo(photo_api):
    app_module, _, pool, _ = photo_api
    client = app_module.app.test_client()
    _put(client)

    removed = client.delete(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-a"},
    )
    retrieved = client.get(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-a"},
    )

    assert removed.status_code == 200
    assert removed.get_json() == {"success": True}
    assert retrieved.status_code == 410
    assert pool.rows["user-a"] == (b"", "image/webp", True)


def test_removing_legacy_only_photo_suppresses_fallback_without_deleting_it(photo_api):
    app_module, _, pool, _ = photo_api
    client = app_module.app.test_client()

    removed = client.delete(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-a"},
    )
    retrieved = client.get(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-a"},
    )

    assert removed.status_code == 200
    assert retrieved.status_code == 410
    assert pool.rows["user-a"] == (b"", "image/webp", True)


def test_missing_authentication_is_rejected(photo_api):
    app_module, _, _, _ = photo_api

    response = app_module.app.test_client().get("/api/profile/photo")

    assert response.status_code == 401


def test_invalid_firebase_token_is_rejected(photo_api):
    app_module, _, _, _ = photo_api

    response = app_module.app.test_client().get(
        "/api/profile/photo",
        headers={"Authorization": "Bearer invalid-token"},
    )

    assert response.status_code == 401


def test_users_cannot_read_or_remove_another_users_photo(photo_api):
    app_module, _, pool, _ = photo_api
    client = app_module.app.test_client()
    _put(client, token="uid:user-a")

    denied_read = client.get(
        "/api/profile/photo?uid=user-a",
        headers={"Authorization": "Bearer uid:user-b"},
    )
    client.delete(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-b"},
    )
    owner_read = client.get(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-a"},
    )

    assert denied_read.status_code == 404
    assert owner_read.status_code == 200
    assert pool.rows["user-a"][2] is False


def test_malformed_image_is_rejected(photo_api):
    app_module, _, _, _ = photo_api

    response = _put(app_module.app.test_client(), b"not an image")

    assert response.status_code == 400


def test_unsupported_content_type_is_rejected(photo_api):
    app_module, _, _, _ = photo_api

    response = _put(
        app_module.app.test_client(),
        _encoded_image("red"),
        content_type="image/png",
    )

    assert response.status_code == 415


def test_oversized_upload_is_rejected_before_image_decode(photo_api):
    app_module, _, _, _ = photo_api
    payload = b"x" * (5 * 1024 * 1024 + 1)

    response = _put(app_module.app.test_client(), payload)

    assert response.status_code == 413


def test_jpeg_is_reencoded_and_resized_before_storage(photo_api):
    _, photo_service, _, _ = photo_api
    jpeg = _encoded_image("green", image_format="JPEG", size=(1600, 1200))

    normalized, content_type = photo_service.normalize_profile_photo(
        jpeg,
        "image/jpeg",
    )
    with Image.open(io.BytesIO(normalized)) as saved:
        width, height = saved.size

    assert content_type == "image/webp"
    assert len(normalized) <= 1024 * 1024
    assert max(width, height) <= 1024


def test_database_failure_returns_sanitized_service_error(photo_api, monkeypatch):
    app_module, photo_service, _, _ = photo_api
    monkeypatch.setattr(photo_service, "_database_pool", lambda: _UnavailablePool())

    response = _put(app_module.app.test_client())

    assert response.status_code == 503
    assert b"connection string" not in response.data
    assert b"secret" not in response.data


def test_photo_persists_across_new_client_sessions(photo_api):
    app_module, _, _, _ = photo_api
    first_client = app_module.app.test_client()
    uploaded = _put(first_client)

    new_client = app_module.app.test_client()
    retrieved = new_client.get(
        "/api/profile/photo",
        headers={"Authorization": "Bearer uid:user-a"},
    )

    assert retrieved.status_code == 200
    assert retrieved.data == uploaded.data


def test_missing_database_url_fails_without_exposing_configuration(
    photo_api, monkeypatch
):
    _, photo_service, _, real_pool_factory = photo_api
    monkeypatch.setattr(photo_service, "_pool", None)
    monkeypatch.setattr(photo_service, "_database_pool", real_pool_factory)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(photo_service.ProfilePhotoDatabaseUnavailable):
        photo_service._database_pool()


def test_existing_firebase_photos_remain_a_read_only_fallback():
    source = Path(__file__).resolve().parents[2].joinpath("index.html").read_text(
        encoding="utf-8-sig"
    )
    match = re.search(
        r'<script id="miAccountProfileController">([\s\S]*?)</script>',
        source,
    )
    assert match
    controller = match.group(1)
    assert "async function loadLegacyProfilePicture" in controller
    assert 'profilePhotoStorage().ref(savedPath).getBlob()' in controller

    save_start = controller.index("async function saveProfilePicture")
    remove_start = controller.index("async function removeProfilePicture")
    save_handler = controller[save_start:remove_start]
    assert "documentRef.set(" not in save_handler
    assert "imageRef.delete()" not in save_handler
    assert "response.status === 410" in controller
    assert "response.status !== 404" in controller
    assert "user.getIdToken()" in controller
    assert "localStorage.removeItem(storageKey(uid))" not in controller
