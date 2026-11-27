from datetime import datetime, timedelta, timezone
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from backend.area_access import (AreaAccessService, AreaRegistration, CaptureSnapshot, Registration,
                                 overlaps, record_postgres_access, transition_allowed, verify_access)


START = datetime(2026, 11, 27, tzinfo=timezone.utc)
END = START + timedelta(days=1)


def decision(registrations, *, at=START, source='IP_CAMERA', verified=True):
    return verify_access(source, 'ENTRY', verified_plate=True, verified_province=verified,
                         area_id='fixture-area', detected_at=at, registrations=registrations)


def test_access_uses_detection_time_and_isolates_mp4():
    approved = Registration('fixture', 'APPROVED', START, END)
    assert decision([approved]) == ('AUTHORIZED', 'fixture')
    assert decision([approved], at=END) == ('EXPIRED', 'fixture')
    assert decision([approved], at=START - timedelta(seconds=1)) == ('NOT_YET_VALID', 'fixture')
    assert decision([approved], source='MP4') is None
    assert decision([approved], verified=False) == ('REVIEW', None)
    assert decision([approved, Registration('other', 'APPROVED', START)]) == ('REVIEW', None)
    assert decision([]) == ('NOT_REGISTERED', None)


@pytest.mark.parametrize(('status', 'expected'), [('PENDING', 'PENDING_APPROVAL'),
                                                  ('REJECTED', 'REJECTED'), ('REVOKED', 'REVOKED')])
def test_unapproved_registrations_never_authorize_access(status, expected):
    assert decision([Registration('fixture', status, START, END)]) == (expected, 'fixture')


def test_approval_is_terminal_after_revocation_and_periods_are_half_open():
    assert transition_allowed('PENDING', 'APPROVED')
    assert transition_allowed('APPROVED', 'REVOKED')
    assert not transition_allowed('REVOKED', 'APPROVED')
    first = Registration('first', 'APPROVED', START, END)
    assert not overlaps(first, Registration('adjacent', 'APPROVED', END))
    assert overlaps(first, Registration('overlapping', 'APPROVED', START))
    with pytest.raises(ValueError, match='invalid_registration_period'):
        Registration('invalid', 'PENDING', START, START)


def test_area_service_authorizes_transitions_and_records_camera_snapshot():
    class FixtureRepository:
        def __init__(self):
            self.records = {}
            self.audits = []
            self.accesses = []

        def transaction(self):
            return nullcontext(self)

        def can_manage(self, actor_id, area_id):
            return (actor_id, area_id) == ('fixture-actor', 'area-a')

        def registration(self, registration_id):
            return self.records[registration_id]

        def matching_registrations(self, area_id, plate, province):
            return [record for record in self.records.values()
                    if (record.area_id, record.plate, record.province) == (area_id, plate, province)]

        def insert_registration(self, record, actor_id):
            self.records[record.period.registration_id] = record

        update_registration = insert_registration

        def audit(self, *entry):
            self.audits.append(entry)

        def record_access(self, *entry):
            self.accesses.append(entry)

    repository = FixtureRepository()
    service = AreaAccessService(repository)
    registration = AreaRegistration(Registration('reg-a', 'PENDING', START, END), 'area-a', 'plate', 'province', 'VISITOR')
    with pytest.raises(PermissionError):
        service.register(registration, actor_id='unauthorized', at=START)
    service.register(registration, actor_id='fixture-actor', at=START)
    with pytest.raises(ValueError, match='overlapping_registration'):
        service.register(registration, actor_id='fixture-actor', at=START)
    service.change_status('reg-a', 'APPROVED', actor_id='fixture-actor', reason='verified', at=START)
    snapshot = CaptureSnapshot('IP_CAMERA', 'camera-a', 'area-a', 'EXIT')
    evidence = dict(plate='plate', province='province', plate_verified=True, province_verified=True, detected_at=START)
    assert service.check_event('event-a', snapshot, **evidence) == 'AUTHORIZED'
    assert repository.accesses == [('event-a', snapshot, 'AUTHORIZED', 'reg-a', START)]
    assert service.check_event('video-a', CaptureSnapshot('MP4', 'camera-a', 'area-a', 'EXIT'), **evidence) is None
    service.change_status('reg-a', 'REVOKED', actor_id='fixture-actor', reason='cancelled', at=END)
    assert [entry[2] for entry in repository.audits] == ['REGISTER', 'APPROVED', 'REVOKED']
    assert len(repository.accesses) == 1


def test_postgres_access_uses_exact_identity_and_keeps_central_status_independent():
    calls = []

    def execute(query, params):
        calls.append((query, params))
        if 'FROM lpr.capture_sources' in query:
            return SimpleNamespace(fetchone=lambda: (7, 'camera-a', 'ENTRY'))
        if 'FROM lpr.area_vehicle_registrations' in query:
            return [(41, 'APPROVED', START, END)]
        return SimpleNamespace(fetchone=lambda: None)

    event = dict(id='event-a', source_kind='camera', source_id='camera-a', plate_number='กข ๑๒๓๔',
                 province='กรุงเทพมหานคร', vehicle_type='Car', validation_status='VALID',
                 ocr_consensus_status='CONFIRMED', province_status='VALID', registration_status='NOT_REGISTERED')
    db = SimpleNamespace(execute=execute)
    record_postgres_access(db, event | {'source_kind': 'video'}, START)
    assert not calls
    record_postgres_access(db, event, START)
    assert calls[-2][1][3:7] == (7, 'กข1234', 'กรุงเทพมหานคร', 'Car')
    assert calls[-1][1] == ('event-a', 41, 7, 'camera-a', 'ENTRY', 'AUTHORIZED', 'AUTHORIZED', START)
    assert event['registration_status'] == 'NOT_REGISTERED'
