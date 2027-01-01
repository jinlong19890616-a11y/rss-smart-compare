"""V3 host-driven RSS submission with bounded torrent and daily-quota caches."""
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path


def successful_transfers(db_path, logger):
    """Bounded read-only snapshot, outside the submission lock; never scan log files."""
    started = time.monotonic()
    cutoff = (datetime.now() - timedelta(hours=24)).strftime('%Y-%m-%d %H:%M:%S')
    upper = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    connection = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=2)
    try:
        connection.execute('PRAGMA query_only=ON')
        connection.set_progress_handler(lambda: int(time.monotonic() - started > 3), 1000)
        rows = connection.execute(
            'SELECT type,media_source,media_id,seasons,episodes,episode_group '
            'FROM transferhistory WHERE status=1 AND date>=? AND date<=? LIMIT 50001',
            (cutoff, upper)).fetchall()
        if len(rows) > 50000:
            raise RuntimeError('24小时整理记录超过安全上限，本轮暂缓下载')
        index = {}
        for kind, source, media_id, seasons, episodes, group in rows:
            if not source or not media_id or str(media_id).strip() in ('', '0'):
                continue
            key = (kind, source, str(media_id), group or '')
            coverage = index.setdefault(key, {})
            season_set = episode_numbers(seasons, 'S')
            episode_set = episode_numbers(episodes, 'E')
            if kind == '电影':
                coverage[None] = True
            elif len(season_set) == 1 and episode_set:
                coverage.setdefault(next(iter(season_set)), set()).update(episode_set)
        logger.info('RSS_TRANSFER_SNAPSHOT 最近24小时成功记录=%s 媒体数=%s 耗时=%.1fms',
                    len(rows), len(index), (time.monotonic() - started) * 1000)
        return index
    finally:
        connection.close()
from urllib.parse import urlsplit


def episode_numbers(text, marker):
    result = set()
    for m in re.finditer(rf'{marker}(\d+)(?:-{marker}?(\d+))?', text or '', re.I):
        start, end = int(m[1]), int(m[2] or m[1])
        if 0 <= start <= end <= 10000:
            result.update(range(start, end + 1))
    return result


def rate_limited(content, reason=''):
    if isinstance(content, bytes):
        content = content.decode('utf-8', errors='replace')
    text = str(content or '') + ' ' + str(reason or '')
    return any(word in text.casefold() for word in (
        '請求過於頻繁', '请求过于频繁', 'too many requests', 'rate limit',
        '限流', '请求频率')) or bool(re.search(r'(?<!\d)429(?!\d)', text))


def single_torrent_quota(content, reason=''):
    text = (content.decode('utf-8', errors='replace') if isinstance(content, bytes)
            else str(content or '')) + ' ' + str(reason)
    return bool(re.search(r'(?:相同|同一|same).{0,12}(?:種子|种子|torrent).{0,40}(?:當天|当天|每日|每天|per day|daily)', text, re.I))


class TorrentFetchCache:
    """有界、非可执行JSON缓存；只缓存有效种子，不缓存媒体覆盖结论。"""
    def __init__(self, root):
        self.root = Path(root) / 'rss-torrent-cache-v1'

    @staticmethod
    def resource_key(site, torrent):
        import hashlib
        import json
        title = str(getattr(torrent, 'title', '') or '').strip()
        size = getattr(torrent, 'size', None)
        if not title or size is None or site == ('host', None):
            return None
        return hashlib.sha256(json.dumps([site, title, str(size)], ensure_ascii=False).encode()).hexdigest()

    def read(self, key):
        import json
        if not key:
            return None
        try:
            p = self.root / (key + '.json')
            if p.stat().st_size > 6 * 1024 * 1024:
                return None
            data = json.loads(p.read_text())
            return data if isinstance(data, dict) and data.get('expires', 0) > time.time() else None
        except (OSError, ValueError, TypeError):
            return None

    def write(self, key, data):
        import json
        import os
        import tempfile
        if not key:
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            payload = json.dumps(data, ensure_ascii=False)
            if len(payload.encode()) > 6 * 1024 * 1024:
                return
            entries = sorted(self.root.glob('*.json'), key=lambda p: p.stat().st_mtime)
            total = sum(p.stat().st_size for p in entries)
            while entries and (len(entries) >= 256 or total + len(payload.encode()) > 64 * 1024 * 1024):
                p = entries.pop(0)
                total -= p.stat().st_size
                p.unlink()
            fd, temporary = tempfile.mkstemp(dir=self.root, suffix='.tmp')
            try:
                with os.fdopen(fd, 'w') as stream:
                    stream.write(payload)
                os.replace(temporary, self.root / (key + '.json'))
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except (OSError, ValueError, TypeError):
            pass


class NativeRound:
    def __init__(self, chain, query_history, page_size, media_type, logger, transfers=None, fetch_cache=None):
        self.chain = chain
        self.query_history = query_history
        self.page_size = page_size
        self.media_type = media_type
        self.logger = logger
        self.transfers = transfers or {}
        self.fetch_cache = fetch_cache
        self.payloads = {}
        self.quota_resources = set()
        self.tasks = None
        self.history = {}
        self.blocked_sites = set()
        self.submitted_movies = set()
        self.submitted_episodes = {}
        self.submitted_packs = set()

    @staticmethod
    def site_key(torrent, feed=''):
        site = getattr(torrent, 'site', None)
        return ('site', str(site)) if site is not None else (
            'host', urlsplit(feed or getattr(torrent, 'enclosure', '') or '').hostname)

    def network_allowed(self, torrent, feed=''):
        """Read-only eligibility; quota/wait skips must not consume probe slots."""
        key = self.site_key(torrent, feed)
        resource = TorrentFetchCache.resource_key(key, torrent)
        cached = self.fetch_cache.read(resource) if self.fetch_cache else None
        if resource in self.quota_resources or (cached and cached.get('quota')):
            return False
        wait_key = TorrentFetchCache.resource_key(key, type('SiteWait', (), {
            'title': '__rss_site_wait_v1__', 'size': 0})())
        wait = self.fetch_cache.read(wait_key) if self.fetch_cache else None
        return key not in self.blocked_sites and not (wait and wait.get('site_wait'))

    def fetch(self, torrent, feed='', *, cache_only=False):
        """Reuse valid torrents; isolate daily quotas from round-local site throttling."""
        from inspect import signature
        from .preflight import looks_like_torrent
        import base64
        from torrentool.api import Torrent
        key = self.site_key(torrent, feed)
        resource = TorrentFetchCache.resource_key(key, torrent)
        if resource in self.payloads:
            self.logger.info('RSS_TORRENT_CACHE 命中本轮种子缓存，仍按最新覆盖判重')
            return self.payloads[resource]
        cached = self.fetch_cache.read(resource) if self.fetch_cache else None
        if cached and cached.get('quota'):
            self.logger.info('RSS_TORRENT_QUOTA_SKIP 该种子当日额度已耗尽，仅跳过此资源')
            return None
        if cached:
            try:
                content = base64.b64decode(cached['content'], validate=True)
                files = cached['files']
                torrent_hash = Torrent.from_string(content).info_hash
                if not looks_like_torrent(content) or not files or not isinstance(files, list):
                    raise ValueError('invalid cache')
                self.logger.info('RSS_TORRENT_CACHE 命中持久种子缓存，仍按最新覆盖判重')
                self.payloads[resource] = (content, files, torrent_hash)
                return self.payloads[resource]
            except Exception:
                # 损坏缓存只触发重新获取，不阻断资源或输出凭据。
                pass
        if cache_only:
            return None
        if resource and resource in self.quota_resources:
            self.logger.info('RSS_TORRENT_QUOTA_SKIP 该种子额度已耗尽，仅跳过此资源')
            return None
        site_cache_key = TorrentFetchCache.resource_key(key, type('SiteWait', (), {
            'title': '__rss_site_wait_v1__', 'size': 0})())
        site_wait = self.fetch_cache.read(site_cache_key) if self.fetch_cache else None
        if site_wait and site_wait.get('site_wait'):
            self.logger.info('RSS_SITE_WAIT 站点尚未到宿主许可时间，跳过网络取种；有效缓存仍可复用')
            return None
        if key in self.blocked_sites:
            self.logger.warning('RSS_SITE_RATE_LIMIT 该站本轮已限流，跳过后续请求，下轮重试')
            return None
        failures = []
        def failed(*args, **kwargs):
            failures.extend(str(x) for x in args)
            failures.extend(str(x) for x in kwargs.values())
        params = signature(self.chain.download_torrent).parameters
        options = {k: v for k, v in {'on_failure': failed, 'retry': False,
                                    'notify': False}.items() if k in params}
        started = time.monotonic()
        content, _, files = self.chain.download_torrent(torrent, **options)
        self.logger.info(f'RSS_FETCH_TIME 站点取种耗时={(time.monotonic() - started) * 1000:.1f}ms')
        if not looks_like_torrent(content):
            if single_torrent_quota(content, ' '.join(failures)):
                if resource:
                    self.quota_resources.add(resource)
                    if self.fetch_cache:
                        tomorrow = (datetime.now() + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
                        self.fetch_cache.write(resource, {'quota': True, 'expires': tomorrow.timestamp()})
                self.logger.warning('RSS_TORRENT_QUOTA 单种每日额度耗尽，仅暂缓此资源至容器本地次日00:05，不停止整站')
            elif rate_limited(content, ' '.join(failures)):
                reason = ' '.join(failures) + ' ' + (content.decode('utf-8', errors='replace') if isinstance(content, bytes) else str(content or ''))
                wait = re.search(r'站点设置的访问间隔或次数未到.{0,30}?等待\s*(\d+)\s*秒', reason)
                if wait and self.fetch_cache:
                    self.fetch_cache.write(site_cache_key, {
                        'site_wait': True, 'expires': time.time() + int(wait[1]) + 2})
                    self.logger.info('RSS_SITE_WAIT 已记录宿主返回的站点等待秒数，跨轮遵守恢复时间')
                self.blocked_sites.add(key)
                self.logger.warning('RSS_SITE_RATE_LIMIT 站点请求过于频繁，本轮停止该站，下轮重试；不冷却资源')
            else:
                self.logger.warning('RSS_TORRENT_INVALID 站点未返回有效种子，下轮重试；不冷却资源')
            return None
        try:
            torrent_hash = Torrent.from_string(content).info_hash
        except Exception:
            self.logger.warning('RSS_TORRENT_INVALID 种子解析失败，下轮重试；不冷却资源')
            return None
        if not files:
            self.logger.warning('RSS_TORRENT_INVALID 无法取得真实文件列表，下轮重试')
            return None
        payload = (content, files, torrent_hash)
        if resource:
            self.payloads[resource] = payload
            if self.fetch_cache:
                self.fetch_cache.write(resource, {
                    'content': base64.b64encode(content).decode('ascii'),
                    'files': list(files), 'expires': time.time() + 7 * 86400})
        return payload

    def task_snapshot(self):
        if self.tasks is None:
            tasks = self.chain.list_torrents()
            if tasks is None:
                raise RuntimeError('宿主下载器任务查询失败，本轮稍后重试；不写资源冷却')
            self.tasks = tasks
        return self.tasks

    def live_rows(self, media):
        from .smart_guard import media_identity
        key = (media_identity(media), getattr(media, 'episode_group', None) or '')
        tasks = {(t.downloader, str(t.hash).lower()) for t in self.task_snapshot()
                 if t.hash and '已整理' not in {x.strip() for x in (t.tags or '').split(',')}}
        if not tasks:
            return []
        if key not in self.history:
            rows, page = [], 1
            while True:
                result = self.query_history(
                    filters={'media_source': media.media_source, 'media_id': str(media.media_id),
                             'media_types': (media.type,)},
                    page={'page': page, 'count': self.page_size,
                          'sort': {'field': 'id', 'direction': 'asc'}})
                rows.extend(result.items)
                if not result.has_next:
                    break
                page += 1
            self.history[key] = rows
        return [row for row in self.history[key]
                if (row.downloader, str(row.download_hash).lower()) in tasks
                and (row.episode_group or '') == key[1]
                and media_identity(row) == media_identity(media)]

    def hash_present(self, torrent_hash):
        return any(str(t.hash).lower() == str(torrent_hash).lower()
                   for t in self.task_snapshot() if t.hash)

    def transfer_coverage(self, media):
        key = (media.type.value, media.media_source, str(media.media_id),
               getattr(media, 'episode_group', None) or '')
        return self.transfers.get(key, {})

    def pending(self, media, season, requested):
        covered = set(self.transfer_coverage(media).get(season, set()))
        if requested and requested <= covered:
            self.logger.info('RSS_TRANSFER_SKIP 目标集最近24小时已成功整理')
            return covered
        for row in self.live_rows(media):
            if season not in episode_numbers(row.seasons, 'S'):
                continue
            # A live full-season task is the same evidence used by upstream.
            covered.update(episode_numbers(row.episodes, 'E') if row.episodes else requested)
        return covered

    def needed(self, media, meta, existing):
        """Library first, then the preloaded successful-transfer snapshot and live tasks."""
        from .smart_guard import media_identity
        ident = (media.type.value, media_identity(media))
        if media.type != self.media_type.TV:
            if existing:
                self.logger.info('RSS_LIBRARY_SKIP 电影已在媒体库，获取种子前跳过')
                return False
            if self.transfer_coverage(media).get(None):
                self.logger.info('RSS_TRANSFER_SKIP 电影最近24小时已成功整理')
                return False
            if ident in self.submitted_movies or self.live_rows(media):
                self.logger.info('RSS_PREFETCH_SKIP 电影已有活动任务或本轮提交')
                return False
            return True
        season = meta.begin_season if meta.begin_season is not None else 1
        episodes = set(meta.episode_list or [])
        library = set((getattr(existing, 'seasons', None) or {}).get(season, []) or [])
        if episodes and len(meta.season_list) <= 1:
            if episodes <= library:
                self.logger.info('RSS_LIBRARY_SKIP 目标集已在媒体库，获取种子前跳过')
                return False
            key = (ident, season, getattr(media, 'episode_group', None) or '')
            covered = library | self.pending(media, season, episodes)
            covered |= self.submitted_episodes.get(key, set())
            if episodes <= covered:
                self.logger.info('RSS_PREFETCH_SKIP 目标集已有覆盖，获取种子前跳过')
                return False
        return True

    def submit(self, media, meta, torrent, existing, content, files, save_path=None,
               torrent_hash=None):
        from .smart_guard import media_identity
        from .preflight import actual_episodes
        from app.core.context import Context
        ident = (media.type.value, media_identity(media))
        tv = media.type == self.media_type.TV
        episodes = None
        season = meta.begin_season if meta.begin_season is not None else 1
        key = (ident, season, getattr(media, 'episode_group', None) or '')
        # Refresh under the shared submission lock: sibling instances may have submitted.
        self.tasks = None
        self.history.clear()
        if torrent_hash and self.hash_present(torrent_hash):
            self.logger.info('RSS_NATIVE_SKIP 同hash任务已存在')
            return False
        if not tv:
            if (existing or self.transfer_coverage(media).get(None)
                    or ident in self.submitted_movies or self.live_rows(media)):
                self.logger.info('RSS_NATIVE_SKIP 电影已在库或本轮已提交')
                return False
        else:
            scope = (ident, tuple(meta.season_list or [season]), key[2])
            if any(p[0] == ident and p[2] == key[2] and set(p[1]) & set(scope[1])
                   for p in self.submitted_packs):
                self.logger.info('RSS_NATIVE_SKIP 本轮已有季集不明确的重叠整包提交')
                return False
            episodes = set(meta.episode_list or [])
            try:
                actual = actual_episodes(files, season)
            except (ValueError, TypeError):
                actual = None
                self.logger.info('RSS_NATIVE_MAPPING 文件季集不明确，交宿主原生选择器处理，不冷却')
            if actual is not None:
                episodes = actual & episodes if episodes else actual
                if not episodes:
                    self.logger.info('RSS_NATIVE_SKIP 真实种子不包含目标集')
                    return False
            if episodes and len(meta.season_list) <= 1:
                library = set((getattr(existing, 'seasons', None) or {}).get(season, []) or [])
                covered = library | self.pending(media, season, episodes)
                covered |= self.submitted_episodes.get(key, set())
                episodes -= covered
                if not episodes:
                    self.logger.info('RSS_NATIVE_SKIP 目标集已在媒体库、活动任务或本轮提交中')
                    return False
            else:
                # Unknown/multi-season packs retain the upstream contract; never invent episodes.
                # Do not add an opaque pack over a known live task or this round's singles.
                if (any(episode_numbers(r.seasons, 'S') & set(scope[1])
                        for r in self.live_rows(media))
                        or any(k[0] == ident and k[1] in scope[1] and k[2] == key[2]
                               for k in self.submitted_episodes)):
                    self.logger.info('RSS_NATIVE_SKIP 不透明整包与活动任务重叠，等待宿主明确缺集')
                    return False
                episodes = None
        result = self.chain.download_single(
            context=Context(meta_info=meta, media_info=media, torrent_info=torrent),
            torrent_content=content, episodes=episodes,
            save_path=(save_path or '').strip() or None, username='RSS订阅')
        if not result:
            self.tasks = None
            self.history.clear()
            if not torrent_hash or not self.hash_present(torrent_hash):
                self.logger.warning('RSS_NATIVE_FAILED 宿主未确认提交，下轮重试，不写资源冷却')
                return False
            self.logger.warning('RSS_NATIVE_SUBMITTED 接口未返回成功，但宿主已有同hash任务，按已提交处理')
        if tv and episodes:
            self.submitted_episodes.setdefault(key, set()).update(episodes)
        elif tv:
            self.submitted_packs.add(scope)
        else:
            self.submitted_movies.add(ident)
        return True
