"""Local RSS pre-download guard. No torrent deletion; qBittorrent only.
Identity: media type + TMDB + exact season/episode. Unknown overlap defers.
"""
import contextlib
import fcntl
import html
import json
import re
import time
from html.parser import HTMLParser
from pathlib import Path

VIDEO = {'.mkv', '.mp4', '.avi', '.ts', '.m2ts', '.mov', '.wmv', '.webm', '.mpeg', '.mpg'}
FAILED = {'error', 'missingFiles'}


def resolution(text):
    values = [int(x) for x in re.findall(r'(?i)(?<!\d)(4320|2160|1080|720|576|480|360)[pi](?!\d)', text or '')]
    if re.search(r'(?i)(?<![a-z0-9])4k(?![a-z0-9])', text or ''):
        values.append(2160)
    return max(values, default=0)


def blocks(candidate, existing, candidate_size=0, existing_size=0):
    """Return True when an existing copy blocks this candidate.

    Only the established 1080p -> 2160p resolution upgrade is automatic,
    and a known smaller candidate is blocked when sizes are comparable.
    Size is a proxy, not a measurement of bitrate or visual quality.
    At equal resolution, a substantially larger release may be an upgrade,
    but callers must supply sizes with matching scope (movie or one episode).
    Unknown sizes never establish an upgrade.
    """
    if not candidate or not existing:
        return True
    if candidate != existing:
        if candidate == 2160 and existing == 1080:
            return candidate_size > 0 and existing_size > 0 and candidate_size < existing_size
        return True
    if candidate_size > 0 and existing_size > 0:
        return candidate_size < existing_size * 1.25
    return True


def has_chinese_subtitle(text):
    """Return whether RSS metadata explicitly advertises Chinese subtitles.

    Audio-language markers such as 国语/粤语 are deliberately excluded: they
    do not prove that a subtitle stream exists.  RSS descriptions often use
    phrases like ``字幕素材`` or ``简体字幕`` instead of the short ``中字``
    tag, so those forms are accepted as explicit subtitle evidence.
    """
    text = text or ''
    # Some RSS providers double-escape HTML entities more than once.
    for _ in range(4):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    patterns = (
        r'中字|简中|繁中|简繁|中文字幕|中字幕|中英|简英|繁英',
        r'CHS|CHT|BIG5|(?<![A-Z])GB(?![A-Z])|CNSUB',
        r'中文翻译|字幕组|字幕素材|字幕翻译|中日双语|中韩双语',
        r'(?:简体|繁体|简繁体|中文).{0,8}字幕',
        r'(?:内封|内嵌|外挂|硬字幕|软字幕).{0,8}(?:中字|中文|字幕)',
        r'(?:中字|中文|字幕).{0,8}(?:内封|内嵌|外挂|硬字幕|软字幕)',
        r'Chinese(?:\.Sub|[ ._-]*Subtitle)',
    )
    return any(re.search(r'(?i)' + pattern, text) for pattern in patterns)


def rule_matches(text, minimum_resolution=0, subtitle_mode='any'):
    """Apply a conservative RSS quality/subtitle rule to visible metadata."""
    current = resolution(text)
    if minimum_resolution and current < int(minimum_resolution):
        return False, f'分辨率 {current or "未知"} 低于要求 {minimum_resolution}'
    subtitle = has_chinese_subtitle(text)
    if subtitle_mode == 'required' and not subtitle:
        return False, '未标注中文字幕'
    if subtitle_mode == 'forbidden' and subtitle:
        return False, '标注了中文字幕'
    return True, ''


def media_identity(media):
    """V3 primary identity wins over auxiliary IDs; V2 falls back to TMDB."""
    source = getattr(media, 'media_source', None)
    source = getattr(source, 'value', source)
    mid = getattr(media, 'media_id', None)
    if source or mid:
        if not source or mid in (None, '', 0, '0'):
            return None
        return str(source), str(mid).strip()
    mid = getattr(media, 'tmdb_id', None) or getattr(media, 'tmdbid', None)
    return ('themoviedb', str(mid)) if mid else None


def identity(media):
    pair = media_identity(media)
    kind = getattr(media, 'type', None)
    kind = getattr(kind, 'value', kind)
    if not pair or kind not in {'电影', '电视剧'}:
        return None
    # Keep existing TMDB pending keys compatible across the upgrade.
    if pair[0] == 'themoviedb':
        try:
            return kind, int(pair[1])
        except (TypeError, ValueError):
            return None
    return kind, pair[0] + ':' + pair[1]


def identity_kwargs(method, media):
    """Select a signature before calling; never retry a mutating call on TypeError."""
    from inspect import signature
    pair = media_identity(media)
    if not pair:
        raise ValueError('缺少完整媒体来源和ID')
    params = signature(method).parameters
    if 'media_source' in params and 'media_id' in params:
        from app.schemas.types import MediaSource
        return {'media_source': MediaSource(pair[0]), 'media_id': pair[1]}
    if pair[0] != 'themoviedb':
        raise ValueError('旧版接口不支持该媒体来源')
    return {'tmdbid': int(pair[1])}


def transfer_identity_filters(model, ident):
    """Use both V3 source and native ID, never compare IDs across providers."""
    if hasattr(model, 'media_source') and hasattr(model, 'media_id'):
        value = ident[1]
        source, mid = (str(value).split(':', 1) if isinstance(value, str) and ':' in value
                       else ('themoviedb', str(value)))
        return (model.media_source == source, model.media_id == mid)
    if not isinstance(ident[1], int):
        raise ValueError('旧版历史表不支持该媒体来源')
    return (model.tmdbid == ident[1],)


def explicit_pairs(text):
    """Only explicit single-season, single-episode video names are trusted."""
    matches = list(re.finditer(r'(?i)S(\d{1,3})[ ._-]*E(\d{1,4})(?!\d)', text))
    if len(matches) != 1:
        return None
    m = matches[0]
    if re.match(r'(?i)(?:[ ._-]*E\d|\s*-\s*(?:E)?\d)', text[m.end():]):
        return None
    return int(m[1]), int(m[2])


def rss_size_scope(media, meta):
    """Return a trustworthy RSS size and its explicit TV episode, if any.

    RSS enclosure sizes describe the entire release, never a selected subset
    of a pack.  Do not infer per-episode sizes by dividing a pack total.
    """
    size = int(getattr(meta, '_rss_size', 0) or 0)
    if identity(media)[0] == '电影':
        return size, None
    title = getattr(meta, 'org_string', '') or getattr(meta, 'orginal_title', '') or ''
    pair = explicit_pairs(title)
    episodes = set(getattr(meta, 'episode_list', None) or [])
    if pair and pair[0] == getattr(meta, 'begin_season', None) and episodes == {pair[1]}:
        return size, pair
    return 0, None


def selected_pairs(files):
    selected = [f for f in files if f.get('priority', 1) != 0 and Path(f['name']).suffix.lower() in VIDEO]
    if not selected:
        return None
    pairs = {explicit_pairs(Path(f['name']).name) for f in selected}
    return None if None in pairs else pairs


def release_tokens(text):
    """Extract stable release tokens for a conservative same-torrent check."""
    value = re.sub(r'(?i)\b(complete|proper|repack|2160p|1080p|720p|web[- .]?dl|blu[- .]?ray|h\.?26[45]|x26[45]|hevc|avc|aac|ddp|dts|hdr|dv|atmos|remux|nf|amzn|dsnp)\b', ' ', text or '')
    return {x for x in re.findall(r'[a-z0-9]{2,}', value.lower()) if not x.isdigit()}


def same_release(candidate_title, torrent_name, season, episode_list=None):
    """Fail closed when qBittorrent already has the same identifiable release."""
    c = release_tokens(candidate_title)
    t = release_tokens(torrent_name)
    if not c or not t or len(c & t) < 2:
        return False
    if season is not None:
        season_mark = f's{int(season):02d}'
        if season_mark not in (torrent_name or '').lower().replace(' ', ''):
            return False
    overlap = len(c & t) / max(1, min(len(c), len(t)))
    return overlap >= 0.65


@contextlib.contextmanager
def exclusive(root, timeout=30):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / 'rss-download-dedupe.lock').open('a') as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('RSS判重锁超时，本条延后处理')
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class Guard:
    def __init__(self, root, module, history, logger, transferred=None, max_versions=0):
        self.root = Path(root)
        self.module = module
        self.history = history
        self.logger = logger
        self.pending = self.root / 'rss-download-pending.json'
        self.transferred = transferred
        # 0 不限制累计版本数；1/2 保留既有版本上限策略。
        try:
            self.max_versions = max(0, int(max_versions))
        except (TypeError, ValueError):
            self.max_versions = 0

    def decide(self, media, meta, existing):
        """Return (skip reason, selected missing episodes or None). Called locked."""
        ident = identity(media)
        if not ident:
            raise RuntimeError('媒体身份不明确，延后处理')
        tv = ident[0] == '电视剧'
        season = getattr(meta, 'begin_season', None)
        episodes = set(getattr(meta, '_rss_actual_episodes', None) or getattr(meta, 'episode_list', None) or [])
        seasons = set(getattr(meta, 'season_list', None) or [])
        if tv and (season is None or len(seasons) > 1):
            raise RuntimeError('跨季包或季号不明确，需人工确认后下载')
        candidate = resolution(getattr(meta, 'org_string', '') or getattr(meta, 'orginal_title', '') or '')
        candidate = getattr(meta, '_rss_resolution', candidate)
        candidate_size, candidate_pair = rss_size_scope(media, meta)
        covered = set()
        verified_low = set()
        verified_low_movie = False
        # Hard cap for movie versions: at most max_versions independently
        # identified transferred/live/pending versions for the same identity.
        movie_versions = set()
        # TV version cap is per season/episode, not per show. A season pack
        # contributes a version only for its explicitly identified episodes.
        tv_versions = {}
        library_episodes = set((getattr(existing, 'seasons', None) or {}).get(season, []) or []) if tv and existing else set()
        # A successful MoviePilot transfer is a completed download even when
        # upload/Emby indexing is delayed by remote rate limits. Emby absence
        # must never turn this fact back into a missing episode.
        if self.transferred:
            for row in self.transferred(ident, season):
                path = Path(row.dest or '')
                if not path.is_absolute() or path.suffix.lower() not in VIDEO:
                    continue
                try:
                    # A local destination may be moved to an upload queue or
                    # replaced by a STRM path after transfer. TransferHistory
                    # status is the authoritative completed-download fact;
                    # only reject explicitly invalid paths, not remote latency.
                    if path.exists() and path.is_file() and path.stat().st_size <= 0:
                        continue
                except OSError as exc:
                    raise RuntimeError('无法核实整理目标文件，延后处理') from exc
                old_resolution = resolution(path.name)
                old_size = path.stat().st_size if path.is_file() else 0
                if not tv:
                    movie_versions.add((old_resolution, old_size))
                    if blocks(candidate, old_resolution, candidate_size, old_size):
                        return '已成功整理且目标电影文件仍存在（同级或更高/未知分辨率）', None
                    verified_low_movie = True
                    continue
                pair = explicit_pairs(path.name)
                if pair and pair[0] == season:
                    tv_versions.setdefault(pair[1], set()).add((old_resolution, old_size))
                    # 整理成功仍是覆盖事实；只有本地同集文件提供完整质量
                    # 依据，且 blocks 明确允许升级时，才能撤销媒体库覆盖。
                    size = candidate_size if pair == candidate_pair else 0
                    if (old_size > 0 and size > 0 and candidate and old_resolution
                            and not blocks(candidate, old_resolution, size, old_size)):
                        verified_low.add(pair[1])
                    else:
                        covered.add(pair[1])
        if not tv and existing and not verified_low_movie:
            return '媒体库已有电影，尚无可靠1080p升级依据', None
        covered.update(library_episodes - verified_low)
        if tv and episodes and episodes.issubset(covered):
            return '已入库或成功整理，且目标集数仍存在', None
        servers = self.module.get_instances()
        if not servers:
            raise RuntimeError('没有可查询的qBittorrent下载器，延后处理')
        torrents = []
        for name, server in servers.items():
            result = server.get_torrents()
            if not result or result[0] is None or result[1]:
                raise RuntimeError('下载器查询失败，延后处理')
            torrents.extend((name, server, t) for t in result[0])
        rows = self.history.get_by_hashes([t['hash'] for _, _, t in torrents])
        for name, server, torrent in torrents:
            if torrent.get('state') in FAILED:
                continue
            row = rows.get(torrent['hash']) or rows.get(torrent['hash'].lower())
            if not row:
                # Unrecognized manually added downloads are not matched by fuzzy title.
                if 'MOVIEPILOT' in (torrent.get('tags') or ''):
                    raise RuntimeError('下载任务尚无媒体历史映射，延后处理')
                continue
            if identity(row) != ident:
                continue
            if getattr(row, 'downloader', None) and row.downloader != name:
                continue
            old_resolution = resolution(torrent.get('name') or getattr(row, 'torrent_name', ''))
            old_size = int(torrent.get('size') or torrent.get('total_size') or 0)
            if not tv:
                movie_versions.add((old_resolution, old_size))
                if blocks(candidate, old_resolution, candidate_size, old_size):
                    return '同一电影已有同级或更高/未知分辨率任务', None
                continue
            files = server.get_files(torrent['hash'])
            if files is None:
                raise RuntimeError('无法读取同媒体任务文件，延后处理')
            # Disabled videos provide no coverage, including same-title packs.
            videos = [f for f in files if Path(f['name']).suffix.lower() in VIDEO]
            if videos and all(f.get('priority', 1) == 0 for f in videos):
                continue
            pairs = selected_pairs(files)
            if pairs is None:
                row_seasons = {int(x) for x in re.findall(r'S(\d+)', row.seasons or '')}
                if not row_seasons or season in row_seasons:
                    raise RuntimeError('同季任务集数尚不明确，延后处理')
                continue
            for file in files:
                if file.get('priority', 1) == 0 or Path(file['name']).suffix.lower() not in VIDEO:
                    continue
                pair = explicit_pairs(Path(file['name']).name)
                if pair and pair[0] == season:
                    tv_versions.setdefault(pair[1], set()).add((resolution(Path(file['name']).name) or old_resolution,
                                                                 int(file.get('size') or file.get('file_size') or 0)))
                file_resolution = resolution(Path(file['name']).name) or old_resolution
                file_size = int(file.get('size') or file.get('file_size') or 0)
                size = candidate_size if pair == candidate_pair else 0
                if pair and pair[0] == season and blocks(candidate, file_resolution, size, file_size):
                    covered.add(pair[1])
        pending = json.loads(self.pending.read_text()) if self.pending.exists() else []
        cap = self.max_versions
        if cap and not tv and len(movie_versions) >= cap:
            return f'同一电影已有 {len(movie_versions)} 个版本，达到版本上限（{cap}）', None
        if cap and tv and episodes and all(len(tv_versions.get(ep, set())) >= cap for ep in episodes):
            return f'本季目标集均已有 {cap} 个版本，达到版本上限', None
        now = time.time()
        pending = [p for p in pending if now - p['time'] < 120]
        for p in pending:
            if tuple(p['identity']) != ident:
                continue
            # Count pending versions even when quality would otherwise allow an upgrade.
            if tv and p.get('season') == season:
                for ep in p.get('episodes', []):
                    tv_versions.setdefault(ep, set()).add((p.get('resolution', 0), p.get('size', 0)))
            if not tv:
                movie_versions.add((p.get('resolution', 0), p.get('size', 0)))
            # Legacy pending rows and pack totals have no per-episode scope.
            size = candidate_size if not tv or tuple(p.get('size_episode') or []) == candidate_pair else 0
            if not blocks(candidate, p.get('resolution', 0), size, p.get('size', 0)):
                continue
            if not tv:
                if cap and len(movie_versions) >= cap:
                    return f'同一电影已有 {len(movie_versions)} 个版本，达到版本上限（{cap}）', None
                return '同一电影刚刚提交下载', None
            if p['season'] == season:
                if not p['episodes'] or not episodes:
                    return '同季资源刚刚提交，等待任务信息', None
                for ep in p['episodes']:
                    tv_versions.setdefault(ep, set()).add((p.get('resolution', 0), p.get('size', 0)))
                if cap and all(len(tv_versions.get(ep, set())) >= cap for ep in episodes):
                    return f'本季目标集均已有 {cap} 个版本，达到版本上限', None
                covered.update(p['episodes'])
        if cap and not tv and len(movie_versions) >= cap:
            return f'同一电影已有 {len(movie_versions)} 个版本，达到版本上限（{cap}）', None
        if tv and episodes:
            capped = {ep for ep in episodes if cap and len(tv_versions.get(ep, set())) >= cap}
            missing = episodes - covered - capped
            if not missing:
                return '同季集已在媒体库或下载任务中', None
            return None, missing if missing != episodes else None
        if tv and covered:
            raise RuntimeError('整季包存在集数重叠但缺少完整集数，需人工确认')
        return None, None

    def reserve(self, media, meta, hash_value, selected=None):
        now = time.time()
        entries = json.loads(self.pending.read_text()) if self.pending.exists() else []
        entries = [p for p in entries if now - p['time'] < 120]
        size, size_episode = rss_size_scope(media, meta)
        entries.append({'identity': identity(media), 'season': getattr(meta, 'begin_season', None),
                        'episodes': sorted(selected or getattr(meta, 'episode_list', None) or []),
                        'resolution': getattr(meta, '_rss_resolution', resolution(getattr(meta, 'org_string', ''))),
                         'size': size, 'size_episode': size_episode,
                        'hash': hash_value, 'time': now})
        temporary = self.pending.with_suffix('.tmp')
        temporary.write_text(json.dumps(entries, ensure_ascii=False))
        temporary.replace(self.pending)
