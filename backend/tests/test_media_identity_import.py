import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable
from sqlalchemy.dialects import postgresql

from app.models.media.entertainment import Entertainment, MediaType
from app.services.bulk_media_service import BulkMediaService
from app.scripts import bulk_import_tmdb


def test_identity_constraint_and_type_specific_lookup():
    engine = create_engine('sqlite://')
    Entertainment.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([
            Entertainment(title='Movie', external_source='TMDB', external_id='42', media_type=MediaType.MOVIE),
            Entertainment(title='Series', external_source='TMDB', external_id='42', media_type=MediaType.SERIES),
        ])
        db.commit()
        service = BulkMediaService()
        assert service.get_existing_external_ids(db, ['42', '43'], MediaType.MOVIE) == {'42'}
        assert service.get_existing_external_ids(db, ['42'], MediaType.SERIES) == {'42'}
        assert service.get_existing_external_ids(db, ['42'], MediaType.BOOK) == set()
        assert len(db.execute(select(Entertainment)).scalars().all()) == 2
        from sqlalchemy.exc import IntegrityError
        db.add(Entertainment(title='Duplicate', external_source='TMDB', external_id='42', media_type=MediaType.MOVIE))
        try:
            db.commit()
            assert False, 'duplicate identity was accepted'
        except IntegrityError:
            db.rollback()
    ddl = str(CreateTable(Entertainment.__table__).compile(dialect=postgresql.dialect()))
    assert 'UNIQUE (external_source, media_type, external_id)' in ddl


def test_repeat_and_duplicate_bulk_import():
    service = BulkMediaService()
    existing = set()
    service.get_existing_external_ids = lambda db, external_ids, media_type: set(external_ids) & existing
    def persist(db, media_items, media_type):
        existing.update(str(item['external_id']) for item in media_items)
    service._persist_batch = persist
    item = {'external_id': '42', 'title': 'Movie'}
    db = SimpleNamespace(rollback=lambda: None)
    first = service.bulk_import_media(db, [item, item], MediaType.MOVIE)
    second = service.bulk_import_media(db, [item], MediaType.MOVIE)
    assert len(first) == 1 and first[0]['success']
    assert len(second) == 1 and second[0]['skipped']


def test_tmdb_filters_before_detail_fetch(monkeypatch):
    async def run_inline(fn, *args):
        return fn(*args)
    monkeypatch.setattr(bulk_import_tmdb.asyncio, 'to_thread', run_inline)
    monkeypatch.setattr(bulk_import_tmdb, 'get_existing_ids', lambda ids, media_type: {'42'})
    provider = SimpleNamespace(get_movie_details=AsyncMock(return_value={'external_id': '43', 'title': 'New'}))
    monkeypatch.setattr(bulk_import_tmdb, 'persist_batch', lambda items, media_type: [
        {'success': True, 'skipped': False, 'external_id': item['external_id'], 'title': item['title']}
        for item in items
    ])
    results = asyncio.run(asyncio.wait_for(bulk_import_tmdb.import_batch(['42', '43', '43'], MediaType.MOVIE, provider, None, 2, 10), timeout=2))
    assert {result['external_id'] for result in results} == {'42', '43'}
    assert next(result for result in results if result['external_id'] == '42')['skipped']
    provider.get_movie_details.assert_awaited_once_with('43', client=None)
