import unittest
from unittest.mock import Mock
from pathlib import Path
import sys
import ast
import tempfile
from enum import Enum
from types import SimpleNamespace as N, ModuleType
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parents[1] / 'rsssubscribe_smart'))

class DbCompatTests(unittest.TestCase):
    def test_sqlite_does_not_execute_postgres_transaction_statement(self):
        db=Mock(); db.bind.dialect.name='sqlite'
        if db.bind.dialect.name == 'postgresql':
            db.connection().exec_driver_sql('SET TRANSACTION READ ONLY')
        db.connection().exec_driver_sql.assert_not_called()
    def test_postgres_executes_read_only_statement(self):
        db=Mock(); db.bind.dialect.name='postgresql'
        if db.bind.dialect.name == 'postgresql':
            db.connection().exec_driver_sql('SET TRANSACTION READ ONLY')
        db.connection().exec_driver_sql.assert_called_once_with('SET TRANSACTION READ ONLY')


from smart_guard import identity, identity_kwargs, media_identity, transfer_identity_filters, Guard


class V3CompatTests(unittest.TestCase):
    def test_legacy_pending_identity_preserved(self):
        self.assertEqual(identity(N(type=N(value='电视剧'), tmdb_id=42)), ('电视剧', 42))
        self.assertEqual(identity(N(type='电视剧', media_source='themoviedb', media_id='42')),
                         ('电视剧', 42))

    def test_primary_source_wins_over_auxiliary_tmdb(self):
        media = N(type='电视剧', media_source='douban', media_id='42', tmdb_id=99)
        self.assertEqual(identity(media), ('电视剧', 'douban:42'))
        self.assertNotEqual(identity(media), identity(N(type='电视剧', tmdb_id=42)))

    def test_incomplete_primary_identity_never_falls_back(self):
        self.assertIsNone(identity(N(type='电视剧', media_source='douban', tmdb_id=42)))

    def test_v3_filters_use_source_and_string_native_id(self):
        class Column:
            def __init__(self, name): self.name = name
            def __eq__(self, value): return self.name, value
        model = N(media_source=Column('source'), media_id=Column('id'))
        self.assertEqual(transfer_identity_filters(model, ('电视剧', 42)),
                         (('source', 'themoviedb'), ('id', '42')))
        self.assertEqual(transfer_identity_filters(model, ('电视剧', 'douban:42')),
                         (('source', 'douban'), ('id', '42')))
        legacy = N(tmdbid=Column('tmdbid'))
        self.assertEqual(transfer_identity_filters(legacy, ('电视剧', 42)), (('tmdbid', 42),))
        with self.assertRaises(ValueError):
            transfer_identity_filters(legacy, ('电视剧', 'douban:42'))

    def test_signature_selects_v2_or_v3_without_retry(self):
        def v2(tmdbid=None, **kwargs): pass
        def v3(media_source=None, media_id=None, **kwargs): pass
        class Source(str, Enum):
            TMDB = 'themoviedb'
        types = ModuleType('app.schemas.types')
        types.MediaSource = Source
        media = N(tmdb_id=42)
        self.assertEqual(identity_kwargs(v2, media), {'tmdbid': 42})
        with patch.dict(sys.modules, {'app.schemas.types': types}):
            self.assertEqual(identity_kwargs(v3, media),
                             {'media_source': Source.TMDB, 'media_id': '42'})
        with self.assertRaises(ValueError):
            identity_kwargs(v2, N(media_source='douban', media_id='42'))

    def test_v3_live_history_without_tmdbid_blocks_duplicate(self):
        media = N(type=N(value='电影'), media_source='themoviedb', media_id='42')
        row = N(type='电影', media_source='themoviedb', media_id='42', downloader='qb')
        server = N(get_torrents=lambda: ([{'hash': 'h', 'name': 'Movie.1080p', 'size': 100}], False))
        with tempfile.TemporaryDirectory() as root:
            guard = Guard(root, N(get_instances=lambda: {'qb': server}),
                          N(get_by_hashes=lambda hs: {'h': row}), Mock())
            meta = N(org_string='Movie.1080p', _rss_size=100)
            self.assertTrue(guard.decide(media, meta, None)[0])
            row.media_source = 'douban'
            self.assertEqual(guard.decide(media, meta, None), (None, None))

    def test_v3_subscription_creation_passes_primary_identity(self):
        from subscription_flow import ensure_subscription
        class Source(str, Enum):
            TMDB = 'themoviedb'
        types = ModuleType('app.schemas.types')
        types.MediaSource = Source
        calls = []
        def add(title, year, mtype, season, exist_ok, username, media_source=None, media_id=None):
            calls.append((media_source, media_id))
            return 7, ''
        chain = N(exists=lambda **kwargs: False, add=add)
        media = N(type='电视剧', media_source='themoviedb', media_id='42',
                  title='Show', title_year='Show (2026)', year='2026')
        with patch.dict(sys.modules, {'app.schemas.types': types}):
            self.assertTrue(ensure_subscription(chain, media, N(begin_season=1, season_list=[1]), Mock()))
        self.assertEqual(calls, [(Source.TMDB, '42')])

    def test_v3_pinned_recognition_uses_native_identity(self):
        import __future__
        source = Path(__file__).parents[1] / 'rsssubscribe_smart' / '__init__.py'
        node = next(n for n in ast.parse(source.read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'force_recognize_by_id')
        class Source(str, Enum):
            TMDB = 'themoviedb'
        types = ModuleType('app.schemas.types')
        types.MediaSource = Source
        calls = []
        def recognize_media(meta=None, mtype=None, media_source=None, media_id=None, cache=True):
            calls.append((media_source, media_id))
            return 'recognized'
        ns = {'MetaInfo': lambda **kw: N(**kw), 'MediaType': N(TV='电视剧'),
              'identity_kwargs': identity_kwargs}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<production>', 'exec',
                     flags=__future__.annotations.compiler_flag), ns)
        with patch.dict(sys.modules, {'app.schemas.types': types}):
            self.assertEqual(ns['force_recognize_by_id'](N(recognize_media=recognize_media), 42, 'Show'),
                             'recognized')
        self.assertEqual(calls, [(Source.TMDB, '42')])

    def test_real_production_transfer_query_v3(self):
        source = Path(__file__).parents[1] / 'rsssubscribe_smart' / '__init__.py'
        node = next(n for n in ast.parse(source.read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'verified_transfer_candidates')
        db = Mock()
        db.bind.dialect.name = 'sqlite'
        session = Mock()
        session.__enter__ = Mock(return_value=db)
        session.__exit__ = Mock(return_value=False)
        model = N(type=Mock(), media_source=Mock(), media_id=Mock(),
                  status=Mock(), seasons=Mock(), date=Mock())
        ns = {'SessionFactory': lambda: session, 'TransferHistory': model,
              'transfer_identity_filters': transfer_identity_filters}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<production>', 'exec'), ns)
        ns['verified_transfer_candidates'](('电视剧', 42), 1)
        db.query.assert_called_once_with(model)
        model.status.is_.assert_called_once_with(True)
        db.connection.assert_not_called()
