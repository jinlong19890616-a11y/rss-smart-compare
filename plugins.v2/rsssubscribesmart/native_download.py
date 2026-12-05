"""V3 host-driven RSS submission; no direct downloader clients or failure cache."""
import re
import json
import os
import time
import tempfile
from pathlib import Path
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


class NativeRound:
    def __init__(self, chain, query_history, page_size, media_type, logger, state_dir=None):
        self.chain = chain
        self.query_history = query_history
        self.page_size = page_size
        self.media_type = media_type
        self.logger = logger
        self.tasks = None
        self.history = {}
        self.blocked_sites = set()
        self.submitted_movies = set()
        self.submitted_episodes = {}
        self.submitted_packs = set()
        # All access occurs inside the existing cross-instance submission lock.
        self.receipt_path = (Path(state_dir) / 'rss-native-submitted-v1.json'
                             if state_dir is not None else None)

    def receipt_key(self, media, season=None):
        from .smart_guard import media_identity
        identity = media_identity(media)
        if identity is None:
            raise ValueError('媒体身份不明确，不能建立跨轮判重')
        return json.dumps([media.type.value, identity, season,
                           getattr(media, 'episode_group', None) or ''], ensure_ascii=False)

    def receipts(self):
        if self.receipt_path is None or not self.receipt_path.exists():
            return {}
        # Corrupt/unreadable state must defer, not silently permit duplicate downloads.
        data = json.loads(self.receipt_path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('version') != 1:
            raise ValueError('跨轮判重记录格式异常，暂停提交以免重复下载')
        now = time.time()
        return {k: v for k, v in data['records'].items()
                if now < v['expires']}

    def receipt_coverage(self, media, season=None):
        item = self.receipts().get(self.receipt_key(media, season))
        return set(item['episodes']) if item else set()

    def remember(self, media, season=None, episodes=None):
        if self.receipt_path is None:
            return
        data = self.receipts()
        key = self.receipt_key(media, season)
        covered = set(data.get(key, {}).get('episodes', [])) | set(episodes or [])
        data[key] = {'expires': time.time() + 48 * 3600, 'episodes': sorted(covered)}
        self.receipt_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.rss-submitted-', dir=self.receipt_path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                json.dump({'version': 1, 'records': data}, out, ensure_ascii=False)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, self.receipt_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        self.logger.info('RSS_CROSS_ROUND_SAVE 已保存成功提交季集，跨轮/跨分身保护48小时')

    @staticmethod
    def site_key(torrent, feed=''):
        site = getattr(torrent, 'site', None)
        return ('site', str(site)) if site is not None else (
            'host', urlsplit(feed or getattr(torrent, 'enclosure', '') or '').hostname)

    def fetch(self, torrent, feed=''):
        """Stop only the throttled site for this round; never persist a failure cooldown."""
        from inspect import signature
        from .preflight import looks_like_torrent, disc_format_reason
        from torrentool.api import Torrent
        key = self.site_key(torrent, feed)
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
        content, _, files = self.chain.download_torrent(torrent, **options)
        if not looks_like_torrent(content):
            if rate_limited(content, ' '.join(failures)):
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
            self.logger.warning('RSS_TORRENT_INVALID 无法取得真实文件列表，不能确认原盘规则，下轮重试')
            return None
        if disc_format_reason(files):
            self.logger.info('RSS_DISC_SKIP 种子包含原盘目录或文件，继续择优其他版本')
            return None
        return content, files, torrent_hash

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

    def pending(self, media, season, requested):
        covered = self.receipt_coverage(media, season)
        if requested and set(requested) <= covered:
            self.logger.info('RSS_CROSS_ROUND_SKIP 目标集已有成功提交记录，跨轮保护中')
            return covered
        for row in self.live_rows(media):
            if season not in episode_numbers(row.seasons, 'S'):
                continue
            # A live full-season task is the same evidence used by upstream.
            covered.update(episode_numbers(row.episodes, 'E') if row.episodes else requested)
        return covered

    def needed(self, media, meta, existing):
        """Cheap, conservative prefetch gate: library -> live tasks / this round; no transfer-history queries."""
        from .smart_guard import media_identity
        ident = (media.type.value, media_identity(media))
        if media.type != self.media_type.TV:
            if existing:
                self.logger.info('RSS_LIBRARY_SKIP 电影已在媒体库，获取种子前跳过')
                return False
            if (self.receipt_key(media) in self.receipts()
                    or ident in self.submitted_movies or self.live_rows(media)):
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
            if (existing or self.receipt_key(media) in self.receipts()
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
        if tv and episodes and len(meta.season_list) <= 1:
            self.remember(media, season, episodes)
            self.submitted_episodes.setdefault(key, set()).update(episodes)
        elif tv:
            self.submitted_packs.add(scope)
        else:
            self.remember(media)
            self.submitted_movies.add(ident)
        return True
