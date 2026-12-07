import io
import logging
import os
import threading
import warnings


MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_STORED_BYTES = 1024 * 1024
MAX_IMAGE_PIXELS = 12_000_000
DATABASE_TIMEOUT_SECONDS = 5


class ProfilePhotoError(Exception):
    pass


class ProfilePhotoTooLarge(ProfilePhotoError):
    pass


class ProfilePhotoUnsupportedType(ProfilePhotoError):
    pass


class ProfilePhotoInvalid(ProfilePhotoError):
    pass


class ProfilePhotoDatabaseUnavailable(ProfilePhotoError):
    pass


_pool = None
_pool_lock = threading.Lock()


def _database_pool():
    global _pool

    if _pool is not None:
        return _pool

    database_url = str(os.getenv("DATABASE_URL") or "").strip()
    if not database_url:
        raise ProfilePhotoDatabaseUnavailable("Profile photo storage is unavailable.")

    try:
        from psycopg_pool import ConnectionPool
    except ImportError:
        raise ProfilePhotoDatabaseUnavailable(
            "Profile photo storage is unavailable."
        ) from None

    with _pool_lock:
        if _pool is not None:
            return _pool
        try:
            pool = ConnectionPool(
                conninfo=database_url,
                min_size=0,
                max_size=4,
                timeout=DATABASE_TIMEOUT_SECONDS,
                kwargs={
                    "sslmode": "require",
                    "connect_timeout": DATABASE_TIMEOUT_SECONDS,
                },
                open=False,
                name="mi-ai-profile-photos",
            )
            pool.open(wait=False)
        except Exception:
            raise ProfilePhotoDatabaseUnavailable(
                "Profile photo storage is unavailable."
            ) from None
        _pool = pool

    return _pool


def normalize_profile_photo(image_data, content_type):
    content_type = str(content_type or "").split(";", 1)[0].strip().lower()
    expected_format = {
        "image/jpeg": "JPEG",
        "image/webp": "WEBP",
    }.get(content_type)
    if expected_format is None:
        raise ProfilePhotoUnsupportedType("Choose a JPEG or WebP image.")

    if not isinstance(image_data, (bytes, bytearray)) or not image_data:
        raise ProfilePhotoInvalid("The selected image is invalid.")
    if len(image_data) > MAX_UPLOAD_BYTES:
        raise ProfilePhotoTooLarge("The image exceeds the upload size limit.")

    try:
        from PIL import Image, ImageOps

        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(image_data)) as source:
                if source.format != expected_format:
                    raise ProfilePhotoInvalid("The selected image is invalid.")
                if getattr(source, "n_frames", 1) != 1:
                    raise ProfilePhotoInvalid("Animated images are not supported.")
                width, height = source.size
                if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                    raise ProfilePhotoInvalid("The image dimensions are not supported.")
                source.load()
                image = ImageOps.exif_transpose(source)
                mode = "RGBA" if "A" in image.getbands() else "RGB"
                image = image.convert(mode)

        longest_side = max(image.size)
        if longest_side > 1024:
            scale = 1024 / longest_side
            image = image.resize(
                (
                    max(1, round(image.width * scale)),
                    max(1, round(image.height * scale)),
                ),
                Image.Resampling.LANCZOS,
            )

        for _ in range(10):
            for quality in (86, 76, 66, 56, 46):
                output = io.BytesIO()
                image.save(output, format="WEBP", quality=quality, method=5)
                normalized = output.getvalue()
                if len(normalized) <= MAX_STORED_BYTES:
                    return normalized, "image/webp"

            if max(image.size) <= 128:
                break
            image = image.resize(
                (
                    max(1, round(image.width * 0.8)),
                    max(1, round(image.height * 0.8)),
                ),
                Image.Resampling.LANCZOS,
            )
    except ProfilePhotoError:
        raise
    except Exception as error:
        try:
            from PIL import Image

            invalid_image_errors = (
                Image.DecompressionBombError,
                Image.DecompressionBombWarning,
                OSError,
                ValueError,
                SyntaxError,
            )
        except ImportError:
            invalid_image_errors = (OSError, ValueError, SyntaxError)
        if isinstance(error, invalid_image_errors):
            raise ProfilePhotoInvalid("The selected image is invalid.") from None
        raise

    raise ProfilePhotoInvalid(
        "The image could not be compressed to the storage limit."
    )


def _run_database_operation(operation):
    try:
        with _database_pool().connection(
            timeout=DATABASE_TIMEOUT_SECONDS
        ) as connection:
            return operation(connection)
    except ProfilePhotoDatabaseUnavailable:
        raise
    except Exception:
        raise ProfilePhotoDatabaseUnavailable(
            "Profile photo storage is unavailable."
        ) from None


def get_profile_photo(firebase_uid):
    def select_photo(connection):
        result = connection.execute(
            """
            SELECT image_data, content_type, is_deleted
            FROM profile_photos
            WHERE firebase_uid = %s
            """,
            (firebase_uid,),
        )
        row = result.fetchone()
        if row is None:
            return None
        return {
            "image_data": bytes(row[0]),
            "content_type": row[1],
            "is_deleted": bool(row[2]),
        }

    return _run_database_operation(select_photo)


def save_profile_photo(firebase_uid, image_data, content_type):
    normalized, normalized_type = normalize_profile_photo(
        image_data,
        content_type,
    )

    def upsert_photo(connection):
        connection.execute(
            """
            INSERT INTO profile_photos
                (firebase_uid, image_data, content_type, is_deleted, updated_at)
            VALUES (%s, %s, %s, FALSE, now())
            ON CONFLICT (firebase_uid) DO UPDATE SET
                image_data = EXCLUDED.image_data,
                content_type = EXCLUDED.content_type,
                is_deleted = FALSE,
                updated_at = now()
            """,
            (firebase_uid, normalized, normalized_type),
        )

    _run_database_operation(upsert_photo)
    return normalized, normalized_type


def remove_profile_photo(firebase_uid):
    def mark_removed(connection):
        connection.execute(
            """
            INSERT INTO profile_photos
                (firebase_uid, image_data, content_type, is_deleted, updated_at)
            VALUES (%s, ''::bytea, 'image/webp', TRUE, now())
            ON CONFLICT (firebase_uid) DO UPDATE SET
                image_data = ''::bytea,
                content_type = 'image/webp',
                is_deleted = TRUE,
                updated_at = now()
            """,
            (firebase_uid,),
        )

    _run_database_operation(mark_removed)
