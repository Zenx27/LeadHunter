"""Неповторяющиеся порции, очистка, память SQLite, пагинация и отдельные ссылки."""

from dataclasses import replace
import sqlite3

from bs4 import BeautifulSoup
import pytest

from leadhunter.models import ParseResult, WebsiteCheck
from leadhunter.presentation import result_table_html
from leadhunter.search import search_batch
from leadhunter.sources.twogis import TwoGisSource, search_url
from leadhunter.storage.database import Database
from leadhunter.utils.http import DownloadError
from leadhunter.utils.locks import process_lock
from leadhunter.utils.site_http import SiteResponse, SiteAccessError
from test_twogis import Fetcher, FIRM, CARD, STAMP, html, item, listing


SECOND = '70000001000000002'
SECOND_CARD = CARD.replace(FIRM, SECOND)


def source_with_two():
    second = item(SECOND)
    second['name'] = 'Второй салон'
    url = search_url('beauty')
    return TwoGisSource(Fetcher({url: SiteResponse(url, 200, listing([item(), second]), {'Content-Type': 'text/html'}),
                               SECOND_CARD: SiteResponse(SECOND_CARD, 200, html([second]), {'Content-Type': 'text/html'}, STAMP)}))


def test_consecutive_searches_replace_and_survive_restart(tmp_path):
    path = tmp_path / 'db.sqlite3'
    first, new, _ = search_batch(path, 'beauty', 1, source=source_with_two())
    assert new == 1 and first.next_page == 1
    with Database(path) as db:
        old_id = db.businesses()[0]['id']
        db.set_outreach(old_id, 'reviewed', note='Old note')
        db.save_website_check(WebsiteCheck(old_id, None))
        db.score_all()
    second, new, _ = search_batch(path, 'beauty', 1, source=source_with_two())
    assert new == 1 and second.seen_skipped == 1
    assert {b.source_id for b in first.businesses}.isdisjoint(b.source_id for b in second.businesses)
    with Database(path) as db:
        assert [r['source_id'] for r in db.businesses()] == [int(SECOND)]
        assert db.businesses()[0]['id'] > old_id
        assert db.seen_ids() == {int(FIRM), int(SECOND)}
        for table in ['outreach', 'website_checks', 'lead_scores']:
            assert db.connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
        with pytest.raises(ValueError):
            db.set_outreach(old_id, 'interested')  # Старая вкладка не меняет новый салон.
    empty, new, _ = search_batch(path, 'beauty', 1, source=source_with_two())
    assert not new and empty.exhausted
    with Database(path, readonly=True) as db:
        assert not db.businesses() and len(db.seen_ids()) == 2


def test_known_ids_skip_network_and_do_not_use_new_result_limit():
    source = source_with_two()
    result = source.search('beauty', 1, excluded_ids={int(FIRM)})
    assert [b.source_id for b in result.businesses] == [int(SECOND)]
    assert CARD not in [c[0] for c in source.fetcher.calls]
    assert result.seen_skipped == 1


def test_five_page_budget_cursor_and_global_memory(tmp_path):
    base = search_url('beauty')
    f = Fetcher()
    for page in range(1, 7):
        url = base if page == 1 else f'{base}/page/{page}'
        body = html([item()], f'<a href="{CARD}">old</a><a href="{base}/page/{page+1}">next</a>')
        f.responses[url] = SiteResponse(url, 200, body, {'Content-Type': 'text/html'})
    result = TwoGisSource(f).search('beauty', 1, excluded_ids={int(FIRM)})
    assert result.next_page == 6 and not result.businesses and result.truncated
    assert len(f.calls) == 6 and CARD not in [c[0] for c in f.calls]
    path = tmp_path / 'db.sqlite3'
    with Database(path) as db:
        run = db.begin_search(base, 'Алматы', 'beauty', 1)
        db.save_batch(run, result)
    f.calls.clear()
    # Сохранённая позиция применяется даже после нового открытия базы.
    search_batch(path, 'beauty', 1, source=TwoGisSource(f))
    assert f.calls[1][0] == base + '/page/6'
    with Database(path) as db:
        assert db.next_search_page(base, 'hairdresser') == 1
        assert int(FIRM) in db.seen_ids()


def test_failure_clears_current_but_not_memory_or_cursor(tmp_path):
    path = tmp_path / 'db.sqlite3'
    search_batch(path, 'beauty', 1, source=source_with_two())
    broken = source_with_two()
    broken.fetcher.responses[SECOND_CARD] = SiteAccessError('network_Timeout')
    with pytest.raises(DownloadError):
        search_batch(path, 'beauty', 1, source=broken)
    with Database(path) as db:
        assert not db.businesses() and db.seen_ids() == {int(FIRM)}
        assert db.next_search_page(search_url('beauty'), 'beauty') == 1
        assert db.runs()[-1]['status'] == 'error'
    recovered, _, _ = search_batch(path, 'beauty', 1, source=source_with_two())
    assert recovered.businesses[0].source_id == int(SECOND)


def test_clear_keeps_only_identifiers_and_is_idempotent(tmp_path):
    path = tmp_path / 'db.sqlite3'
    search_batch(path, 'beauty', 1, source=source_with_two())
    with Database(path) as db:
        db.clear_results()
        db.clear_results()
        assert not db.businesses() and db.seen_ids() == {int(FIRM)}
        fields = {r[1] for r in db.connection.execute('PRAGMA table_info(seen_businesses)')}
        assert not fields.intersection({'name', 'phone', 'email', 'address', 'social_links'})


def test_batch_save_is_atomic_on_bad_cursor_and_duplicate(tmp_path):
    path = tmp_path / 'db.sqlite3'
    row = source_with_two().search('beauty', 1).businesses[0]
    with Database(path) as db:
        run = db.begin_search(search_url('beauty'), 'Алматы', 'beauty', 1)
        with pytest.raises(sqlite3.IntegrityError):
            db.save_batch(run, ParseResult(businesses=[row], next_page=0))
        assert not db.businesses() and not db.seen_ids()
        db.save_batch(run, ParseResult(businesses=[row]))
        run2 = db.begin_search(search_url('beauty'), 'Алматы', 'beauty', 1)
        with pytest.raises(ValueError, match='Повторяющиеся'):
            db.save_batch(run2, ParseResult(businesses=[row]))
        assert not db.businesses() and db.seen_ids() == {int(FIRM)}


def test_search_lock_does_not_clear_other_batch(tmp_path):
    path = tmp_path / 'db.sqlite3'
    search_batch(path, 'beauty', 1, source=source_with_two())
    with process_lock(path.with_name(path.name + '.search.lock')) as acquired:
        assert acquired
        with pytest.raises(ValueError, match='уже выполняется'):
            search_batch(path, 'beauty', 1, source=source_with_two())
    with Database(path) as db:
        assert len(db.businesses()) == 1


def test_html_one_column_multiple_safe_independent_links():
    record = {'id': 1, 'name': '<script>alert(1)</script>', 'social_links':
              'instagram: https://instagram.com/first; instagram: https://instagram.com/second; telegram: javascript:alert(1)'}
    dom = BeautifulSoup(result_table_html([record]), 'html.parser')
    headers = [h.get_text() for h in dom.select('th')]
    assert headers.count('Instagram') == 1 and 'Instagram 2' not in headers
    cell = dom.select('tbody td')[headers.index('Instagram')]
    assert [a['href'] for a in cell.select('a')] == ['https://instagram.com/first', 'https://instagram.com/second']
    assert len(cell.select('br')) == 2 and not dom.select('script')
    assert all(a.get('target') == '_blank' for a in dom.select('a'))
    assert not dom.select('a[href^="javascript:"]')
