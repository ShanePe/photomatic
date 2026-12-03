"""Tests for cache management functionality.

Covers cache building, pruning, metadata handling, and SAME_DAY_KEYS operations.
"""

import os
import logging
import sqlite3
from pathlib import Path

from PIL import Image

from app import cache_manager
from app import globals as G
from app.cache_database import open_database


def make_image(path, size=(100, 80), color=(10, 20, 30)):
    """Create a test JPEG image at the specified path.

    Args:
        path: File path where the image will be saved.
        size: Tuple of (width, height) in pixels.
        color: RGB tuple for the image fill color.
    """
    img = Image.new("RGB", size, color)
    img.save(path, format="JPEG")


def setup_cache_dirs(tmp_path):
    """Helper to set up cache directories for tests."""
    G.app.instance_path = str(tmp_path / "instance")
    G.CACHE_DIR = os.path.join(G.app.instance_path, "cache")
    G.CACHE_DIR_PHOTO = os.path.join(G.CACHE_DIR, "photos")
    os.makedirs(G.CACHE_DIR_PHOTO, exist_ok=True)
    return G.CACHE_DIR, G.CACHE_DIR_PHOTO


def test_cache_database_adds_photo_date_to_existing_schema(tmp_path):
    """Existing photo indexes gain the date column without losing entries."""
    cache_dir, _ = setup_cache_dirs(tmp_path)
    database_path = os.path.join(cache_dir, G.CACHE_DATABASE_FILENAME)
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE photos (path TEXT PRIMARY KEY, same_day INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO photos (path, same_day) VALUES (?, ?)",
            ("/photos/existing.jpg", 0),
        )

    with open_database() as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(photos)")
        }
        photo = connection.execute(
            """
            SELECT path, same_day, photo_date, file_size, file_mtime_ns
            FROM photos
            """
        ).fetchone()

    assert "photo_date" in columns
    assert "file_size" in columns
    assert "file_mtime_ns" in columns
    assert photo == ("/photos/existing.jpg", 0, None, None, None)


def test_build_cache_populates_sqlite_index(tmp_path, monkeypatch):
    """Test that build_cache indexes photo paths, dates, and same-day images."""
    photos = Path(str(tmp_path).replace("_cache_", "_photos_"))
    photos.mkdir(parents=True, exist_ok=True)

    today = cache_manager.datetime.date.today()
    # create one same-day file using YYYYMMDD pattern
    same_name = f"{today.strftime('%Y%m%d')}_pic.jpg"
    same_path = photos / same_name
    make_image(str(same_path))

    other = photos / "other.jpg"
    make_image(str(other))

    # set instance path to tmp
    G.app.instance_path = str(tmp_path / "instance")
    G.CACHE_DIR = os.path.join(G.app.instance_path, "cache")
    G.CACHE_DIR_PHOTO = os.path.join(G.CACHE_DIR, "photos")
    os.makedirs(G.CACHE_DIR_PHOTO, exist_ok=True)

    cache_manager.build_cache(str(photos))

    with open_database() as connection:
        rows = connection.execute(
            "SELECT path, same_day, photo_date FROM photos ORDER BY path"
        ).fetchall()
        built_date = connection.execute(
            "SELECT value FROM cache_metadata WHERE key = 'built_date'"
        ).fetchone()[0]

    assert {os.path.basename(path) for path, _, _ in rows} == {
        same_name,
        "other.jpg",
    }
    assert dict((os.path.basename(path), same_day) for path, same_day, _ in rows)[
        same_name
    ] == 1
    assert dict((os.path.basename(path), photo_date) for path, _, photo_date in rows)[
        same_name
    ] == today.isoformat()
    monkeypatch.setattr(
        cache_manager,
        "get_photo_date",
        lambda _path: (_ for _ in ()).throw(AssertionError("date was reparsed")),
    )
    assert cache_manager.get_cached_photo_date(str(same_path)) == today
    assert built_date == today.isoformat()


def test_index_reuses_date_for_unchanged_files(tmp_path, monkeypatch):
    """Unchanged files reuse the indexed date instead of reopening for EXIF."""
    photos = tmp_path / "photos_reuse"
    photos.mkdir()
    photo = photos / "photo.jpg"
    make_image(str(photo))
    setup_cache_dirs(tmp_path)

    photo_date = cache_manager.datetime.date(2012, 1, 15)
    date_reads = []

    def read_photo_date(path):
        date_reads.append(path)
        return photo_date

    monkeypatch.setattr(cache_manager, "get_photo_date", read_photo_date)
    cache_manager.build_cache(str(photos))
    assert date_reads == [str(photo)]

    date_reads.clear()
    cache_manager.build_cache(str(photos))

    with open_database() as connection:
        row = connection.execute(
            """
            SELECT photo_date, file_size, file_mtime_ns
            FROM photos WHERE path = ?
            """,
            (str(photo),),
        ).fetchone()

    assert date_reads == []
    assert row == (
        photo_date.isoformat(),
        os.path.getsize(photo),
        os.stat(photo).st_mtime_ns,
    )


def test_index_refreshes_date_when_file_changes(tmp_path, monkeypatch):
    """A changed file's date is read again and its fingerprint is updated."""
    photos = tmp_path / "photos_changed"
    photos.mkdir()
    photo = photos / "photo.jpg"
    make_image(str(photo))
    setup_cache_dirs(tmp_path)

    old_date = cache_manager.datetime.date(2012, 1, 15)
    new_date = cache_manager.datetime.date(2013, 2, 16)
    monkeypatch.setattr(cache_manager, "get_photo_date", lambda _path: old_date)
    cache_manager.build_cache(str(photos))

    with open(photo, "ab") as image_file:
        image_file.write(b"changed")

    date_reads = []

    def read_changed_photo_date(path):
        date_reads.append(path)
        return new_date

    monkeypatch.setattr(cache_manager, "get_photo_date", read_changed_photo_date)
    cache_manager.build_cache(str(photos))

    with open_database() as connection:
        row = connection.execute(
            """
            SELECT photo_date, file_size, file_mtime_ns
            FROM photos WHERE path = ?
            """,
            (str(photo),),
        ).fetchone()

    assert date_reads == [str(photo)]
    assert row == (
        new_date.isoformat(),
        os.path.getsize(photo),
        os.stat(photo).st_mtime_ns,
    )


def test_index_includes_new_file(tmp_path, monkeypatch):
    """New photos are indexed and their date metadata is read during rebuild."""
    photos = tmp_path / "photos_new"
    photos.mkdir()
    existing_photo = photos / "existing.jpg"
    make_image(str(existing_photo))
    setup_cache_dirs(tmp_path)

    existing_date = cache_manager.datetime.date(2012, 1, 15)
    monkeypatch.setattr(
        cache_manager, "get_photo_date", lambda _path: existing_date
    )
    cache_manager.build_cache(str(photos))

    new_photo = photos / "new.jpg"
    make_image(str(new_photo))
    new_date = cache_manager.datetime.date(2013, 2, 16)
    date_reads = []

    def read_new_photo_date(path):
        date_reads.append(path)
        return new_date

    monkeypatch.setattr(cache_manager, "get_photo_date", read_new_photo_date)
    cache_manager.build_cache(str(photos))

    with open_database() as connection:
        rows = connection.execute(
            "SELECT path, photo_date FROM photos ORDER BY path"
        ).fetchall()

    assert date_reads == [str(new_photo)]
    assert dict(rows) == {
        str(existing_photo): existing_date.isoformat(),
        str(new_photo): new_date.isoformat(),
    }


def test_same_day_keys_is_set(tmp_path):
    """Verify SAME_DAY_KEYS is a set for O(1) lookup performance."""
    photos = Path(str(tmp_path) + "_photos_set")
    photos.mkdir(parents=True, exist_ok=True)

    today = cache_manager.datetime.date.today()
    same_name = f"{today.strftime('%Y%m%d')}_test.jpg"
    same_path = photos / same_name
    make_image(str(same_path))

    setup_cache_dirs(tmp_path)

    # Reset SAME_DAY_KEYS
    G.SAME_DAY_KEYS = set()

    cache_manager.build_cache(str(photos))

    # Verify it's a set, not a list
    assert isinstance(G.SAME_DAY_KEYS, set)
    # Should have at least one key
    assert len(G.SAME_DAY_KEYS) >= 1


def test_prune_orphaned_metadata_removes_stale_json(tmp_path):
    """Test that orphaned .json metadata files are removed."""
    _, cache_dir_photo = setup_cache_dirs(tmp_path)

    # Create an orphaned metadata file (no corresponding .jpg)
    orphan_meta = os.path.join(cache_dir_photo, "orphan123.jpg.json")
    with open(orphan_meta, "w", encoding="utf-8") as f:
        f.write('{"width": 100, "height": 100, "mime_type": "image/jpeg"}')

    # Create a valid image + metadata pair
    valid_img = os.path.join(cache_dir_photo, "valid456.jpg")
    valid_meta = os.path.join(cache_dir_photo, "valid456.jpg.json")
    make_image(valid_img)
    with open(valid_meta, "w", encoding="utf-8") as f:
        f.write('{"width": 100, "height": 80, "mime_type": "image/jpeg"}')

    assert os.path.exists(orphan_meta)
    assert os.path.exists(valid_meta)

    cache_manager.prune_orphaned_metadata()

    # Orphaned metadata should be removed
    assert not os.path.exists(orphan_meta)
    # Valid metadata should remain
    assert os.path.exists(valid_meta)
    assert os.path.exists(valid_img)


def test_prune_cache_removes_metadata_with_image(tmp_path):
    """Test that metadata files are removed when their images are pruned."""
    _, cache_dir_photo = setup_cache_dirs(tmp_path)

    # Set a low cache limit
    original_limit_enabled = G.CACHE_LIMIT_ENABLED
    original_limit = G.CACHE_LIMIT
    G.CACHE_LIMIT_ENABLED = True
    G.CACHE_LIMIT = 1
    G.CACHE_COUNT = 3
    G.SAME_DAY_KEYS = set()

    # Create 3 cached images with metadata
    for i in range(3):
        img_path = os.path.join(cache_dir_photo, f"img{i}.jpg")
        meta_path = img_path + ".json"
        make_image(img_path)
        with open(meta_path, "w", encoding="utf-8") as f:
            f.write('{"width": 100, "height": 80, "mime_type": "image/jpeg"}')

    # Verify all 3 images and metadata exist
    assert len([f for f in os.listdir(cache_dir_photo) if f.endswith(".jpg")]) == 3
    assert len([f for f in os.listdir(cache_dir_photo) if f.endswith(".json")]) == 3

    cache_manager.prune_cache()

    # After pruning, we should have at most CACHE_LIMIT images
    remaining_images = [f for f in os.listdir(cache_dir_photo) if f.endswith(".jpg")]
    remaining_meta = [f for f in os.listdir(cache_dir_photo) if f.endswith(".json")]

    assert len(remaining_images) <= G.CACHE_LIMIT + 1
    # Metadata count should match or be less than image count
    assert len(remaining_meta) <= len(remaining_images)

    # Restore original values
    G.CACHE_LIMIT_ENABLED = original_limit_enabled
    G.CACHE_LIMIT = original_limit


def test_write_and_get_image_metadata(tmp_path):
    """Test writing and reading image metadata."""
    _, cache_dir_photo = setup_cache_dirs(tmp_path)

    cache_file = os.path.join(cache_dir_photo, "testmeta.jpg")
    make_image(cache_file)

    # Write metadata
    photo_date = cache_manager.datetime.date(2012, 1, 15)
    result = cache_manager.write_image_metadata(
        cache_file, 800, 600, "image/jpeg", photo_date
    )
    assert result is True

    # Read it back
    width, height, mime_type = cache_manager.get_image_metadata(cache_file)
    assert width == 800
    assert height == 600
    assert mime_type == "image/jpeg"
    assert not os.path.exists(cache_file + ".json")
    with open_database() as connection:
        metadata = connection.execute(
            """
            SELECT width, height, mime_type, photo_date
            FROM image_metadata WHERE cache_path = ?
            """,
            (cache_file,),
        ).fetchone()
    assert metadata == (800, 600, "image/jpeg", photo_date.isoformat())


def test_parse_date_from_filename_ignores_identifier_numbers(caplog):
    """Invalid number sequences in identifiers should not produce date errors."""
    filenames = (
        "f9ebd560-ffd4-4427-8def-5134528676f2.JPG",
        "Snapchat-3491505695126234224.jpg",
        ".facebook_1531849802989.jpg",
        "B5A7AECF-A740-4FE9-AD62-519007598302.JPG",
    )

    with caplog.at_level(logging.ERROR, logger="slideshow"):
        assert all(
            cache_manager.parse_date_from_filename(filename) is None
            for filename in filenames
        )

    assert not caplog.records
    assert cache_manager.parse_date_from_filename("IMG_2020-02-10_1130.jpg") == (
        cache_manager.datetime.date(2020, 2, 10)
    )


def test_prune_cache_skips_when_limit_disabled(tmp_path):
    """Test that prune_cache does nothing when cache limit is disabled."""
    _, cache_dir_photo = setup_cache_dirs(tmp_path)

    original_limit_enabled = G.CACHE_LIMIT_ENABLED
    original_limit = G.CACHE_LIMIT
    try:
        G.CACHE_LIMIT_ENABLED = False
        G.CACHE_LIMIT = 1
        G.CACHE_COUNT = 3
        G.SAME_DAY_KEYS = set()

        for i in range(3):
            img_path = os.path.join(cache_dir_photo, f"nolimit{i}.jpg")
            make_image(img_path)

        cache_manager.prune_cache()

        remaining_images = [
            f for f in os.listdir(cache_dir_photo) if f.endswith(".jpg")
        ]
        assert len(remaining_images) == 3
        assert G.CACHE_COUNT == 3
    finally:
        G.CACHE_LIMIT_ENABLED = original_limit_enabled
        G.CACHE_LIMIT = original_limit


def test_prune_cache_preserves_same_day_from_sqlite_index(tmp_path):
    """Pruning should preserve same-day cache entries from the SQLite index."""
    cache_dir, cache_dir_photo = setup_cache_dirs(tmp_path)

    photos = tmp_path / "photos_protect"
    photos.mkdir(parents=True, exist_ok=True)

    today = cache_manager.datetime.date.today()
    same_source = photos / f"{today.strftime('%Y%m%d')}_same.jpg"
    other_source = photos / "20190101_other.jpg"
    make_image(str(same_source))
    make_image(str(other_source))

    same_hash = cache_manager.hashlib.md5(str(same_source).encode()).hexdigest()
    other_hash = cache_manager.hashlib.md5(str(other_source).encode()).hexdigest()

    same_cached = os.path.join(cache_dir_photo, f"{same_hash}.jpg")
    other_cached = os.path.join(cache_dir_photo, f"{other_hash}.jpg")
    make_image(same_cached)
    make_image(other_cached)

    with open_database() as connection:
        connection.execute(
            "INSERT INTO photos (path, same_day) VALUES (?, 1)", (str(same_source),)
        )

    original_limit_enabled = G.CACHE_LIMIT_ENABLED
    original_limit = G.CACHE_LIMIT
    try:
        G.CACHE_LIMIT_ENABLED = True
        G.CACHE_LIMIT = 1
        G.SAME_DAY_KEYS = set()
        G.CACHE_COUNT = 0

        cache_manager.prune_cache()

        assert os.path.exists(same_cached)
        assert not os.path.exists(other_cached)
    finally:
        G.CACHE_LIMIT_ENABLED = original_limit_enabled
        G.CACHE_LIMIT = original_limit


def test_pick_file_interleaves_non_same_day_when_cycle_hit(tmp_path):
    """After SAME_DAY_CYCLE same-day picks, a non-same-day photo should be served."""
    photos = tmp_path / "photos_mix"
    photos.mkdir(parents=True, exist_ok=True)

    today = cache_manager.datetime.date.today()
    same_a = photos / f"{today.strftime('%Y%m%d')}_a.jpg"
    same_b = photos / f"{today.strftime('%Y%m%d')}_b.jpg"
    other = photos / "20190101_other.jpg"
    make_image(str(same_a))
    make_image(str(same_b))
    make_image(str(other))

    setup_cache_dirs(tmp_path)
    cache_manager.build_cache(str(photos))

    original_cycle = G.SAME_DAY_CYCLE
    G.SAME_DAY_CYCLE = 1

    try:
        with G.app.test_request_context("/"):
            # First pick should be same-day.
            first = cache_manager.pick_file(str(photos))
            assert first is not None
            assert os.path.basename(first) in {same_a.name, same_b.name}

            # Second pick should be forced from non-same-day pool.
            second = cache_manager.pick_file(str(photos))
            assert second is not None
            assert os.path.basename(second) == other.name
    finally:
        G.SAME_DAY_CYCLE = original_cycle


def test_pick_file_does_not_loop_same_day_after_exhaustion(tmp_path):
    """Once same-day list is exhausted, picker should stay on general pool for today."""
    photos = tmp_path / "photos_exhaust"
    photos.mkdir(parents=True, exist_ok=True)

    today = cache_manager.datetime.date.today()
    same_a = photos / f"{today.strftime('%Y%m%d')}_a.jpg"
    same_b = photos / f"{today.strftime('%Y%m%d')}_b.jpg"
    other = photos / "20190101_other.jpg"
    make_image(str(same_a))
    make_image(str(same_b))
    make_image(str(other))

    setup_cache_dirs(tmp_path)
    cache_manager.build_cache(str(photos))

    original_cycle = G.SAME_DAY_CYCLE
    G.SAME_DAY_CYCLE = 100

    try:
        with G.app.test_request_context("/"):
            first = cache_manager.pick_file(str(photos))
            second = cache_manager.pick_file(str(photos))
            third = cache_manager.pick_file(str(photos))

            assert first is not None and os.path.basename(first) in {
                same_a.name,
                same_b.name,
            }
            assert second is not None and os.path.basename(second) in {
                same_a.name,
                same_b.name,
            }
            assert third is not None and os.path.basename(third) == other.name

            # Simulate an unexpected index reset and verify exhaustion guard still holds.
            state = {
                "photo_date": str(today),
                "photo_index": 0,
                "photo_served": 0,
                "same_day_exhausted_date": str(today),
            }
            fourth = cache_manager.pick_file(str(photos), state=state)
            assert fourth is not None and os.path.basename(fourth) == other.name
    finally:
        G.SAME_DAY_CYCLE = original_cycle
