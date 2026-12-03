"""Регионы 2ГИС, кликабельные соцсети, архив OSM и новые выгрузки."""

from dataclasses import replace

from openpyxl import load_workbook
import pytest

from leadhunter import dashboard
from leadhunter.cli import main
from leadhunter.config import REGIONS, region_slug
from leadhunter.export.excel import export_excel
from leadhunter.models import Business, ParseResult
from leadhunter.sources.twogis import ORIGIN, TwoGisSource, parse_card, parse_search, search_url
from leadhunter.storage.database import Database
from leadhunter.utils.http import DownloadError
from leadhunter.utils.site_http import SiteResponse
from leadhunter.utils.socials import social_links, social_columns, social_values
from test_twogis import CARD, FIRM, STAMP, Fetcher, html, item


@pytest.mark.parametrize('region,city', list(REGIONS.items()))
def test_regions_urls_and_card_city_validation(region, city):
    salon = item()
    salon['adm_div'][0]['name'] = city
    url = f'{ORIGIN}/{region}/firm/{FIRM}'
    query_url = search_url('beauty', region=region)
    assert query_url.startswith(f'{ORIGIN}/{region}/search/')
    assert region_slug(city) == region_slug(region.upper()) == region
    result = parse_card(html([salon]), url, 'beauty', STAMP, region)
    assert result.city == city and result.source_url == url
    cards, _ = parse_search(html([salon], f'<a href="{url}">salon</a>'), query_url, 2)
    assert cards == [url]


@pytest.mark.parametrize('region', ['../almaty', 'https://evil.example.org', 'unknown', '', None])
def test_bad_regions_rejected_before_network(region):
    f = Fetcher()
    with pytest.raises(ValueError):
        TwoGisSource(f).search('beauty', 1, region=region)
    assert not f.calls


def test_city_alias_and_cross_region_card_rejected():
    assert region_slug('Нур-Султан') == 'astana'
    assert region_slug('Өскемен') == 'ustkam'
    with pytest.raises(DownloadError):
        parse_card(html([item()]), CARD, 'beauty', STAMP, 'astana')
    city = item()
    city['adm_div'][0]['name'] = 'Алматы'
    assert parse_card(html([city]), CARD.replace('/almaty/', '/astana/'), 'beauty', STAMP, 'astana') is None


def astana_fetcher():
    salon = item()
    salon['adm_div'][0]['name'] = 'Астана'
    listing_url = search_url('beauty', region='astana')
    card = CARD.replace('/almaty/', '/astana/')
    f = Fetcher({
        listing_url: SiteResponse(listing_url, 200, html([salon], f'<a href="{card}">salon</a>'), {'Content-Type': 'text/html'}),
        card: SiteResponse(card, 200, html([salon]), {'Content-Type': 'text/html'}, STAMP),
    })
    return f


def test_region_is_used_for_every_request_and_cli_history(tmp_path, monkeypatch):
    fetcher = astana_fetcher()
    monkeypatch.setattr('leadhunter.sources.twogis.SiteFetcher', lambda *a, **k: fetcher)
    path = tmp_path / 'db.sqlite3'
    assert main(['search-2gis', '--region', 'Астана', '--limit', '1', '--db', str(path)]) == 0
    assert all('/almaty/' not in call[0] for call in fetcher.calls)
    with Database(path, readonly=True) as db:
        assert db.businesses()[0]['city'] == 'Астана'
        assert db.runs()[0]['city'] == 'Астана' and '/astana/' in db.runs()[0]['endpoint']


def test_removed_search_command_has_no_network_or_db(tmp_path, capsys):
    path = tmp_path / 'db.sqlite3'
    with pytest.raises(SystemExit) as error:
        main(['search', '--city', 'Алматы', '--db', str(path)])
    assert error.value.code == 2 and not path.exists()
    with pytest.raises(SystemExit):
        main(['--help'])
    assert 'Overpass' not in capsys.readouterr().out


def test_social_separation_deduplication_and_unsafe_links():
    value = ('instagram: https://instagram.com/salon; whatsapp: https://wa.me/77270000000; '
             'instagram: https://instagram.com/second; instagram: https://instagram.com/salon; '
             'telegram: javascript:alert(1); instagram: https://instagram.com.evil.example.org/x; '
             'vkontakte: https://vk.com/salon')
    links = social_links(value)
    assert links['instagram'] == ['https://instagram.com/salon', 'https://instagram.com/second']
    assert not links['telegram']
    assert links['vk'] == ['https://vk.com/salon']
    assert social_values(value)['instagram'] == 'https://instagram.com/salon\n\nhttps://instagram.com/second'
    assert not any(key.endswith('_2') for key, _, _ in social_columns([{'social_links': value}]))


def test_excel_separate_clickable_socials_removed_metadata_and_colors(tmp_path):
    row = parse_card(html([item()]), CARD, 'beauty', STAMP)
    row = replace(row, social_links=row.social_links + '; instagram: https://instagram.com/second')
    path = tmp_path / 'db.sqlite3'
    with Database(path) as db:
        run = db.start_run(search_url('beauty'), 'Алматы', 'beauty', 1)
        db.save_result(run, None, ParseResult(businesses=[row], found=1))
        out = tmp_path / 'leads.xlsx'
        export_excel(db.export_businesses(), db.runs(), out)
        saved = db.businesses()[0]
        assert saved['latitude'] and saved['first_seen_at'] and saved['last_seen_at']
    wb = load_workbook(out)
    ws = wb['Leads']
    cells = {h.value: c for h, c in zip(ws[1], ws[2])}
    assert cells['Instagram'].value == 'https://instagram.com/salon_example\n\nhttps://instagram.com/second'
    assert cells['Instagram'].hyperlink is None
    assert 'Instagram 2' not in cells
    assert 'SocialLinks' in wb.sheetnames
    targets = [row[3].hyperlink.target for row in wb['SocialLinks'].iter_rows(min_row=2)]
    assert 'https://instagram.com/salon_example' in targets and 'https://instagram.com/second' in targets
    for label, url in [('WhatsApp', 'https://wa.me/77270000000'), ('Telegram', 'https://t.me/salon_example')]:
        assert cells[label].value == cells[label].hyperlink.target == url
        assert cells[label].font.underline == 'single'
    assert not cells['Facebook'].value and not cells['Facebook'].hyperlink
    for removed in ['Соцсети (из каталога)', 'Широта / центр', 'Долгота / центр', 'Первая загрузка (UTC)',
                    'Последняя загрузка (UTC)', 'Попытка проверки сайта (UTC)']:
        assert removed not in cells
    header_colors = {h.value: h.fill.fgColor.rgb for h in ws[1]}
    assert header_colors['Instagram'] != header_colors['WhatsApp'] != header_colors['Telegram']
    wb.close()


def test_legacy_osm_archived_and_never_used_in_panel_or_cli_exports(tmp_path):
    path = tmp_path / 'db.sqlite3'
    catalog = parse_card(html([item()]), CARD, 'beauty', STAMP)
    with Database(path) as db:
        old_run = db.start_run('https://legacy.example.org', 'Алматы', 'beauty', 1)
        db.save_result(old_run, 1, ParseResult(businesses=[Business('node', 1, 'Алматы', 'beauty', STAMP, name='Архив')], found=1))
        new_run = db.start_run(search_url('beauty'), 'Алматы', 'beauty', 1)
        db.save_result(new_run, None, ParseResult(businesses=[catalog], found=1))
        assert len(db.website_candidates(1, source='2gis')) == 1  # Архив не занимает лимит.
    before = path.read_bytes()
    rows, runs = dashboard.read_snapshot(path)
    assert len(rows) == len(runs) == 1 and rows[0]['source'] == '2gis'
    assert path.read_bytes() == before
    output = tmp_path / 'export.xlsx'
    assert main(['export', '--db', str(path), '--output', str(output)]) == 0
    wb = load_workbook(output)
    assert wb['Leads'].max_row == 2
    assert wb['Leads']['A2'].value == catalog.name
    wb.close()
    with Database(path, readonly=True) as db:
        assert len(db.businesses()) == 2
