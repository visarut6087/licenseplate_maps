"""Local map positions keyed by the canonical PostgreSQL area ID."""

import sqlite3
from contextlib import closing


def load_pins(directory):
    path = directory / 'pins.sqlite3'
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        return {area_id: {'latitude': latitude, 'longitude': longitude}
                for area_id, latitude, longitude in db.execute('SELECT area_id, latitude, longitude FROM pins')}


def save_pin(directory, area_id, latitude, longitude):
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / 'pins.sqlite3', timeout=5)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS pins (
            area_id TEXT NOT NULL PRIMARY KEY,
            latitude REAL NOT NULL CHECK(latitude BETWEEN -90 AND 90),
            longitude REAL NOT NULL CHECK(longitude BETWEEN -180 AND 180))""")
        db.execute("""INSERT INTO pins(area_id,latitude,longitude) VALUES (?,?,?)
            ON CONFLICT(area_id) DO UPDATE SET latitude=excluded.latitude, longitude=excluded.longitude""",
                   (area_id, latitude, longitude))
