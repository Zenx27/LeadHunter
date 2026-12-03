"""Расписание, блокировки, Telegram и ошибки полностью без внешней сети."""

from dataclasses import replace
import json
from pathlib import Path
import sqlite3

import pytest
import requests

from leadhunter.automation.config import ScheduleConfig
from leadhunter.automation import notify, runner
from leadhunter.cli import main
from leadhunter.models import CatalogBusiness, ParseResult
from leadhunter.storage.database import Database


def config(tmp_path, **kwargs):
    return ScheduleConfig(True, tmp_path / 'data.sqlite3', tmp_path / 'exports', **kwargs)


def write_config(tmp_path, **kwargs):
    path = tmp_path / 'automation.json'
    path.write_text(json.dumps(dict(enabled=False, database='data.sqlite3', output_dir='exports', **kwargs)), encoding='utf-8')
    return path


def test_config_paths_disabled_and_dry_run_no_files(tmp_path, capsys):
    path = write_config(tmp_path)
    loaded = ScheduleConfig.load(path)
    assert loaded.database == tmp_path / 'data.sqlite3' and not loaded.enabled
    assert runner.run_due(loaded) == {'status': 'disabled'}
    assert main(['schedule', '--config', str(path), '--dry-run']) == 0
    assert main(['schedule', '--config', str(path), '--once']) == 0
    assert list(tmp_path.iterdir()) == [path]
    assert 'disabled' in capsys.readouterr().out


@pytest.mark.parametrize('field,value', [('enabled','false'),('notify_owner',1),('interval_hours',0),('interval_hours',23),('limit',51),('limit',True),('threshold',101),('city','Неизвестный город'),('category','any'),('token','secret'),('first_run_at','2026-10-18'),('first_run_at',123),('database',[]),('output_dir','')])
def test_invalid_config(tmp_path, field, value):
    path = write_config(tmp_path)
    data = json.loads(path.read_text());data[field] = value
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        ScheduleConfig.load(path)


def test_no_catchup_and_restart_throttle(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, 'run_pipeline', lambda c: calls.append(c) or {'new':1})
    conf = config(tmp_path)
    assert runner.run_due(conf, now=100)['status'] == 'success'
    assert runner.run_due(conf, now=101)['status'] == 'not_due'
    assert runner.run_due(replace(conf, category='hairdresser'), now=200)['status'] == 'not_due'
    assert len(calls) == 1
    # После долгого сна выполняется один поиск, не пачка пропущенных запусков.
    assert runner.run_due(conf, now=10*86400)['status'] == 'success'
    assert runner.run_due(conf, now=10*86400)['status'] == 'not_due'
    assert len(calls) == 2


def test_first_run_and_exclusive_lock(tmp_path, monkeypatch):
    conf = config(tmp_path, first_run_at=100)
    assert runner.run_due(conf, now=99)['status'] == 'not_due'
    lock = conf.database.with_name(conf.database.name+'.automation.sqlite3').with_suffix('.lock')
    with runner.process_lock(lock) as acquired:
        assert acquired
        assert runner.run_due(conf, now=100)['status'] == 'busy'
    with runner.process_lock(lock) as acquired:
        assert acquired


@pytest.mark.parametrize('error', [ValueError('bad body'), requests.Timeout('private URL'), KeyboardInterrupt()])
def test_failure_and_cancel_persist_backoff(tmp_path, monkeypatch, error):
    def fail(c):
        raise error
    monkeypatch.setattr(runner, 'run_pipeline', fail)
    conf = config(tmp_path)
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            runner.run_due(conf, now=100)
    else:
        assert runner.run_due(conf, now=100)['status'] == 'error'
    assert runner.run_due(conf, now=101)['status'] == 'not_due'
    state = conf.database.with_name(conf.database.name+'.automation.sqlite3')
    with sqlite3.connect(state) as conn:
        status, summary = conn.execute('SELECT last_status, summary FROM schedule_state').fetchone()
    assert status == ('interrupted' if isinstance(error, KeyboardInterrupt) else 'error')
    assert 'private URL' not in summary


class FakeSource:
    error = None
    result = None
    def search(self, category, limit, query=None, *, region, excluded_ids, start_page):
        assert region in {'almaty', 'astana'} and limit == 10
        if self.error:
            raise self.error
        if 1 in excluded_ids:
            return ParseResult(exhausted=True)
        return self.result or ParseResult(businesses=[CatalogBusiness(
            '2gis', 'branch', 1, f'https://2gis.kz/{region}/firm/1',
            'Астана' if region == 'astana' else 'Алматы', category, '2026-10-18T00:00:00+00:00')],found=1)


def test_pipeline_real_sqlite_and_excel_idempotence_no_site_checks(tmp_path, monkeypatch):
    from openpyxl import load_workbook
    monkeypatch.setattr(runner, 'TwoGisSource', FakeSource)
    monkeypatch.setattr('leadhunter.discovery.website.WebsiteChecker.check', lambda *a: pytest.fail('Site checking must be separate'))
    conf = config(tmp_path)
    first = runner.run_pipeline(conf)
    assert first['new'] == first['total'] == 1 and first['notification'] == 'disabled'
    with Database(conf.database) as db:
        db.set_outreach(1, 'do_not_contact')
    second = runner.run_pipeline(conf)
    assert second['new'] == 0 and second['total'] == 0
    assert first['output'] != second['output']
    with Database(conf.database) as db:
        assert not db.export_businesses() and db.seen_ids() == {1}
        assert db.website_checks(1) == []
    wb = load_workbook(first['output'])
    assert wb['Leads'].max_row == 2
    assert all(c.data_type != 'f' for sheet in wb for row in sheet for c in row)
    wb.close()


def test_pipeline_network_error_does_not_export(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, 'TwoGisSource', FakeSource)
    monkeypatch.setattr(FakeSource, 'error', requests.Timeout('private'))
    with pytest.raises(requests.Timeout):
        runner.run_pipeline(config(tmp_path))
    assert not (tmp_path/'exports').exists()
    with Database(tmp_path/'data.sqlite3') as db:
        assert db.runs()[-1]['status'] == 'error'


def test_notification_failure_does_not_undo_export_or_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, 'TwoGisSource', FakeSource)
    def fail(**kw):
        raise notify.NotificationError('Telegram HTTP 429; автоматического повтора нет')
    monkeypatch.setattr(runner, 'notify_owner', fail)
    monkeypatch.setattr(runner, 'owner_credentials', lambda: ('token', 1))
    conf = config(tmp_path, notify_owner=True)
    result = runner.run_due(conf, now=100)
    assert result['status'] == 'notification_error' and Path(result['output']).is_file()
    assert runner.run_due(conf, now=101)['status'] == 'not_due'
    # Повторная загрузка без новых записей не отправляет уведомление.
    assert runner.run_pipeline(conf)['notification'] == 'no_new_records'


def test_serve_stops_on_error_and_reloads_disabled_config(tmp_path, monkeypatch):
    path = write_config(tmp_path)
    data = json.loads(path.read_text());data['enabled'] = True;path.write_text(json.dumps(data))
    monkeypatch.setattr(runner, 'run_due', lambda c: {'status':'error'})
    assert runner.serve(path) == 1
    calls=[]
    monkeypatch.setattr(runner, 'run_due', lambda c: calls.append(c.enabled) or {'status':'success' if c.enabled else 'disabled'})
    def disable(seconds):
        assert seconds == 30
        data['enabled']=False;path.write_text(json.dumps(data))
    monkeypatch.setattr(runner.time, 'sleep', disable)
    assert runner.serve(path) == 0 and calls == [True, False]


@pytest.fixture
def credentials(monkeypatch):
    monkeypatch.setenv('LEADHUNTER_TELEGRAM_TOKEN', '12345:'+'a'*25)
    monkeypatch.setenv('LEADHUNTER_OWNER_CHAT_ID', '123')


class Response:
    status_code = 200
    def __init__(self, result):
        self.body = json.dumps({'ok':True, 'result':result}).encode()
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def iter_content(self, chunk): yield self.body


class Session:
    def __init__(self, chat=None):
        self.calls=[];self.chat=chat or {'id':123,'type':'private'}
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def post(self, url, **kwargs):
        self.calls.append((url,kwargs))
        assert kwargs['allow_redirects'] is False and kwargs['stream'] is True
        assert kwargs['timeout'] == (5,15)
        return Response(self.chat if url.endswith('/getChat') else {'message_id':1})


def test_notify_private_owner_only(credentials, monkeypatch):
    session=Session()
    monkeypatch.setattr(notify.requests, 'Session', lambda: session)
    notify.notify_owner(total=30,new=1,priority=0)
    assert len(session.calls) == 2 and not session.trust_env
    payload=session.calls[-1][1]['json']
    assert payload['chat_id'] == 123 and '30' in payload['text']
    assert 'parse_mode' not in payload


@pytest.mark.parametrize('chat', [{'id':123,'type':'group'}, {'id':999,'type':'private'}])
def test_notify_rejects_wrong_chat(credentials, monkeypatch, chat):
    session=Session(chat)
    monkeypatch.setattr(notify.requests, 'Session', lambda: session)
    with pytest.raises(notify.NotificationError):
        notify.notify_owner(total=1,new=1,priority=0)
    assert len(session.calls)==1


@pytest.mark.parametrize('owner', ['-100123','@channel','0','abc'])
def test_notify_rejects_group_or_username(credentials, monkeypatch, owner):
    monkeypatch.setenv('LEADHUNTER_OWNER_CHAT_ID', owner)
    with pytest.raises(notify.NotificationError):
        notify.owner_credentials()


@pytest.mark.parametrize('code', [302,401,403,429,500])
def test_notify_http_no_retry(credentials, code):
    session=Session()
    def response(url, **kwargs):
        session.calls.append(url)
        result=Response({});result.status_code=code;return result
    session.post=response
    with pytest.raises(notify.NotificationError, match=str(code)):
        notify._request(session,'secret','getChat',{})
    assert len(session.calls)==1


@pytest.mark.parametrize('body', [b'bad', b'[]', b'{"ok":false}', b'x'*65537],
                         ids=['invalid-json', 'array', 'not-ok', 'oversized'])
def test_notify_damaged_or_large_response(body):
    session=Session()
    result=Response({});result.body=body
    session.post=lambda *a,**k: result
    with pytest.raises(notify.NotificationError):
        notify._request(session,'secret','getChat',{})


def test_notify_timeout_redacts_token():
    session=Session()
    def fail(*a, **k): raise requests.Timeout('https://api.telegram.org/botSECRET/sendMessage')
    session.post=fail
    with pytest.raises(notify.NotificationError) as exc:
        notify._request(session,'SECRET','sendMessage',{})
    assert 'SECRET' not in str(exc.value)
