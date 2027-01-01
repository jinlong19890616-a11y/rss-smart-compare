"""V3 native flow regressions, including the actual plugin check() branch."""
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import Mock, patch

ROOT = Path(__file__).parents[1]
PACKAGE = '_native_test_plugin'
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT / 'rsssubscribe_smart')]
sys.modules[PACKAGE] = pkg
spec = importlib.util.spec_from_file_location(PACKAGE + '.native_download',
                                             ROOT / 'rsssubscribe_smart/native_download.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
NativeRound, rate_limited = module.NativeRound, module.rate_limited
import test_best_version_policy as flow_tests


class NativeTests(unittest.TestCase):
    def setUp(self):
        from enum import Enum
        self.kind = Enum('Kind', {'TV': '电视剧', 'MOVIE': '电影'})
        self.media = N(type=self.kind.TV, media_source='themoviedb', media_id='123', episode_group=None)
        self.meta = N(begin_season=1, season_list=[1], episode_list=[1, 2])
        self.rows, self.tasks = [], []
        self.chain = N(list_torrents=lambda: self.tasks, download_single=Mock(return_value='hash'))
        self.query = Mock(side_effect=lambda **kw: N(items=self.rows, has_next=False))
        self.log = N(info=Mock(), warning=Mock())
        self.round = NativeRound(self.chain, self.query, 100, self.kind, self.log)
        context = types.ModuleType('app.core.context')
        context.Context = lambda **kw: N(**kw)
        self.patch = patch.dict(sys.modules, {'app.core.context': context})
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def submit(self, files=None, existing=None):
        return self.round.submit(self.media, self.meta, N(), existing, b'data',
                                 files or ['Show.S01E01.mkv', 'Show.S01E02.mkv'])

    def row(self, **kw):
        data = dict(media_source='themoviedb', media_id='123', downloader='qb',
                    download_hash='abc', episode_group=None, seasons='S01', episodes='E01')
        data.update(kw)
        return N(**data)

    def transfer(self, **kw):
        data = dict(media_source='themoviedb', media_id='123', type=self.kind.TV.value,
                    status=True, episode_group=None, seasons='S01', episodes='E01')
        data.update(kw)
        return N(**data)

    def test_successful_snapshot_partial_and_exact_identity(self):
        key = ('电视剧', 'themoviedb', '123', '')
        self.round.transfers = {key: {1: {1}}}
        self.assertTrue(self.submit())
        self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {2})
        self.round.submitted_episodes.clear()
        self.round.transfers = {key: {1: {1, 2}}}
        self.assertFalse(self.round.needed(self.media, self.meta, None))
        self.media.media_id = '456'
        self.assertTrue(self.round.needed(self.media, self.meta, None))
        self.media.media_id = '123'
        self.media.episode_group = 'other'
        self.assertTrue(self.round.needed(self.media, self.meta, None))

    def test_movie_round_identity_not_title_and_failed_submit_retries(self):
        self.media.type = self.kind.MOVIE
        self.chain.download_single.return_value = None
        self.assertFalse(self.submit())
        self.chain.download_single.return_value = 'ok'
        self.assertTrue(self.submit())
        self.assertFalse(self.submit())
        self.media.media_id = '456'
        self.assertTrue(self.submit())

    def test_movie_successful_snapshot_blocks(self):
        self.media.type = self.kind.MOVIE
        self.round.transfers = {('电影', 'themoviedb', '123', ''): {None: True}}
        self.assertFalse(self.round.needed(self.media, self.meta, None))
        self.assertFalse(self.submit())

    def test_read_only_snapshot_filters_and_never_infers_pack(self):
        import sqlite3
        import tempfile
        from datetime import datetime, timedelta
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'user.db'
            c = sqlite3.connect(path)
            c.execute('CREATE TABLE transferhistory (type,media_source,media_id,seasons,episodes,episode_group,status,date)')
            now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            old = (datetime.now() - timedelta(hours=25)).strftime('%Y-%m-%d %H:%M:%S')
            rows = [('电视剧', 'themoviedb', '123', 'S01', 'E01', '', 1, now),
                    ('电视剧', 'themoviedb', '123', 'S01', 'E02', '', 0, now),
                    ('电视剧', 'themoviedb', '123', 'S01', 'E03', '', 1, old),
                    ('电视剧', 'themoviedb', '123', 'S01-S02', 'E04', '', 1, now),
                    ('电视剧', 'themoviedb', '123', 'S01', '', '', 1, now),
                    ('电影', 'themoviedb', '789', '', '', '', 1, now)]
            c.executemany('INSERT INTO transferhistory VALUES (?,?,?,?,?,?,?,?)', rows)
            c.commit()
            result = module.successful_transfers(path, self.log)
            self.assertEqual(result[('电视剧', 'themoviedb', '123', '')], {1: {1}})
            self.assertTrue(result[('电影', 'themoviedb', '789', '')][None])
            self.assertEqual(c.execute('SELECT count(*) FROM transferhistory').fetchone()[0], 6)
            c.close()

    def test_prefetch_library_skips_without_transfer_or_network_query(self):
        self.round.query_transfers = Mock(side_effect=AssertionError('library must come first'))
        self.assertFalse(self.round.needed(self.media, self.meta, N(seasons={1: [1, 2]})))
        self.query.assert_not_called()

    def test_prefetch_never_queries_successful_transfers(self):
        self.round.query_transfers = Mock(return_value=[self.transfer(episodes='E01-E02')])
        self.assertTrue(self.round.needed(self.media, self.meta, None))
        self.assertTrue(self.submit())
        self.round.query_transfers.assert_not_called()

    def test_partial_transfer_is_ignored(self):
        self.round.query_transfers = Mock(return_value=[self.transfer()])
        self.assertTrue(self.round.needed(self.media, self.meta, None))
        self.assertTrue(self.submit())
        self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {1, 2})
        self.round.query_transfers.assert_not_called()

    def test_wrong_source_group_season_failed_type_do_not_cover(self):
        self.round.query_transfers = Mock(return_value=[
            self.transfer(media_source='douban', episodes='E01-E02'),
            self.transfer(episode_group='other', episodes='E01-E02'),
            self.transfer(seasons='S02', episodes='E01-E02'),
            self.transfer(status=False, episodes='E01-E02'),
            self.transfer(type='电影', episodes='E01-E02'),
            self.transfer(seasons='S01-S02', episodes='E01-E02')])
        self.assertTrue(self.round.needed(self.media, self.meta, None))
        self.assertTrue(self.submit())
        self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {1, 2})

    def test_movie_transfer_does_not_prevent_fetch(self):
        self.media.type = self.kind.MOVIE
        self.round.query_transfers = Mock(return_value=[self.transfer(type='电影', seasons='', episodes='')])
        self.assertTrue(self.round.needed(self.media, self.meta, None))
        self.round.query_transfers.assert_not_called()

    def test_unknown_pack_is_not_complete_from_partial_transfer(self):
        self.meta.episode_list = []
        self.round.query_transfers = Mock(return_value=[self.transfer()])
        self.assertTrue(self.round.needed(self.media, self.meta, N(seasons={1: [1]})))
        self.assertTrue(self.submit(existing=N(seasons={1: [1]})))
        self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {2})

    def test_library_partial_and_round_dedupe(self):
        self.assertTrue(self.submit(existing=N(seasons={1: [1]})))
        self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {2})
        self.assertFalse(self.submit(existing=N(seasons={1: [1]})))
        self.assertEqual(self.chain.download_single.call_count, 1)

    def test_live_history_requires_downloader_hash_source_group_and_season(self):
        self.tasks.append(N(downloader='qb', hash='ABC', tags=''))
        self.rows.extend([self.row(), self.row(downloader='other', episodes='E02'),
                          self.row(media_source='douban', episodes='E02'),
                          self.row(episode_group='other', episodes='E02'),
                          self.row(seasons='S02', episodes='E02')])
        self.assertTrue(self.submit())
        self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {2})

    def test_removed_history_does_not_block(self):
        self.rows.append(self.row())
        self.assertTrue(self.submit())
        self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {1, 2})

    def test_unknown_mapping_uses_title_not_failure_cooldown(self):
        self.assertTrue(self.submit(['01.mkv', '02.mkv']))
        self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {1, 2})

    def test_opaque_pack_only_once_per_round(self):
        self.meta.episode_list = []
        self.assertTrue(self.submit(['01.mkv']))
        self.assertIsNone(self.chain.download_single.call_args.kwargs['episodes'])
        self.assertFalse(self.submit(['01.mkv']))

    def test_movie_live_task_prevents_repeat(self):
        self.media.type = self.kind.MOVIE
        self.tasks.append(N(downloader='qb', hash='abc', tags=''))
        self.rows.append(self.row())
        self.assertFalse(self.submit())

    def test_failed_submission_can_retry(self):
        self.chain.download_single.return_value = None
        self.assertFalse(self.submit())
        self.chain.download_single.return_value = 'ok'
        self.assertTrue(self.submit())

    def test_query_failure_is_not_blind_download(self):
        self.chain.list_torrents = lambda: None
        with self.assertRaises(RuntimeError):
            self.submit()
        self.chain.download_single.assert_not_called()

    def test_rate_limit_tokens(self):
        self.assertTrue(rate_limited(b'{"message":"too many requests"}'))
        self.assertTrue(rate_limited('請求過於頻繁'))
        self.assertTrue(rate_limited('', 'HTTP 429'))
        self.assertFalse(rate_limited('torrent id 14290'))

    def test_pagination_full_season_and_arranged_task(self):
        self.tasks.append(N(downloader='qb', hash='abc', tags='MOVIEPILOT'))
        self.query.side_effect = [N(items=[], has_next=True),
                                  N(items=[self.row(episodes='')], has_next=False)]
        self.assertFalse(self.submit())
        self.assertEqual(self.query.call_args.kwargs['page']['page'], 2)
        self.tasks[0].tags = 'MOVIEPILOT,已整理'
        self.assertTrue(self.submit())

    def test_failure_callback_and_retry_disabled(self):
        def fetch(torrent, on_failure=None, *, retry=True, notify=True):
            self.assertFalse(retry)
            self.assertFalse(notify)
            on_failure('HTTP 429')
            return None, None, []
        self.chain.download_torrent = fetch
        api = types.ModuleType('torrentool.api')
        api.Torrent = N()
        with patch.dict(sys.modules, {'torrentool.api': api}):
            self.assertIsNone(self.round.fetch(N(site=9)))
        self.assertIn(('site', '9'), self.round.blocked_sites)

    def test_rate_limit_stops_only_same_site_this_round(self):
        self.chain.download_torrent = Mock(return_value=('請求過於頻繁', None, []))
        api = types.ModuleType('torrentool.api')
        api.Torrent = N(from_string=Mock())
        with patch.dict(sys.modules, {'torrentool.api': api}):
            self.assertIsNone(self.round.fetch(N(site=1)))
            self.assertIsNone(self.round.fetch(N(site=1)))
            self.assertEqual(self.chain.download_torrent.call_count, 1)
            self.assertIsNone(self.round.fetch(N(site=2)))
            self.assertEqual(self.chain.download_torrent.call_count, 2)


class NativePluginFlowTests(unittest.TestCase):
    def setUp(self):
        self.flow = flow_tests.PluginFlowTests(methodName='runTest')
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)
        f = self.flow
        f.media.media_source, f.media.media_id = 'themoviedb', '123'
        f.media.episode_group = None
        old_factory = f.namespace['DownloadChain']
        def factory():
            chain = old_factory()
            chain.list_torrents = lambda: []
            return chain
        f.namespace['settings'].CONFIG_PATH = Path('/unused-test')
        f.namespace.update(successful_transfers=Mock(return_value={}),
                           DownloadChain=factory, NativeRound=NativeRound,
                           TorrentFetchCache=module.TorrentFetchCache,
                           list_download_history=lambda **kw: N(items=[], has_next=False),
                           MAX_QUERY_PAGE_SIZE=100)
        context = types.ModuleType('app.core.context')
        context.Context = lambda **kw: N(**kw)
        api = types.ModuleType('torrentool.api')
        api.Torrent = N(from_string=lambda data: N(info_hash=data.decode(errors='replace')))
        self.patcher = patch.dict(sys.modules, {'app.core.context': context, 'torrentool.api': api})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        # Direct downloader guard must never be called from the V3 branch.
        f.namespace['QbittorrentModule'] = Mock(side_effect=AssertionError('direct qB forbidden'))

    def test_file_movie_fix_rechecks_correct_identity(self):
        f = self.flow
        f.media.type = f.namespace['MediaType'].MOVIE
        f.media.title = f.media.original_title = 'Puppet'
        f.media.year = '2024'
        f.media.tmdb_id, f.media.media_id = 1293825, '1293825'
        from copy import copy
        right = copy(f.media)
        right.tmdb_id, right.media_id = 1293873, '1293873'
        right.title = right.original_title = '借命人'
        f.namespace['structured_name_candidates'] = Mock(return_value=[right])
        checked = []
        def exists(**kw):
            checked.append(kw)
            return kw['mediainfo'].tmdb_id == 1293873
        f.plugin.chain.media_exists = exists
        f.run_round([{'title': 'Puppet 2024 1080p', 'size': 100,
                      'files': ['借命人.Puppet.2024.1080p/movie.mkv']}])
        self.assertTrue(any('1293873' in str(x) for x in checked))
        self.assertEqual(len(f.submissions), 0)
        self.assertEqual(len(f.torrent_infos), 1)

    def test_missing_description_english_is_resolved_after_fetch(self):
        f = self.flow
        f.media.type = f.namespace['MediaType'].MOVIE
        f.media.title = f.media.original_title = 'Puppet'
        f.media.year = '2024'
        f.media.tmdb_id, f.media.media_id = 1293825, '1293825'
        from copy import copy
        right = copy(f.media)
        right.tmdb_id, right.media_id = 1293873, '1293873'
        right.title = right.original_title = '借命人'
        f.namespace['structured_name_candidates'] = Mock(return_value=[right])
        f.run_round([{'title': 'Puppet 2024 1080p', 'size': 100,
                      'description': '片名：借命人\n年份：2024',
                      'files': ['借命人.Puppet.2024.1080p/movie.mkv']}])
        self.assertEqual(len(f.submissions), 1)
        self.assertEqual(f.media.tmdb_id, 1293825)

    def test_structured_movie_fix_precedes_library_and_fetch(self):
        f = self.flow
        f.media.type = f.namespace['MediaType'].MOVIE
        f.media.title = f.media.original_title = 'Vortex'
        f.media.year = '2019'
        f.media.tmdb_id, f.media.media_id = 709542, '709542'
        from copy import copy
        right = copy(f.media)
        right.tmdb_id, right.media_id = 606225, '606225'
        right.title, right.original_title = '铤而走险', 'Vortex'
        f.namespace['structured_name_candidates'] = Mock(return_value=[right])
        checked = []
        f.plugin.chain.media_exists = lambda **kw: checked.append(kw) or True
        f.run_round([{'title': 'Vortex 2019 1080p', 'size': 100,
            'description': '◎片名 铤而走险◎译名 Vortex◎年代2019'}])
        self.assertTrue(f.namespace['structured_name_candidates'].called)
        self.assertTrue(checked)
        self.assertTrue(all(x['mediainfo'].tmdb_id == 606225 for x in checked))
        self.assertFalse(f.torrent_infos)

    def test_fetch_cache_cross_round_and_rotating_link(self):
        f = self.flow
        cache = module.TorrentFetchCache(f.namespace['settings'].PLUGIN_DATA_PATH)
        torrent = N(site=12, title='Pack S01', size=100, enclosure='https://example/a?sign=one')
        chain = N(download_torrent=Mock(return_value=(b'd' + b'x' * 30, None, ['Show.S01E01.mkv'])))
        a = NativeRound(chain, Mock(), 100, f.namespace['MediaType'], f.namespace['logger'], fetch_cache=cache)
        first = a.fetch(torrent)
        torrent.enclosure = 'https://example/a?sign=two'
        b = NativeRound(chain, Mock(), 100, f.namespace['MediaType'], f.namespace['logger'], fetch_cache=cache)
        self.assertEqual(b.fetch(torrent), first)
        self.assertEqual(chain.download_torrent.call_count, 1)
        torrent.site = 13
        b.fetch(torrent)
        self.assertEqual(chain.download_torrent.call_count, 2)

    def test_daily_quota_does_not_block_other_torrents_or_next_round(self):
        f = self.flow
        cache = module.TorrentFetchCache(f.namespace['settings'].PLUGIN_DATA_PATH)
        def download(torrent, on_failure=None, **kw):
            if torrent.title == 'bad':
                on_failure('站点限流：相同種子當天最多下載10次')
                return None, None, None
            return b'd' + b'x' * 30, None, ['Movie.iso']
        download_mock = Mock(side_effect=download)
        def tracked(torrent, on_failure=None, retry=False, notify=False):
            return download_mock(torrent, on_failure=on_failure)
        chain = N(download_torrent=tracked)
        a = NativeRound(chain, Mock(), 100, f.namespace['MediaType'], f.namespace['logger'], fetch_cache=cache)
        bad = N(site=12, title='bad', size=100)
        self.assertIsNone(a.fetch(bad))
        self.assertFalse(a.blocked_sites)
        self.assertIsNotNone(a.fetch(N(site=12, title='good', size=100)))
        b = NativeRound(chain, Mock(), 100, f.namespace['MediaType'], f.namespace['logger'], fetch_cache=cache)
        self.assertIsNone(b.fetch(bad))
        self.assertEqual(download_mock.call_count, 2)

    def test_host_site_wait_persists_and_cache_remains_available(self):
        f = self.flow
        cache = module.TorrentFetchCache(f.namespace['settings'].PLUGIN_DATA_PATH)
        calls = []
        def download(torrent, on_failure=None, retry=False, notify=False):
            calls.append(torrent.title)
            if torrent.title == 'cached':
                return b'd' + b'x' * 30, None, ['Movie.mkv']
            on_failure('站点限流：站点设置的访问间隔或次数未到，还需等待 1198 秒')
            return None, None, []
        make = lambda: NativeRound(N(download_torrent=download), Mock(), 100,
            f.namespace['MediaType'], f.namespace['logger'], fetch_cache=cache)
        cached = N(site=12, title='cached', size=100)
        a = make()
        self.assertIsNotNone(a.fetch(cached))
        self.assertIsNone(a.fetch(N(site=12, title='limited', size=100)))
        b = make()
        self.assertIsNone(b.fetch(N(site=12, title='new', size=100)))
        self.assertIsNotNone(b.fetch(cached))
        self.assertEqual(calls, ['cached', 'limited'])
        with patch.object(module.time, 'time', return_value=module.time.time() + 1300):
            make().fetch(N(site=12, title='new', size=100))
        self.assertEqual(calls[-1], 'new')

    def test_year_season_title_probes_but_never_submits_even_review_disabled(self):
        f = self.flow
        f.plugin._fix_season_identity = False
        f.run_round([{'title': 'H!6 S2027E01 Peek 2027 2160p', 'size': 100}])
        self.assertEqual(len(f.torrent_infos), 1)
        self.assertFalse(f.submissions)
        self.assertTrue(any('RSS_SEASON_MAPPING_DEFER' in line for line in f.logs))
        self.assertFalse(f.saved.get('history'))

    def test_year_probe_round_limit_and_cache_reuse(self):
        f = self.flow
        f.site_list.return_value = [N(id=12, name='Test', domain='example.test', url='', rss='')]
        releases = [{'title': f'Show S2027E0{i} 1080p', 'size': 100 + i,
                     'enclosure': f'https://example.test/download/{i}'}
                    for i in range(1, 5)]
        f.run_round(releases)
        self.assertEqual(len(f.torrent_infos), 2)
        self.assertFalse(f.submissions)
        self.assertTrue(any('RSS_YEAR_PROBE_BUDGET' in line for line in f.logs))
        f.run_round(releases)
        self.assertEqual(len(f.torrent_infos), 4)
        self.assertFalse(f.submissions)
        self.assertTrue(any('RSS_PROBE_SEEN' in line for line in f.logs))

    def test_normal_season_complete_pack_keeps_submission(self):
        f = self.flow
        f.media.number_of_seasons = 6
        original = f.namespace['MetaInfo']
        def meta(*args, **kwargs):
            value = original(*args, **kwargs)
            value.begin_season = 5
            value.season_list = [5]
            return value
        f.namespace['MetaInfo'] = meta
        f.run_round([{'title': 'Show S05 全集 Complete 1080p', 'size': 100,
                      'files': ['Show.S05E01.mkv', 'Show.S05E02.mkv'], 'eps': [1, 2]}])
        self.assertTrue(f.submissions)
        self.assertFalse(any('RSS_YEAR_PROBE ' in line for line in f.logs))

    def test_waiting_probes_do_not_consume_network_slots(self):
        f = self.flow
        old = f.namespace['NativeRound']
        def factory(*args, **kwargs):
            value = old(*args, **kwargs)
            allowed = value.network_allowed
            value.network_allowed = lambda torrent, feed='': (
                'Wait' not in torrent.title and allowed(torrent, feed))
            return value
        f.namespace['NativeRound'] = factory
        f.run_round([{'title': f'Wait S2027E0{i}', 'size': 200 + i} for i in range(3)]
                    + [{'title': f'Good S2027E0{i}', 'size': 100 + i} for i in range(2)])
        self.assertEqual(len(f.torrent_infos), 2)
        self.assertTrue(all('Good' in item.title for item in f.torrent_infos))
        self.assertFalse(f.submissions)

    def test_cached_probes_do_not_consume_network_slots(self):
        f = self.flow
        f.site_list.return_value = [N(id=12, name='Test', domain='example.test', url='', rss='')]
        releases = [{'title': f'Show S2027E0{i} 1080p', 'size': 100 + i,
                     'enclosure': f'https://example.test/download/{i}'} for i in range(1, 5)]
        f.run_round(releases[:2])
        # Drop only test probe metadata, leaving valid payload cache intact.
        cache = module.TorrentFetchCache(Path(f.namespace['settings'].PLUGIN_DATA_PATH) / 'rss-probe-evidence')
        for path in cache.root.glob('probe-v1-*.json'):
            path.write_text('{}')
        f.run_round(releases)
        self.assertEqual(len(f.torrent_infos), 4)
        self.assertFalse(f.submissions)

    def test_chinese_full_year_pack_collects_evidence_without_submit(self):
        f = self.flow
        f.run_round([{'title': '节目2026全年全集 1080p', 'size': 100,
                      'files': ['Show.S05E01.mkv', 'Show.S05E02.mkv']}])
        self.assertEqual(len(f.torrent_infos), 1)
        self.assertFalse(f.submissions)
        self.assertTrue(any('S05 E01–E02' in line for line in f.logs))
        self.assertFalse(f.saved.get('history'))

    def test_year_probe_elapsed_budget_stops_next_probe(self):
        f = self.flow
        f.namespace['time'] = N(monotonic=Mock(side_effect=[0, 31, 32]), time=module.time.time)
        f.run_round([{'title': f'Show S2027E0{i} 1080p', 'size': 100 + i}
                     for i in range(1, 4)])
        self.assertEqual(len(f.torrent_infos), 1)
        self.assertFalse(f.submissions)

    def test_unresolved_season_conflict_blocks_before_fetch(self):
        f = self.flow
        f.media.year = '2022'
        f.media.number_of_seasons = 6
        original_meta = f.namespace['MetaInfo']
        def meta(*args, **kwargs):
            value = original_meta(*args, **kwargs)
            value.begin_season = 202
            value.season_list = [202]
            return value
        f.namespace['MetaInfo'] = meta
        f.run_round([{'title': 'Show S202E01 1080p', 'size': 100}])
        self.assertFalse(f.torrent_infos)
        self.assertFalse(f.submissions)
        self.assertTrue(any('RSS_SEASON_MAPPING_DEFER' in line for line in f.logs))

    def test_year_season_only_in_payload_blocks_before_submit(self):
        f = self.flow
        old = f.namespace['DownloadChain']
        def factory():
            chain = old()
            chain.download_torrent = lambda *a, **kw: (
                b'd' + b'x' * 30, None, ['H!6.S2027E01.Peek.mkv'])
            return chain
        f.namespace['DownloadChain'] = factory
        f.run_round([{'title': 'Show S01E01 1080p', 'size': 100}])
        self.assertFalse(f.submissions)
        self.assertTrue(any('RSS_SEASON_MAPPING_DEFER' in line for line in f.logs))

    def test_network_fetch_outside_lock_and_final_recheck_inside(self):
        f = self.flow
        from contextlib import contextmanager
        held = []
        @contextmanager
        def lock(root):
            held.append(True)
            try:
                yield
            finally:
                held.pop()
        f.namespace['exclusive'] = lock
        old = f.namespace['DownloadChain']
        def factory():
            chain = old()
            original = chain.download_torrent
            def fetch(*args, **kwargs):
                self.assertFalse(held)
                return original(*args, **kwargs)
            chain.download_torrent = fetch
            return chain
        f.namespace['DownloadChain'] = factory
        original_exists = f.plugin.chain.media_exists
        def exists(**kw):
            if held:
                return N(seasons={1: [1]})
            return original_exists(**kw)
        f.plugin.chain.media_exists = exists
        f.run_round([{'title': 'Show S01E01 1080p', 'size': 100}])
        self.assertEqual(len(f.torrent_infos), 1)
        self.assertFalse(f.submissions)

    def test_real_site_rate_limit_still_blocks_site(self):
        f = self.flow
        calls = []
        def download(torrent, on_failure=None, retry=False, notify=False):
            calls.append(torrent.title)
            on_failure('429 Too Many Requests')
            return None, None, None
        a = NativeRound(N(download_torrent=download), Mock(), 100,
                        f.namespace['MediaType'], f.namespace['logger'])
        self.assertIsNone(a.fetch(N(site=12, title='one', size=100)))
        self.assertIsNone(a.fetch(N(site=12, title='two', size=100)))
        self.assertEqual(calls, ['one'])

    def test_cache_corruption_and_size_change_refetch(self):
        f = self.flow
        cache = module.TorrentFetchCache(f.namespace['settings'].PLUGIN_DATA_PATH)
        torrent = N(site=12, title='Corrupt', size=100)
        key = cache.resource_key(('site', '12'), torrent)
        cache.write(key, {'content': '!!!', 'files': ['Movie.mkv'], 'expires': module.time.time() + 60})
        chain = N(download_torrent=Mock(return_value=(b'd' + b'x' * 30, None, ['Movie.mkv'])))
        a = NativeRound(chain, Mock(), 100, f.namespace['MediaType'], f.namespace['logger'], fetch_cache=cache)
        self.assertIsNotNone(a.fetch(torrent))
        torrent.size = 200
        self.assertIsNotNone(a.fetch(torrent))
        self.assertEqual(chain.download_torrent.call_count, 2)

    def test_cache_expiry_refetches(self):
        f = self.flow
        cache = module.TorrentFetchCache(f.namespace['settings'].PLUGIN_DATA_PATH)
        torrent = N(site=12, title='Expired', size=100)
        key = cache.resource_key(('site', '12'), torrent)
        cache.write(key, {'quota': True, 'expires': 0})
        chain = N(download_torrent=Mock(return_value=(b'd' + b'x' * 30, None, ['Movie.iso'])))
        a = NativeRound(chain, Mock(), 100, f.namespace['MediaType'], f.namespace['logger'], fetch_cache=cache)
        self.assertIsNotNone(a.fetch(torrent))
        chain.download_torrent.assert_called_once()

    def test_upstream_title_history_skips_across_rounds(self):
        f = self.flow
        release = {'title': 'Show S01E01 1080p', 'size': 100}
        f.run_round([release])
        count = len(f.torrent_infos)
        f.run_round([release])
        self.assertEqual(len(f.torrent_infos), count)
        self.assertEqual(len(f.submissions), 1)

    def test_overlapping_run_skips_and_exception_releases_lock(self):
        from threading import Lock
        f = self.flow
        run_lock = Lock()
        f.plugin._rss_run_lock = run_lock
        run_lock.acquire()
        f.plugin.check()
        f.namespace['successful_transfers'].assert_not_called()
        run_lock.release()
        with patch.object(f.plugin, '_check_round', side_effect=RuntimeError('test')):
            with self.assertRaises(RuntimeError):
                f.plugin.check()
        self.assertTrue(run_lock.acquire(blocking=False))
        run_lock.release()

    def test_movie_seven_releases_across_feeds_submit_one(self):
        f = self.flow
        f.media.type = f.kind.MOVIE
        f.plugin._address = 'feed-a\nfeed-b'
        releases = [{'title': f'Movie {quality}p version-{i}', 'size': 100 + i}
                    for i, quality in enumerate([1080, 2160, 2160, 1080, 2160, 1080, 2160])]
        f.releases = releases
        f.namespace['RssHelper'] = lambda: N(parse=lambda url, **kw: releases[:3] if url == 'feed-a' else releases[3:])
        f.plugin.check()
        self.assertEqual(len(f.submissions), 1)
        self.assertIn('version-6', f.submissions[0][0])

    def test_best_failed_release_allows_next_candidate(self):
        f = self.flow
        f.fail_titles.add('Show S01E01 1080p large')
        f.run_round([{'title': 'Show S01E01 1080p small', 'size': 100},
                     {'title': 'Show S01E01 1080p large', 'size': 200}])
        self.assertTrue(any('small' in title for title, _ in f.submissions))

    def test_snapshot_loaded_once_and_failure_defers(self):
        f = self.flow
        f.namespace['successful_transfers'].return_value = {
            ('电视剧', 'themoviedb', '123', ''): {1: {1}}}
        f.run_round([{'title': 'Show S01E01 1080p', 'size': 100}])
        f.namespace['successful_transfers'].assert_called_once()
        self.assertEqual(f.submissions, [])
        f.namespace['successful_transfers'].side_effect = RuntimeError('timeout')
        f.run_round([{'title': 'Show S01E02 1080p', 'size': 100, 'eps': [2]}])
        self.assertEqual(f.submissions, [])

    def test_real_check_larger_first_and_partial_missing(self):
        f = self.flow
        f.library = N(seasons={1: [1]})
        f.run_round([{'title': 'Show S01E01-E02 1080p small', 'size': 100, 'eps': [1, 2]},
                     {'title': 'Show S01E01-E02 1080p large', 'size': 200, 'eps': [1, 2]}])
        self.assertEqual(len(f.submissions), 1)
        self.assertIn('large', f.submissions[0][0])
        self.assertEqual(f.submissions[0][1], {2})

    def test_real_check_library_covered_never_fetches_torrent(self):
        f = self.flow
        f.library = N(seasons={1: [1]})
        f.run_round([{'title': 'Show S01E01 1080p', 'size': 100}])
        self.assertEqual(f.torrent_infos, [])
        self.assertEqual(f.submissions, [])

    def test_real_check_never_queries_transfer_history(self):
        f = self.flow
        f.namespace['verified_transfer_candidates'] = Mock(side_effect=AssertionError('no transfer query'))
        f.run_round([{'title': 'Show S01E01 1080p', 'size': 100}])
        self.assertEqual(len(f.torrent_infos), 1)
        self.assertEqual(len(f.submissions), 1)
        f.namespace['verified_transfer_candidates'].assert_not_called()

    def test_real_check_mapping_fallback(self):
        f = self.flow
        f.run_round([{'title': 'Show S01E01 1080p', 'size': 100, 'files': ['01.mkv']}])
        self.assertEqual(len(f.submissions), 1)

    def test_real_check_disc_is_delegated_to_host(self):
        f = self.flow
        f.run_round([{'title': 'Show S01E01 1080p', 'size': 100,
                      'files': ['BDMV/STREAM/00001.m2ts']}])
        self.assertEqual(len(f.submissions), 1)

    def test_one_empty_feed_does_not_cancel_other_feed(self):
        f = self.flow
        release = {'title': 'Show S01E01 1080p', 'size': 100}
        f.releases = [release]
        f.plugin._address = 'empty\ngood'
        f.namespace['RssHelper'] = lambda: N(parse=lambda url, **kw: [] if url == 'empty' else [release])
        f.plugin.check()
        self.assertEqual(len(f.submissions), 1)
