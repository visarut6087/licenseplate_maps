from contextlib import nullcontext
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.analytics import aggregate, period_bounds


def test_bangkok_bounds_include_last_day_and_reject_invalid_span():
    start, end = period_bounds(date(2026, 11, 27), date(2026, 11, 28))
    assert start.utcoffset() == timedelta(hours=7)
    assert end - start == timedelta(days=2)
    with pytest.raises(HTTPException) as error:
        period_bounds(date(2026, 11, 28), date(2026, 11, 27))
    assert error.value.status_code == 422


def test_traffic_queries_are_read_only_and_separate_source_types():
    calls = []

    def execute(query, params=None):
        calls.append((query, params))
        return SimpleNamespace(
            fetchall=lambda: [(datetime(2026, 11, 27), 'Car', 'VALID', 'MATCHED', None, None, 3)],
            fetchone=lambda: (3, 2),
        )

    storage = SimpleNamespace(backend_name='postgresql', pool=SimpleNamespace(
        connection=lambda: nullcontext(SimpleNamespace(execute=execute))))
    day = date(2026, 11, 27)
    report = aggregate(storage, day, day, 'day', 'MP4')
    assert 'READ ONLY' in calls[0][0]
    assert all(params[-1] == 'MP4' for _, params in calls[1:])
    assert report['events'] == 3 and report['unique_plates'] == 2
    assert report['items'][0]['bucket'].isoformat() == '2026-11-27T00:00:00+07:00'
    with pytest.raises(HTTPException) as error:
        aggregate(SimpleNamespace(backend_name='sqlite'), day, day, 'day', 'MP4')
    assert error.value.status_code == 503
