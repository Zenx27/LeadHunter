"""Чтение, действия и Streamlit AppTest без реальной сети."""

import io
from pathlib import Path
import subprocess
from bs4 import BeautifulSoup

from openpyxl import load_workbook
import pytest

from leadhunter import dashboard
from leadhunter.cli import main
from leadhunter.models import Business, CatalogBusiness, ParseResult
from leadhunter.storage.database import Database


def populate(path):
    with Database(path) as db:
        run=db.start_run('https://2gis.kz/almaty/search/beauty','Алматы','beauty',10)
        db.save_result(run,None,ParseResult(businesses=[CatalogBusiness('2gis','branch',1,
            'https://2gis.kz/almaty/firm/1','Алматы','beauty','2026-10-18T00:00:00+00:00',name='Салон')],found=1))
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
    assert dashboard.filter_leads(rows,city='Астана') == []
    assert len(dashboard.filter_leads(rows,city='Алматы')) == 1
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


def table_dom(app):
    return BeautifulSoup(app.get('html')[0].proto.body, 'html.parser')


def test_panel_load_no_network_or_writes(app):
    at,path=app
    before=path.read_bytes()
    assert at.metric[0].value == '1'
    assert len(table_dom(at).select('tbody tr')) == 1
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


def test_panel_has_no_osm_controls_and_opening_does_not_search(app, monkeypatch):
    at,path=app
    calls=[]
    monkeypatch.setattr(dashboard,'run_action',lambda args: calls.append(args) or (0,'mock'))
    # AppTest исполняет файл как __main__, поэтому его глобальные функции не патчим.
    # Без разрешения subprocess вообще не должен вызываться.
    monkeypatch.setattr(subprocess,'run',lambda *a,**k: pytest.fail('Network action without consent'))
    button(at,'Обновить').click().run()
    assert not at.exception
    assert not any('OSM' in w.label for w in at.expander)
    assert not any(w.label == 'Найти организации' for w in at.button)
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
    at.checkbox(key='site_consent_1').check()
    button(at,'Проверить сайт').click().run()
    assert not at.exception and calls[-1][3] == 'check-sites'
    assert '--business-id' in calls[-1]


def test_panel_twogis_button_uses_explicit_cli_action(app, monkeypatch):
    at, path = app
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, '2GIS offline mock', '')
    monkeypatch.setattr(subprocess, 'run', run)
    assert not calls
    next(w for w in at.selectbox if w.label == 'Регион поиска').set_value('kyzylorda')
    button(at, 'Найти в 2ГИС и сохранить контакты').click().run()
    assert not at.exception
    assert calls[0][3:] == ['search-2gis', '--category', 'beauty', '--limit', '10', '--region', 'kyzylorda', '--db', str(path)]


def test_panel_shows_catalog_contacts_and_links(app):
    from leadhunter.models import CatalogBusiness
    at, path = app
    with Database(path) as db:
        run = db.start_run('https://2gis.kz', 'Алматы', 'beauty', 1)
        db.save_result(run, None, ParseResult(businesses=[CatalogBusiness(
            source='2gis', source_type='branch', source_id=70000001000000001,
            source_url='https://2gis.kz/astana/firm/70000001000000001', city='Астана',
            category='beauty', checked_at='2026-10-18T00:00:00+00:00', name='Контактный салон',
            phone='+7 727 000 00 00', email='salon@example.org',
            social_links='whatsapp: https://wa.me/77270000000',
        )], found=1))
    at.run()
    assert not at.exception
    table = table_dom(at)
    assert '+7 727 000 00 00' in table.get_text()
    assert 'salon@example.org' in table.get_text()
    next(w for w in at.selectbox if w.label == 'Организация для проверки').set_value(2).run()
    assert not at.exception
    links = at.get('link_button')
    assert any(link.label == 'Открыть WhatsApp' for link in links)
    assert table.select_one('a[href="https://wa.me/77270000000"]')
    assert 'Соцсети / WhatsApp' not in [h.get_text() for h in table.select('th')]
    next(w for w in at.selectbox if w.label == 'Город в таблице').set_value('Астана').run()
    assert not at.exception
    table = table_dom(at)
    assert len(table.select('tbody tr')) == 1 and 'Астана' in table.get_text()


def test_panel_new_batches_reset_filters_and_clear_exhausted_results(app, monkeypatch):
    from test_batches import source_with_two
    at, path = app
    monkeypatch.setattr('leadhunter.search.TwoGisSource', source_with_two)
    def run(args, **kwargs):
        code = main(args[3:])
        return subprocess.CompletedProcess(args, code, 'mocked HTTP, real SQLite', '')
    monkeypatch.setattr(subprocess, 'run', run)
    next(w for w in at.text_input if w.label == 'Название содержит').set_value('нет такого').run()
    next(w for w in at.checkbox if w.label == 'Только приоритетные').check().run()
    next(w for w in at.number_input if w.label == 'Лимит карточек 2ГИС').set_value(1)
    button(at, 'Найти в 2ГИС и сохранить контакты').click().run()
    assert not at.exception and at.metric[0].value == '1'
    assert at.text_input(key='result_query').value == ''
    assert not at.checkbox(key='result_priority').value
    with Database(path, readonly=True) as db:
        first_ids = {r['source_id'] for r in db.businesses()}
    button(at, 'Найти в 2ГИС и сохранить контакты').click().run()
    assert not at.exception and at.metric[0].value == '1'
    with Database(path, readonly=True) as db:
        assert first_ids.isdisjoint(r['source_id'] for r in db.businesses())
    button(at, 'Найти в 2ГИС и сохранить контакты').click().run()
    assert not at.exception and at.metric[0].value == '0'
    assert not at.get('html')
