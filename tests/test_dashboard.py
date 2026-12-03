"""Чтение, действия и Streamlit AppTest без реальной сети."""

import io
from pathlib import Path
import subprocess

from openpyxl import load_workbook
import pytest

from leadhunter import dashboard
from leadhunter.cli import main
from leadhunter.models import Business, ParseResult
from leadhunter.storage.database import Database


def populate(path):
    with Database(path) as db:
        run=db.start_run('https://example.org','Алматы','beauty',30)
        db.save_result(run,1,ParseResult(businesses=[Business('node',1,'Алматы','beauty','2026-10-18T00:00:00+00:00',name='Салон')],found=1))
        db.score_all()


def test_read_missing_does_not_create(tmp_path):
    assert dashboard.read_snapshot(tmp_path/'missing.sqlite3') == ([],[])
    assert list(tmp_path.iterdir()) == []


def test_filters_and_download(tmp_path):
    path=tmp_path/'db.sqlite3';populate(path)
    rows,runs=dashboard.read_snapshot(path)
    assert len(dashboard.filter_leads(rows)) == 1
    assert len(dashboard.filter_leads(rows,query='САЛ')) == 1
    assert dashboard.filter_leads(rows,priority_only=True) == []
    assert dashboard.filter_leads(rows,completeness='complete') == []
    assert dashboard.filter_leads(rows,status='do_not_contact') == []
    wb=load_workbook(io.BytesIO(dashboard.excel_bytes(rows,runs)))
    assert wb['Leads'].max_row == 2
    wb.close()


def test_action_uses_current_python_no_shell(monkeypatch):
    calls=[]
    def run(args, **kwargs):
        calls.append((args,kwargs))
        return subprocess.CompletedProcess(args,0,'done','')
    monkeypatch.setattr(dashboard.subprocess,'run',run)
    assert dashboard.run_action(['score','--db','path with spaces.sqlite3']) == (0,'done')
    args,kw=calls[0]
    assert args[1:3] == ['-m','leadhunter']
    assert args[-1] == 'path with spaces.sqlite3'
    assert not kw.get('shell') and kw['timeout'] == 600


def test_action_timeout(monkeypatch):
    def run(*a,**k): raise subprocess.TimeoutExpired('cmd',600)
    monkeypatch.setattr(dashboard.subprocess,'run',run)
    assert dashboard.run_action(['score'])[0] == 1


def test_ui_launch_localhost_and_optional_package(monkeypatch, tmp_path):
    import importlib.util
    calls=[]
    monkeypatch.setattr(importlib.util,'find_spec',lambda name: object())
    monkeypatch.setattr(subprocess,'call',lambda args,**kwargs: calls.append((args,kwargs)) or 0)
    assert main(['ui','--db',str(tmp_path/'db.sqlite3')]) == 0
    args,kw=calls[0]
    assert '--server.address=127.0.0.1' in args and '--browser.gatherUsageStats=false' in args
    assert kw['env']['LEADHUNTER_UI_DATABASE'] == str(tmp_path/'db.sqlite3')
    assert main(['ui','--port','80']) == 2
    monkeypatch.setattr(importlib.util,'find_spec',lambda name: None)
    assert main(['ui']) == 1


@pytest.fixture
def app(tmp_path, monkeypatch):
    testing=pytest.importorskip('streamlit.testing.v1')
    path=tmp_path/'db.sqlite3';populate(path)
    monkeypatch.setenv('LEADHUNTER_UI_DATABASE',str(path))
    app=testing.AppTest.from_file(str(Path(dashboard.__file__))).run(timeout=30)
    assert not app.exception
    return app,path


def button(app,label):
    return next(b for b in app.button if b.label==label)


def test_panel_load_no_network_or_writes(app):
    at,path=app
    before=path.read_bytes()
    assert at.metric[0].value == '1'
    assert len(at.dataframe[0].value)==1
    button(at,'Обновить').click().run()
    assert not at.exception and path.read_bytes()==before


def test_panel_saves_status_to_sqlite_and_retains_note(app):
    at,path=app
    next(w for w in at.selectbox if w.label=='Статус контакта').set_value('do_not_contact')
    at.text_area[0].set_value('Не писать')
    button(at,'Сохранить статус и заметку').click().run()
    assert not at.exception
    with Database(path,readonly=True) as db:
        row=db.export_businesses()[0]
    assert row['contact_status']=='do_not_contact' and row['note']=='Не писать'
    at.run()
    assert next(w for w in at.selectbox if w.label=='Статус контакта').value=='do_not_contact'


def test_panel_search_requires_explicit_consent(app, monkeypatch):
    at,path=app
    calls=[]
    monkeypatch.setattr(dashboard,'run_action',lambda args: calls.append(args) or (0,'mock'))
    # AppTest исполняет файл как __main__, поэтому его глобальные функции не патчим.
    # Без разрешения subprocess вообще не должен вызываться.
    monkeypatch.setattr(subprocess,'run',lambda *a,**k: pytest.fail('Network action without consent'))
    button(at,'Найти организации').click().run()
    assert not at.exception
    assert any('Отметьте' in w.value for w in at.warning)
    assert not calls


def test_panel_filters_and_export(app):
    at,path=app
    next(w for w in at.text_input if w.label=='Название содержит').set_value('нет такого салона').run()
    assert not at.exception
    assert any('Показано 0 из 1' in c.value for c in at.caption)
    next(w for w in at.text_input if w.label=='Название содержит').set_value('').run()
    button(at,'Подготовить Excel по фильтру').click().run()
    assert not at.exception
    assert len(at.get('download_button'))==1


def test_panel_score_button_uses_cli(app, monkeypatch):
    at,path=app
    calls=[]
    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args,0,'Оценено: 1','')
    monkeypatch.setattr(subprocess,'run',run)
    button(at,'Пересчитать рейтинг').click().run()
    assert not at.exception
    assert calls[0][3:] == ['score','--db',str(path),'--threshold','60']
    assert any('Действие выполнено' in s.value for s in at.success)


def test_panel_explicit_search_and_site_consent(app, monkeypatch):
    at,path=app
    calls=[]
    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args,0,'mock offline','')
    monkeypatch.setattr(subprocess,'run',run)
    button(at,'Проверить сайт').click().run()
    assert not at.exception and not calls
    at.checkbox(key='search_consent').check()
    button(at,'Найти организации').click().run()
    assert not at.exception and calls[-1][3] == 'search'
    assert calls[-1][-2:] == ['--retries','0']
    at.checkbox(key='site_consent_1').check()
    button(at,'Проверить сайт').click().run()
    assert not at.exception and calls[-1][3] == 'check-sites'
    assert '--business-id' in calls[-1]
