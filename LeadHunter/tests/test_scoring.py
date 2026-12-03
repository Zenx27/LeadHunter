"""Этап D: независимые правила, сохранение статусов и настоящий round-trip XLSX."""

import json
import sqlite3

from openpyxl import load_workbook
import pytest

from leadhunter.cli import main
from leadhunter.discovery.detectors import inspect_html
from leadhunter.export.excel import COLUMNS, export_excel
from leadhunter.models import Business, ParseResult, WebsiteCheck, OUTREACH_STATUSES
from leadhunter.scoring import score_business
from leadhunter.storage.database import Database, SCHEMA, WEBSITE_MIGRATION

NOW = '2026-10-18T10:00:00+00:00'
URL = 'https://salon.example.org'


def save(db, items=None):
    items = items or [Business('node', 1, 'Алматы', 'beauty', NOW, website=URL, name='Салон')]
    run = db.start_run('https://example.org', 'Алматы', 'beauty', 30)
    db.save_result(run, 1, ParseResult(businesses=items, found=len(items)))
    return db.businesses()[0]['id']


def check(bid, **kwargs):
    return WebsiteCheck(bid, URL, checked_at=NOW, complete=True, outcome='complete',
                        bot_status='not_detected', booking_status='not_detected',
                        pages=[dict(url=URL, checked_at=NOW, outcome='checked')], **kwargs)


def full_row():
    proofs, _, _ = inspect_html(
        '<p>В нашем салоне работают 3 мастера.</p><a href="tel:+77271234567">Телефон салона</a>'.encode(), URL, NOW)
    return dict(id=1, category='beauty', check_complete=True, outcome='complete',
                bot_status='not_detected', booking_status='not_detected', check_pages=URL,
                checked_at=NOW, check_evidence=json.dumps(proofs),
                field_sources_json=json.dumps({'category': {'source_url': 'https://www.openstreetmap.org/node/1', 'checked_at': NOW}}))


def test_all_rules_have_evidence_and_total_100():
    result = score_business(full_row())
    assert result['score'] == 100 and not result['insufficient_data']
    assert sorted(r['points'] for r in result['score_reasons']) == [10, 10, 15, 20, 20, 25]
    assert all(r['source_url'] and r['checked_at'] and r['rule'] for r in result['score_reasons'])


@pytest.mark.parametrize('status,complete,expected', [('unknown', True, 55), ('detected', True, 55), ('not_detected', False, 45)])
def test_unknown_detected_or_partial_never_get_absence_points(status, complete, expected):
    row = full_row()
    row.update(bot_status=status, booking_status=status, check_complete=complete)
    result = score_business(row)
    assert result['score'] == expected
    assert not any(r['rule'].endswith('_not_detected') for r in result['score_reasons'])
    assert result['insufficient_data'] == (status == 'unknown' or not complete)


def test_osm_contact_and_website_without_check_get_no_bonus():
    row = dict(id=1, website=URL, phone='+77271234567', email='info@example.org', category='beauty')
    result = score_business(row)
    assert result['score'] == 0 and result['insufficient_data']


@pytest.mark.parametrize('threshold', [-1, 101, 1.5, True])
def test_invalid_threshold(threshold):
    with pytest.raises(ValueError):
        score_business(full_row(), threshold)


@pytest.mark.parametrize('html', [
    '<p>В нашем салоне работают 1 мастер.</p>',
    '<p>В нашем салоне будут работать 3 мастера.</p>',
    '<p>Если в нашем салоне работают 3 мастера.</p>',
    '<p>В нашем салоне работают 300 мастеров.</p>',
    '<a href="tel:+77271234567">Мастер Анна</a>',
    '<a href="tel:+77271234567">Написать нам</a>',
    '<a href="tel:+77271234567">+7 727 1234567</a>',
    '<a href="mailto:bad">Email салона</a>',
    '<a href="mailto:office@example.org?bcc=private@example.org">Email салона</a>',
])
def test_unproven_staff_and_personal_contacts_not_scored(html):
    evidence, _, _ = inspect_html(html.encode(), URL, NOW)
    assert not any(p['kind'] in {'business_contact', 'multiple_staff'} for p in evidence)


def test_business_email_evidence():
    proofs, _, _ = inspect_html(b'<a href="mailto:office@example.org">Email &#1089;&#1072;&#1083;&#1086;&#1085;&#1072;</a>', URL, NOW)
    assert proofs[0]['kind'] == 'business_contact'


def test_migrate_populated_v2_and_preserve_readonly(tmp_path):
    path = tmp_path / 'v2.sqlite3'
    with sqlite3.connect(path) as con:
        con.executescript(SCHEMA + WEBSITE_MIGRATION)
    with Database(path, readonly=True) as db:
        assert db.schema_version == 2
    # Populate v2 through old-compatible operations without triggering a migration.
    with sqlite3.connect(path) as con:
        con.execute("INSERT INTO businesses(source_type,source_id,city,category,source_url,tags_json,field_sources_json,first_seen_at,last_seen_at) VALUES ('node',1,'Алматы','beauty',?,'{}','{}',?,?)", (URL, NOW, NOW))
        con.execute("INSERT INTO website_checks(business_id,website_url,checked_at,outcome,complete,bot_status,booking_status,pages_json,evidence_json,access_json) VALUES(1,?,?,'complete',1,'not_detected','not_detected','[]','[]','[]')", (URL, NOW))
    with Database(path) as db:
        assert db.schema_version == 5
        assert len(db.businesses()) == len(db.website_checks(1)) == 1
        assert db.score_all() == 1
    with Database(path, readonly=True) as db:
        assert db.export_businesses()[0]['score_state'] == 'current'


def test_status_survives_search_checks_rescore_export_and_reopen(tmp_path):
    path, output = tmp_path / 'db.sqlite3', tmp_path / 'leads.xlsx'
    with Database(path) as db:
        bid = save(db)
        db.save_website_check(check(bid))
        db.set_outreach(bid, 'do_not_contact', note='=1+1', last_contact_at=NOW)
        db.score_all(threshold=60)
        row = db.export_businesses()[0]
        assert row['score'] == 65 and not row['priority'] and not row['insufficient_data']
        save(db)
        db.save_website_check(check(bid))
        assert db.export_businesses()[0]['score_state'] == 'stale'
        assert db.export_businesses()[0].get('score') is None
        db.score_all()
        export_excel(db.export_businesses(), db.runs(), output)
    with Database(path) as db:
        row = db.export_businesses()[0]
        assert row['contact_status'] == 'do_not_contact' and row['note'] == '=1+1'
        assert row['last_contact_at'] == NOW
        db.set_outreach(bid, 'reviewed')
        assert db.export_businesses()[0]['note'] == '=1+1'
    wb = load_workbook(output)
    values = dict(zip((k for k, _, _ in COLUMNS), (c.value for c in wb['Leads'][2])))
    assert values['contact_status'] == 'do_not_contact' and values['note'] == '=1+1'
    assert values['score'] == 65 and values['priority'] == 'Нет'
    assert len(wb['Leads'].data_validations.dataValidation) == 1
    assert all(c.data_type != 'f' for sheet in wb for row in sheet for c in row)
    wb.close()


def test_failed_check_and_changed_site_invalidate_score(tmp_path):
    with Database(tmp_path / 'db.sqlite3') as db:
        bid = save(db)
        db.save_website_check(check(bid))
        db.score_all()
        db.save_website_check(WebsiteCheck(bid, URL, outcome='partial', error='timeout'))
        assert db.export_businesses()[0]['score_state'] == 'stale'
        db.score_all()
        assert db.export_businesses()[0]['score'] == 10

        assert db.export_businesses()[0]['insufficient_data']
        db.save_website_check(check(bid))
        db.score_all()
        save(db, [Business('node', 1, 'Алматы', 'beauty', NOW, website='https://new.example.org')])
        db.score_all()
        assert db.export_businesses()[0]['score'] == 10


def test_failed_check_preserves_staff_and_contact_history_without_scoring_it(tmp_path):
    with Database(tmp_path / 'db.sqlite3') as db:
        bid = save(db)
        db.save_website_check(check(bid, evidence=json.loads(full_row()['check_evidence'])))
        db.save_website_check(WebsiteCheck(bid, URL, outcome='partial', error='timeout'))
        db.score_all()
        row = db.export_businesses()[0]
        assert row['score'] == 10 and row['insufficient_data']
        assert {p['kind'] for p in json.loads(row['previous_evidence'])} == {'multiple_staff', 'business_contact'}


@pytest.mark.parametrize('threshold,priority', [(65, True), (66, False), (0, True), (100, False)])
def test_threshold_boundary(tmp_path, threshold, priority):
    with Database(tmp_path / 'db.sqlite3') as db:
        bid = save(db)
        db.save_website_check(check(bid))
        db.score_all(threshold)
        assert db.export_businesses()[0]['priority'] is priority


def test_score_transaction_rollback(tmp_path, monkeypatch):
    with Database(tmp_path / 'db.sqlite3') as db:
        save(db, [Business('node', i, 'Алматы', 'beauty', NOW) for i in (1, 2)])
        original = score_business
        def fail_second(row, threshold):
            if row['source_id'] == 2:
                raise ValueError('invalid input')
            return original(row, threshold)
        monkeypatch.setattr('leadhunter.scoring.score_business', fail_second)
        with pytest.raises(ValueError):
            db.score_all()
        assert db.connection.execute('SELECT COUNT(*) FROM lead_scores').fetchone()[0] == 0


def test_cli_score_outreach_and_invalid_input(tmp_path):
    path = tmp_path / 'db.sqlite3'
    assert main(['score', '--db', str(path)]) == 1 and not path.exists()
    with Database(path) as db:
        save(db)
    assert main(['score', '--db', str(path)]) == 0
    for status in OUTREACH_STATUSES:
        assert main(['outreach', '--db', str(path), '--business-id', '1', '--status', status]) == 0
    for extra in (['--last-contact-at', 'yesterday'], ['--last-contact-at', '2026-10-18'], ['--note', 'x'*4001]):
        assert main(['outreach', '--db', str(path), '--business-id', '1', '--status', 'new', *extra]) == 1
    assert main(['outreach', '--db', str(path), '--business-id', '999', '--status', 'new']) == 1
    with pytest.raises(SystemExit) as exc:
        main(['score', '--threshold', '101'])
    assert exc.value.code == 2


def test_excel_sorted_all_records_and_safe_notes(tmp_path):
    with Database(tmp_path / 'db.sqlite3') as db:
        save(db, [Business('node', i, 'Алматы', 'beauty', NOW, website=URL, name=str(i)) for i in (1, 2, 3)])
        db.save_website_check(check(2))
        db.score_all()
        # A new lead without score remains in the export.
        save(db, [Business('way', 4, 'Алматы', 'beauty', NOW)])
        db.set_outreach(2, 'new', note='@SUM(A1)')
        path = tmp_path / 'export.xlsx'
        export_excel(db.export_businesses(), db.runs(), path)
    wb = load_workbook(path)
    keys = [k for k, _, _ in COLUMNS]
    rows = [dict(zip(keys, row)) for row in wb['Leads'].iter_rows(min_row=2, values_only=True)]
    assert [r['score'] for r in rows] == [65, 10, 10, None]
    assert rows[0]['id'] == '2' and rows[0]['note'] == '@SUM(A1)'
    assert rows[-1]['score_state'] == 'not_scored'
    assert wb['Leads'].auto_filter.ref == wb['Leads'].dimensions
    assert wb['Leads'].freeze_panes == 'A2'
    wb.close()
