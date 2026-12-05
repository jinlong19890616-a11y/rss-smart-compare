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

    def persisted_round(self, directory):
        return NativeRound(self.chain, self.query, 100, self.kind, self.log,
                           state_dir=directory)

    def test_cross_round_and_clone_receipt_blocks_after_tasks_removed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            self.round = self.persisted_round(directory)
            self.assertTrue(self.submit())
            self.round = self.persisted_round(directory)
            self.assertFalse(self.round.needed(self.media, self.meta, None))
            self.assertFalse(self.submit())
            self.assertEqual(self.chain.download_single.call_count, 1)

    def test_cross_round_only_subtracts_exact_episodes_and_identity(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            self.round = self.persisted_round(directory)
            self.meta.episode_list = [1]
            self.assertTrue(self.submit(files=['Show.S01E01.mkv']))
            self.round = self.persisted_round(directory)
            self.meta.episode_list = [1, 2]
            self.assertTrue(self.submit())
            self.assertEqual(self.chain.download_single.call_args.kwargs['episodes'], {2})
            self.media.episode_group = 'other'
            self.assertTrue(self.persisted_round(directory).needed(self.media, self.meta, None))
            self.media.episode_group = None
            self.media.media_source = 'douban'
            self.assertTrue(self.persisted_round(directory).needed(self.media, self.meta, None))

    def test_failed_submit_does_not_persist_and_expiry_allows_retry(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            self.round = self.persisted_round(directory)
            self.chain.download_single.return_value = None
            self.assertFalse(self.submit())
            self.assertTrue(self.persisted_round(directory).needed(self.media, self.meta, None))
            self.chain.download_single.return_value = 'ok'
            self.assertTrue(self.submit())
            with patch.object(module.time, 'time', return_value=module.time.time() + 49 * 3600):
                self.assertTrue(self.persisted_round(directory).needed(self.media, self.meta, None))

    def test_receipts_do_not_cover_other_seasons_or_opaque_packs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            self.round = self.persisted_round(directory)
            self.assertTrue(self.submit())
            self.meta.begin_season = 2
            self.meta.season_list = [2]
            self.assertTrue(self.persisted_round(directory).needed(self.media, self.meta, None))
            self.meta.begin_season = 1
            self.meta.season_list = [1]
            self.meta.episode_list = []
            self.assertTrue(self.persisted_round(directory).needed(self.media, self.meta, None))
            self.round = self.persisted_round(directory)
            self.assertFalse(self.submit())  # Real files resolve to protected E01/E02.

    def test_movie_cross_round_and_corrupt_state_defers(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            self.round = self.persisted_round(directory)
            self.media.type = self.kind.MOVIE
            self.assertTrue(self.submit())
            self.assertFalse(self.persisted_round(directory).needed(self.media, self.meta, None))
            self.round.receipt_path.write_text('broken')
            with self.assertRaises(ValueError):
                self.persisted_round(directory).needed(self.media, self.meta, None)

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
        f.namespace.update(DownloadChain=factory, NativeRound=NativeRound,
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

    def test_real_check_disc_still_rejected(self):
        f = self.flow
        f.run_round([{'title': 'Show S01E01 1080p', 'size': 100,
                      'files': ['BDMV/STREAM/00001.m2ts']}])
        self.assertEqual(f.submissions, [])

    def test_one_empty_feed_does_not_cancel_other_feed(self):
        f = self.flow
        release = {'title': 'Show S01E01 1080p', 'size': 100}
        f.releases = [release]
        f.plugin._address = 'empty\ngood'
        f.namespace['RssHelper'] = lambda: N(parse=lambda url, **kw: [] if url == 'empty' else [release])
        f.plugin.check()
        self.assertEqual(len(f.submissions), 1)
