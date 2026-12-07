-- Tombstones keep legacy Firebase photos hidden after removal without deleting them.
CREATE TABLE IF NOT EXISTS public.profile_photos (
    firebase_uid TEXT PRIMARY KEY
        CHECK (length(firebase_uid) BETWEEN 1 AND 128),
    image_data BYTEA NOT NULL,
    content_type TEXT NOT NULL
        CHECK (content_type IN ('image/jpeg', 'image/webp')),
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT profile_photos_image_size_check CHECK (
        (is_deleted AND octet_length(image_data) = 0)
        OR
        (NOT is_deleted AND octet_length(image_data) BETWEEN 1 AND 1048576)
    )
);
