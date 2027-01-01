import datetime
import re
import traceback
import time
from copy import copy
from pathlib import Path
from threading import Lock
from typing import Optional, Any, List, Dict, Tuple

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

try:
    from app.sdk.queries import list_download_history, MAX_QUERY_PAGE_SIZE
except ImportError:
    list_download_history, MAX_QUERY_PAGE_SIZE = None, 100
from .native_download import NativeRound, TorrentFetchCache, successful_transfers

from app import schemas
from app.chain.download import DownloadChain
from app.chain.subscribe import SubscribeChain
from app.db.downloadhistory_oper import DownloadHistoryOper
from app.db.site_oper import SiteOper
from app.db import SessionFactory
from app.db.models.transferhistory import TransferHistory
from app.modules.qbittorrent import QbittorrentModule
# Importing .identity binds a module on this package; never use that name for a function.
from .smart_guard import (Guard, exclusive, resolution, rule_matches, identity as media_dedupe_identity,
                          media_identity, identity_kwargs, transfer_identity_filters)
from .preflight import (actual_episodes, hash_exists, looks_like_torrent,
                        torrent_payload_diagnostic, DeferCache)
from torrentool.api import Torrent
from .subscription_flow import ensure_subscription
from .site_identity import snapshot_sites, match_site
from .identity import identity_title_candidates as shared_identity_title_candidates, is_ambiguous_english_title
from .season_identity import (SeasonIdentityFixer, normalize_name as season_name_key,
                              download_season_reason, year_season, pack_probe_title, probe_file_evidence)
from .recognition_review import RecognitionReviewer, StructuredIdentityReviewer, apply_review
from app.core.config import settings
from app.core.context import MediaInfo, TorrentInfo, Context
from app.core.metainfo import MetaInfo
from app.helper.rss import RssHelper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import ExistMediaInfo
from app.schemas.types import SystemConfigKey, MediaType

lock = Lock()
# 仅保护插件历史的短读改写，跨插件实例共享，不占用下载/网络锁。
history_lock = Lock()

# Cap the extra TMDB detail lookups for one suspicious title.
MAX_SEASON_IDENTITY_CANDIDATES = 10


def collect_tmdb_candidates(name: str) -> List[dict]:
    """Fetch same-name TV entries plus their real TMDB season lists.

    A short-lived TmdbApi is used on purpose: this only runs for the handful of
    titles that fail the season plausibility check, and the session is always
    closed so a failed repair cannot leak an HTTP client into the plugin.
    """
    from app.modules.themoviedb.tmdbapi import TmdbApi
    from app.schemas.types import MediaType

    key = season_name_key(name)
    if not key:
        return []
    api = TmdbApi()
    try:
        try:
            hits = api.search.tv_shows(term=name) or []
        except Exception:
            raise RuntimeError("TMDB同名搜索失败") from None
        exact, loose = [], []
        for hit in hits:
            if not isinstance(hit, dict) or not hit.get("id"):
                continue
            names = {season_name_key(hit.get("name")),
                     season_name_key(hit.get("original_name"))}
            if key in names:
                exact.append(hit)
            elif any(n and (key in n or n in key) for n in names):
                loose.append(hit)
        candidates = []
        if len(exact or loose) > MAX_SEASON_IDENTITY_CANDIDATES:
            raise RuntimeError("TMDB同名候选过多，无法完整复核")
        for hit in (exact or loose)[:MAX_SEASON_IDENTITY_CANDIDATES]:
            try:
                cid = int(hit["id"])
                detail = api.get_info(mtype=MediaType.TV, tmdbid=cid) or {}
            except Exception:
                raise RuntimeError("TMDB候选详情读取失败") from None
            if not detail:
                raise RuntimeError("TMDB候选详情为空")
            candidates.append({
                "id": cid,
                "name": hit.get("name"),
                "original_name": hit.get("original_name"),
                "first_air_date": detail.get("first_air_date") or hit.get("first_air_date"),
                "number_of_seasons": detail.get("number_of_seasons"),
                "seasons": detail.get("seasons") or [],
                "popularity": hit.get("popularity") or 0,
                "vote_count": hit.get("vote_count") or 0,
            })
        return candidates
    finally:
        api.close()


def structured_name_candidates(chain, name, year, kind):
    """完整核验当前页精确同名候选，远程失败不得当成唯一命中。"""
    from app.modules.themoviedb.tmdbapi import TmdbApi
    api = TmdbApi()
    try:
        search = api.search.movies if kind == MediaType.MOVIE else api.search.tv_shows
        hits = search(term=name) or []
        if int(getattr(api.search, 'total_pages', 1) or 1) > 1:
            raise RuntimeError('候选不完整')
        if len(hits) > MAX_SEASON_IDENTITY_CANDIDATES:
            raise RuntimeError('候选过多')
        candidates = []
        for hit in hits:
            if not isinstance(hit, dict) or not hit.get('id'):
                continue
            aliases = [hit.get('title'), hit.get('original_title'),
                       hit.get('name'), hit.get('original_name')]
            if season_name_key(name) not in {season_name_key(n) for n in aliases if n}:
                continue
            date = hit.get('release_date') if kind == MediaType.MOVIE else hit.get('first_air_date')
            if not date or str(date)[:4] != str(year):
                continue
            forced_meta = MetaInfo(title=name)
            # 按搜索返回的明确ID重新识别，不再执行按名称择优。
            candidate = chain.recognize_media(
                meta=forced_meta, mtype=kind, cache=True,
                **identity_kwargs(chain.recognize_media,
                    type('TmdbIdentity', (), {'tmdb_id': int(hit['id'])})()))
            if not candidate:
                raise RuntimeError('候选详情读取失败')
            from copy import copy
            detail = api.get_info(mtype=kind, tmdbid=int(hit['id']))
            if not detail:
                raise RuntimeError('候选详情不完整')
            candidate = copy(candidate)
            object.__setattr__(candidate, '_rss_identity_aliases', list(detail.get('names') or []) + list(getattr(candidate, 'names', []) or []) + [
                detail.get('title'), detail.get('original_title'), detail.get('en_title')])
            object.__setattr__(candidate, '_rss_identity_directors', [n for p in (detail.get('credits') or {}).get('crew', [])
                if p.get('job') == 'Director' for n in [p.get('name'), p.get('original_name')] if n])
            candidates.append(candidate)
        return candidates
    finally:
        api.close()


def tmdb_review_detail(tmdb_id: int, season: Optional[int] = None):
    """使用已核实的 MoviePilot 接口读取详情或真实季集，不修改远程状态。"""
    from app.modules.themoviedb.tmdbapi import TmdbApi
    api = TmdbApi()
    try:
        if season is not None:
            return api.get_tv_season_detail(tmdbid=tmdb_id, season=season)
        return api.get_info(mtype=MediaType.TV, tmdbid=tmdb_id)
    finally:
        api.close()


def force_recognize_by_id(chain, tmdb_id: int, source_title: str):
    """Re-run MoviePilot recognition pinned to a known TMDB ID.

    A fresh MetaInfo is required: MoviePilot writes ``meta.tmdbid`` during the
    call, and the RSS meta must stay clean for the download/subscribe context.
    """
    forced_meta = MetaInfo(title=source_title or "")
    return chain.recognize_media(meta=forced_meta, mtype=MediaType.TV,
                                 cache=True, **identity_kwargs(chain.recognize_media,
                                     type('TmdbIdentity', (), {'tmdb_id': int(tmdb_id)})()))


def _has_cjk(text: str) -> bool:
    return bool(re.search(r'[\\u3400-\\u9fff]', text or ''))


def release_rank(item):
    """Rank RSS releases best-first: resolution, then file size.

    The size tie-break matters: several sites publish the same episode at the
    same resolution but very different sizes. Submitting the small one first
    makes the guard treat the larger release as an "upgrade" and download a
    second version. Unknown/malformed sizes count as zero, so a release with a
    known size is always preferred over one without it.
    """
    try:
        size = float(item.get("size") or 0)
    except (TypeError, ValueError):
        size = 0.0
    return resolution(item.get("title", "") or ""), size


def identity_title_candidates(title: str, description: str = '') -> List[str]:
    """Return conservative alternate identity titles without changing download metadata."""
    title = str(title or '').strip()
    description = str(description or '').strip()
    candidates = [title]
    # A site may put the localized title in [..] or 【..】 while the release
    # name remains English. Only accept bracket content containing CJK.
    for value in re.findall(r'[\\[【]([^\\]】]+)[\\]】]', title):
        value = re.sub(r'\\s+', ' ', value).strip()
        if _has_cjk(value):
            candidates.append(value)
    # Prefer explicit site fields; do not treat arbitrary synopsis prose as a title.
    for pattern in (r'(?:片名|标题|名称|中文名)\\s*[:：]\\s*([^|\\n;,；，]+)',
                    r'^\\s*([^|\\n]+?)\\s*[|｜]\\s*(?:类型|类别|年份|Year)\\s*[:：]'):
        for value in re.findall(pattern, description, flags=re.IGNORECASE):
            value = re.sub(r'\\s+', ' ', value).strip(' []【】')
            if _has_cjk(value):
                candidates.append(value)
    # Common PT description form: "中文片名 | 类型：...".
    first = re.split(r'[|｜\\n]', description, maxsplit=1)[0].strip(' []【】')
    if _has_cjk(first) and 1 < len(first) <= 80 and not re.search(r'(简介|剧情|类型|大小|标签)\\s*[:：]', first):
        candidates.append(first)
    result = []
    for value in candidates:
        value = re.sub(r'\\s+', ' ', value).strip()
        if value and value not in result:
            result.append(value)
    return result


def verified_transfer_candidates(ident, season):
    with SessionFactory() as db:
        # MoviePilot may use SQLite (local) or PostgreSQL (external).
        # SET TRANSACTION is PostgreSQL-only; SQLite is already safe for this read.
        if db.bind.dialect.name == "postgresql":
            db.connection().exec_driver_sql("SET TRANSACTION READ ONLY")
        query = db.query(TransferHistory).filter(
            TransferHistory.type == ident[0], *transfer_identity_filters(TransferHistory, ident),
            TransferHistory.status.is_(True))
        if season is not None:
            query = query.filter(TransferHistory.seasons == f"S{season:02d}")
        return query.order_by(TransferHistory.date.desc()).all()



class RssSubscribeSmart(_PluginBase):
    # 插件名称
    plugin_name = "智能补集 RSS"
    # 插件描述
    plugin_desc = "独立测试版：按媒体库缺集下载，整季包仅选择缺失集。"
    # 插件图标
    plugin_icon = "rss.png"
    # 插件版本
    plugin_version = "0.8.27.1"
    # 插件作者
    plugin_author = "local-compare"
    # 作者主页
    author_url = ""
    # 插件配置项ID前缀
    plugin_config_prefix = "rsssubscribesmart_"
    # 加载顺序
    plugin_order = 20
    # 可使用的用户级别
    auth_level = 2

    # 私有变量
    _scheduler: Optional[BackgroundScheduler] = None
    _cache_path: Optional[Path] = None

    # 配置属性
    _enabled: bool = False
    _cron: str = ""
    _notify: bool = False
    _onlyonce: bool = False
    _address: str = ""
    _include: str = ""
    _exclude: str = ""
    _proxy: bool = False
    _filter: bool = False
    _clear: bool = False
    _action: str = "subscribe"
    _save_path: str = ""
    _size_range: str = ""
    _tv_min_resolution: int = 0
    _movie_min_resolution: int = 0
    _tv_subtitle_mode: str = "any"
    _movie_subtitle_mode: str = "any"
    _fix_season_identity: bool = True
    # 0 为累计无上限，1/2 保留用户已有版本上限。
    _max_versions: int = 0

    def init_plugin(self, config: dict = None):

        # 停止现有任务
        self.stop_service()

        # 缺项或新配置默认为无累计上限，不覆盖明确保存的 1/2。
        try:
            self._max_versions = max(0, min(2, int((config or {}).get("max_versions", 0))))
        except (TypeError, ValueError):
            self._max_versions = 0

        # 配置
        if config:
            self.__validate_and_fix_config(config=config)
            self._enabled = config.get("enabled")
            self._cron = config.get("cron")
            self._notify = config.get("notify")
            self._onlyonce = config.get("onlyonce")
            self._address = config.get("address")
            self._include = config.get("include")
            self._exclude = config.get("exclude")
            self._proxy = config.get("proxy")
            self._filter = config.get("filter")
            self._clear = config.get("clear")
            self._action = config.get("action")
            self._save_path = config.get("save_path")
            self._size_range = config.get("size_range")
            self._tv_min_resolution = int(config.get("tv_min_resolution") or 0)
            self._movie_min_resolution = int(config.get("movie_min_resolution") or 0)
            self._tv_subtitle_mode = config.get("tv_subtitle_mode") or "any"
            self._movie_subtitle_mode = config.get("movie_subtitle_mode") or "any"
            # An existing saved config has no such key; keep the fix enabled.
            fix_value = config.get("fix_season_identity")
            self._fix_season_identity = True if fix_value is None else bool(fix_value)

        if self._clear:
            # 保存配置时立即清空，与开关、地址和 RSS 执行结果无关。
            with history_lock:
                generation = self.get_data('history_generation') or 0
                self.save_data('history_generation', generation + 1)
                self.save_data('history', [])

        if self._onlyonce:
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)
            logger.info(f"自定义订阅服务启动，立即运行一次")
            self._scheduler.add_job(func=self.check, trigger='date',
                                    run_date=datetime.datetime.now(
                                        tz=pytz.timezone(settings.TZ)) + datetime.timedelta(seconds=3)
                                    )

            # 启动任务
            if self._scheduler.get_jobs():
                self._scheduler.print_jobs()
                self._scheduler.start()

        if self._onlyonce or self._clear:
            # 关闭一次性开关
            self._onlyonce = False
            # 关闭清理缓存开关
            self._clear = False
            # 保存设置
            self.__update_config()

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        定义远程控制命令
        :return: 命令关键字、事件、描述、附带数据
        """
        pass

    def get_api(self) -> List[Dict[str, Any]]:
        """
        获取插件API
        [{
            "path": "/xx",
            "endpoint": self.xxx,
            "methods": ["GET", "POST"],
            "summary": "API说明"
        }]
        """
        return [
            {
                "path": "/delete_history",
                "endpoint": self.delete_history,
                "methods": ["GET"],
                "summary": "删除自定义订阅历史记录"
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """
        注册插件公共服务
        [{
            "id": "服务ID",
            "name": "服务名称",
            "trigger": "触发器：cron/interval/date/CronTrigger.from_crontab()",
            "func": self.xxx,
            "kwargs": {} # 定时器参数
        }]
        """
        if self._enabled and self._cron:
            return [{
                "id": "RssSubscribeSmart",
                "name": "自定义订阅服务",
                "trigger": CronTrigger.from_crontab(self._cron),
                "func": self.check,
                "kwargs": {}
            }]
        elif self._enabled:
            return [{
                "id": "RssSubscribeSmart",
                "name": "自定义订阅服务",
                "trigger": "interval",
                "func": self.check,
                "kwargs": {"minutes": 30}
            }]
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        return [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'enabled',
                                            'label': '启用插件',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'notify',
                                            'label': '发送通知',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'onlyonce',
                                            'label': '立即运行一次',
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '执行周期',
                                            'placeholder': '5位cron表达式，留空自动'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'model': 'action',
                                            'label': '动作',
                                            'items': [
                                                {'title': '订阅', 'value': 'subscribe'},
                                                {'title': '下载', 'value': 'download'},
                                                {'title': '下载并订阅', 'value': 'download_subscribe'}
                                            ]
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'address',
                                            'label': 'RSS地址',
                                            'rows': 3,
                                            'placeholder': '每行一个RSS地址'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'include',
                                            'label': '包含',
                                            'placeholder': '支持正则表达式'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'exclude',
                                            'label': '排除',
                                            'placeholder': '支持正则表达式'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow', 'content': [
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 6}, 'content': [{
                                'component': 'VSelect', 'props': {'model': 'tv_min_resolution', 'label': '电视剧最低分辨率', 'items': [
                                    {'title': '不限', 'value': 0}, {'title': '720p', 'value': 720}, {'title': '1080p', 'value': 1080}, {'title': '2160p / 4K', 'value': 2160}
                                ]}
                            }]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 6}, 'content': [{
                                'component': 'VSelect', 'props': {'model': 'movie_min_resolution', 'label': '电影最低分辨率', 'items': [
                                    {'title': '不限', 'value': 0}, {'title': '720p', 'value': 720}, {'title': '1080p', 'value': 1080}, {'title': '2160p / 4K', 'value': 2160}
                                ]}
                            }]}
                        ]
                    },
                    {
                        'component': 'VRow', 'content': [
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 6}, 'content': [{
                                'component': 'VSelect', 'props': {'model': 'tv_subtitle_mode', 'label': '电视剧中文字幕', 'items': [
                                    {'title': '不限', 'value': 'any'}, {'title': '必须有中文字幕', 'value': 'required'}, {'title': '必须无中文字幕', 'value': 'forbidden'}
                                ]}
                            }]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 6}, 'content': [{
                                'component': 'VSelect', 'props': {'model': 'movie_subtitle_mode', 'label': '电影中文字幕', 'items': [
                                    {'title': '不限', 'value': 'any'}, {'title': '必须有中文字幕', 'value': 'required'}, {'title': '必须无中文字幕', 'value': 'forbidden'}
                                ]}
                            }]}
                        ]
                    },
                    {
                        'component': 'VRow', 'content': [
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 6}, 'content': [{
                                'component': 'VTextField', 'props': {'model': 'size_range', 'label': '种子大小(GB)', 'placeholder': '如：3 或 3-5'}
                            }]},
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 6}, 'content': [{
                                'component': 'VTextField', 'props': {'model': 'save_path', 'label': '保存目录', 'placeholder': '下载时有效，留空自动'}
                            }]}
                        ]
                    },
                    {
                        'component': 'VRow', 'content': [
                            {'component': 'VCol', 'props': {'cols': 12, 'md': 6}, 'content': [{
                                'component': 'VSelect', 'props': {'model': 'max_versions', 'label': 'V2旧流程版本上限（V3原生流程仅补缺，不洗版）', 'items': [
                                    {'title': '不限（0，同轮择优，后续允许可靠升级）', 'value': 0},
                                    {'title': '1 个（只下最大的，不洗版）', 'value': 1},
                                    {'title': '2 个（允许更大/4K 资源洗版）', 'value': 2}
                                ]}
                            }]}
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'proxy',
                                            'label': '使用代理服务器',
                                        }
                                    }
                                ]
                            }, {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4,
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'filter',
                                            'label': '使用订阅优先级规则',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'clear',
                                            'label': '清理历史记录',
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 4
                                },
                                'content': [
                                    {
                                        'component': 'VSwitch',
                                        'props': {
                                            'model': 'fix_season_identity',
                                            'label': '自动复核TMDB身份、类别与真实季集',
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": False,
            "notify": True,
            "onlyonce": False,
            "cron": "*/30 * * * *",
            "address": "",
            "include": "",
            "exclude": "",
            "proxy": False,
            "clear": False,
            "filter": False,
            "action": "subscribe",
            "save_path": "",
            "size_range": "",
            "tv_min_resolution": 0,
            "movie_min_resolution": 0,
            "tv_subtitle_mode": "any",
            "movie_subtitle_mode": "any",
            "fix_season_identity": True,
            "max_versions": 0
        }

    def get_page(self) -> List[dict]:
        """
        拼装插件详情页面，需要返回页面配置，同时附带数据
        """
        # 查询同步详情
        historys = self.get_data('history')
        if not historys:
            return [
                {
                    'component': 'div',
                    'text': '暂无数据',
                    'props': {
                        'class': 'text-center',
                    }
                }
            ]
        # 数据按时间降序排序
        historys = sorted(historys, key=lambda x: x.get('time'), reverse=True)
        # 拼装页面
        contents = []
        for history in historys:
            title = history.get("title")
            poster = history.get("poster")
            mtype = history.get("type")
            time_str = history.get("time")
            contents.append(
                {
                    'component': 'VCard',
                    'content': [
                        {
                            "component": "VDialogCloseBtn",
                            "props": {
                                'innerClass': 'absolute top-0 right-0',
                            },
                            'events': {
                                'click': {
                                    'api': 'plugin/RssSubscribeSmart/delete_history',
                                    'method': 'get',
                                    'params': {
                                        'key': history.get('key') or title,
                                        'apikey': settings.API_TOKEN
                                    }
                                }
                            },
                        },
                        {
                            'component': 'div',
                            'props': {
                                'class': 'd-flex justify-space-start flex-nowrap flex-row',
                            },
                            'content': [
                                {
                                    'component': 'div',
                                    'content': [
                                        {
                                            'component': 'VImg',
                                            'props': {
                                                'src': poster,
                                                'height': 120,
                                                'width': 80,
                                                'aspect-ratio': '2/3',
                                                'class': 'object-cover shadow ring-gray-500',
                                                'cover': True
                                            }
                                        }
                                    ]
                                },
                                {
                                    'component': 'div',
                                    'content': [
                                        {
                                            'component': 'VCardTitle',
                                            'props': {
                                                'class': 'pa-1 pe-5 break-words whitespace-break-spaces'
                                            },
                                            'text': title
                                        },
                                        {
                                            'component': 'VCardText',
                                            'props': {
                                                'class': 'pa-0 px-2'
                                            },
                                            'text': f'类型：{mtype}'
                                        },
                                        {
                                            'component': 'VCardText',
                                            'props': {
                                                'class': 'pa-0 px-2'
                                            },
                                            'text': f'时间：{time_str}'
                                        }
                                    ]
                                }
                            ]
                        }
                    ]
                }
            )

        return [
            {
                'component': 'div',
                'props': {
                    'class': 'grid gap-3 grid-info-card',
                },
                'content': contents
            }
        ]

    def stop_service(self):
        """
        退出插件
        """
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown()
                self._scheduler = None
        except Exception as e:
            logger.error("退出插件失败：%s" % str(e))

    def delete_history(self, key: str, apikey: str):
        """
        删除同步历史记录
        """
        if apikey != settings.API_TOKEN:
            return schemas.Response(success=False, message="API密钥错误")
        with history_lock:
            historys = self.get_data('history') or []
            matches = [i for i, h in enumerate(historys) if h.get('key') == key]
            if not matches:
                # 兼容旧页面标题参数，但同名不同资源不能批量误删。
                matches = [i for i, h in enumerate(historys) if h.get('title') == key]
            if not matches:
                return schemas.Response(success=False, message="未找到历史记录")
            if len(matches) != 1:
                return schemas.Response(success=False, message="存在同名历史记录，请刷新页面后重试")
            generation = self.get_data('history_generation') or 0
            self.save_data('history_generation', generation + 1)
            self.save_data('history', [h for i, h in enumerate(historys) if i != matches[0]])
        return schemas.Response(success=True, message="删除成功")

    def _merge_history(self, generation, additions):
        with history_lock:
            if generation != (self.get_data('history_generation') or 0):
                # 清理/单删前启动的旧轮不再写入；下一新轮仍可记录。
                return
            history = list(self.get_data('history') or [])
            for entry in additions:
                history = [h for h in history if h.get('key') != entry['key']]
                history.append(entry)
            self.save_data('history', history)

    def __update_config(self):
        """
        更新设置
        """
        self.update_config({
            "enabled": self._enabled,
            "notify": self._notify,
            "onlyonce": self._onlyonce,
            "cron": self._cron,
            "address": self._address,
            "include": self._include,
            "exclude": self._exclude,
            "proxy": self._proxy,
            "clear": self._clear,
            "filter": self._filter,
            "action": self._action,
            "save_path": self._save_path,
            "size_range": self._size_range,
            "tv_min_resolution": self._tv_min_resolution,
            "movie_min_resolution": self._movie_min_resolution,
            "tv_subtitle_mode": self._tv_subtitle_mode,
            "movie_subtitle_mode": self._movie_subtitle_mode,
            "fix_season_identity": self._fix_season_identity,
            "max_versions": self._max_versions
        })

    def check(self):
        """Like upstream, serialize refreshes; do not queue overlapping manual runs."""
        with history_lock:
            if '_rss_run_lock' not in self.__dict__:
                self._rss_run_lock = Lock()
            run_lock = self._rss_run_lock
        if not run_lock.acquire(blocking=False):
            logger.info('RSS_RUNNING_SKIP 当前实例上一轮尚未结束，跳过重叠触发')
            return
        try:
            return self._check_round()
        finally:
            run_lock.release()

    def _check_round(self):
        """Upstream-compatible RSS actions with single-version missing-file selection."""
        if not self._address:
            return
        with history_lock:
            history_generation = self.get_data('history_generation') or 0
            history = list(self.get_data('history') or [])
        processed_titles = {item.get('key') for item in history if isinstance(item, dict)}
        history_additions = []
        download_mode = self._action in ("download", "download_subscribe")
        sites = ()
        if download_mode:
            try:
                sites = snapshot_sites(SiteOper().list())
            except Exception:
                logger.warning("RSS_SITE_CONFIG_DEFER 站点信息读取失败，本轮保留原有下载行为")
        downloadchain = DownloadChain()
        subscribechain = SubscribeChain()
        transfers = {}
        if download_mode and list_download_history is not None:
            try:
                transfers = successful_transfers(settings.CONFIG_PATH / 'user.db', logger)
            except Exception as err:
                logger.warning(f'RSS_TRANSFER_DEFER 整理成功记录读取失败，本轮暂缓下载，下轮重试：{err}')
                return
        native = (NativeRound(downloadchain, list_download_history, MAX_QUERY_PAGE_SIZE,
                              MediaType, logger, transfers=transfers,
                              fetch_cache=TorrentFetchCache(settings.PLUGIN_DATA_PATH))
                  if list_download_history is not None else None)
        # Process-local caches: they live for this RSS round only and are
        # intentionally discarded on restart so live qBittorrent/Emby state is
        # not treated as permanent truth.
        media_cache = {}
        existing_cache = {}
        subscription_cache = {}
        # 同轮电影只提交一次；TV 按媒体、季累计已提交集，防止包与单集重叠。
        submitted_movie_keys = set()
        submitted_tv_episodes = {}
        defer_cache = DeferCache(settings.PLUGIN_DATA_PATH)
        defer_cache.begin_round()
        season_fixer = SeasonIdentityFixer(
            collect_candidates=collect_tmdb_candidates,
            recognize_by_id=lambda tmdb_id, source_title: force_recognize_by_id(
                self.chain, tmdb_id, source_title),
            logger=logger,
            enabled=self._fix_season_identity,
        )
        reviewer = RecognitionReviewer(
            collect_candidates=collect_tmdb_candidates,
            get_detail=tmdb_review_detail,
            get_season=lambda cid, season: tmdb_review_detail(cid, season),
            recognize_by_id=lambda cid, source: force_recognize_by_id(self.chain, cid, source),
            logger=logger, enabled=self._fix_season_identity,
        )
        identity_reviewer = StructuredIdentityReviewer(
            recognize_name=lambda name, year, kind: structured_name_candidates(self.chain, name, year, kind),
            logger=logger)
        # Bound additional year-season inspections; no new TMDB mapping queries.
        year_probe_count = 0
        year_probe_started = None
        probe_local_count = 0
        probe_records = TorrentFetchCache(Path(settings.PLUGIN_DATA_PATH) / 'rss-probe-evidence') if native is not None else None
        cache_hits = {'media': 0, 'library': 0, 'subscription': 0}

        def recognize_cached(meta, key):
            if key not in media_cache:
                media_cache[key] = self.chain.recognize_media(meta=meta)
            else:
                cache_hits['media'] += 1
            return media_cache[key]

        def media_exists_cached(mediainfo):
            key = (getattr(mediainfo, 'type', None).value if getattr(mediainfo, 'type', None) else None,
                   media_dedupe_identity(mediainfo), getattr(mediainfo, 'year', None))
            if key not in existing_cache:
                existing_cache[key] = self.chain.media_exists(mediainfo=mediainfo)
            else:
                cache_hits['library'] += 1
            return existing_cache[key]

        def subscription_exists_cached(mediainfo, meta):
            key = (media_dedupe_identity(mediainfo), getattr(meta, 'begin_season', None))
            if key not in subscription_cache:
                subscription_cache[key] = subscribechain.exists(mediainfo=mediainfo, meta=meta)
            else:
                cache_hits['subscription'] += 1
            return subscription_cache[key]

        # Collect all feeds before selecting any resource; higher resolution first.
        batch = []
        seen_fingerprints = set()
        for url in self._address.split("\n"):
            if not url.strip():
                continue
            try:
                results = RssHelper().parse(url, proxy=self._proxy)
                if not results:
                    logger.warning("RSS_FETCH_DEFER 某个RSS为空或读取失败，跳过该源，继续处理其他RSS")
                    continue
                batch.extend(dict(result, _source_feed_url=url) for result in results)
            except Exception:
                logger.error("RSS_FETCH_DEFER 某个RSS读取失败，继续处理其他RSS")
                continue
        if not batch:
            return
        if download_mode:
            # Pick the best release first: resolution, then size as a tie-break.
            # Sorting only by resolution left equal-resolution releases in RSS
            # publish order, so a 995M copy could be submitted before a 4.45G
            # copy of the same episode; the guard then saw the bigger release as
            # an "upgrade" and downloaded a second version. With the largest
            # release submitted first, every smaller same-resolution release is
            # blocked by the existing quality check.
            batch.sort(key=release_rank, reverse=True)
        for url, results in [("本轮汇总（全部RSS）", batch)]:
            # 过滤规则
            filter_groups = self.systemconfig.get(SystemConfigKey.SubscribeFilterRuleGroups)
            # 解析数据
            for result in results:
                try:
                    title = result.get("title")
                    description = result.get("description") or ""
                    enclosure = result.get("enclosure") or ""
                    link = result.get("link") or ""
                    size = result.get("size") or 0
                    pubdate: datetime.datetime = result.get("pubdate")
                    fingerprint = (str(title).strip(), str(size), str(enclosure or link).strip())
                    # Site download links carry a rotating signature/timestamp.
                    # Backoff therefore keys on the stable release identity.
                    defer_key = (str(title).strip(), str(size))
                    if fingerprint in seen_fingerprints:
                        logger.info(f"RSS_DUPLICATE_SKIP {title}: 本轮重复资源")
                        continue
                    seen_fingerprints.add(fingerprint)
                    # 检查是否处理过
                    if not title:
                        continue
                    if (native is not None or not download_mode) and title in processed_titles:
                        logger.info(f'RSS_HISTORY_SKIP {title}: 原始资源标题已有成功处理历史；失败重试需删除该条历史')
                        continue
                    # A broken link or an unmappable torrent cannot improve on a
                    # later poll; skip it during the backoff window instead of
                    # re-fetching the same error page every refresh.
                    if native is None and defer_cache.is_deferred(defer_key):
                        logger.info(f"RSS_DEFER_BACKOFF {title}: 该资源此前发生确定性失败，冷却中跳过")
                        continue
                    # Do not use a time-based resource cooldown here.  Current
                    # qBittorrent tasks, download history, library state, and the
                    # guarded pending reservations already prevent duplicate work;
                    # a six-hour title cooldown can incorrectly suppress a retry or
                    # a better release.
                    # 检查规则
                    if self._include and not re.search(r"%s" % self._include,
                                                       f"{title} {description}", re.IGNORECASE):
                        logger.info(f"{title} - {description} 不符合包含规则")
                        continue
                    if self._exclude and re.search(r"%s" % self._exclude,
                                                   f"{title} {description}", re.IGNORECASE):
                        logger.info(f"{title} - {description} 不符合排除规则")
                        continue
                    if self._size_range:
                        sizes = [float(_size) * 1024 ** 3 for _size in self._size_range.split("-")]
                        if len(sizes) == 1 and float(size) < sizes[0]:
                            logger.info(f"{title} - 种子大小不符合条件")
                            continue
                        elif len(sizes) > 1 and not sizes[0] <= float(size) <= sizes[1]:
                            logger.info(f"{title} - 种子大小不在指定范围")
                            continue
                    # 识别媒体信息
                    meta = MetaInfo(title=title, subtitle=description)
                    meta._rss_resolution = resolution(title)
                    meta._rss_size = int(float(size or 0))
                    if not meta.name:
                        logger.warn(f"{title} 未识别到有效数据")
                        continue
                    mediainfo = None
                    identity_title = title
                    for candidate_title in shared_identity_title_candidates(title, description):
                        identity_meta = MetaInfo(title=candidate_title, subtitle=description)
                        identity_key = (candidate_title, getattr(identity_meta, 'year', None),
                                        getattr(identity_meta, 'type', None).value if getattr(identity_meta, 'type', None) else None)
                        candidate_media = recognize_cached(identity_meta, identity_key)
                        if candidate_media:
                            mediainfo = candidate_media
                            identity_title = candidate_title
                            if candidate_title != title:
                                logger.info(f"RSS_IDENTITY_FALLBACK 原始标题={title} 识别标题={candidate_title}")
                            break
                    if not mediainfo:
                        logger.warn(f'RSS_IDENTITY_DEFER {title}: 未识别到媒体信息')
                        continue
                    if not media_dedupe_identity(mediainfo):
                        logger.warning(f'RSS_IDENTITY_DEFER {title}: 缺少完整媒体来源和ID')
                        continue
                    identity_pending = False
                    if media_identity(mediainfo)[0] == 'themoviedb':
                        verified, blocked = identity_reviewer.review(mediainfo, description)
                        if blocked:
                            if download_mode and native is not None and mediainfo.type == MediaType.MOVIE:
                                identity_pending = True
                                logger.info('RSS_FILE_IDENTITY_PENDING 详情证据不足，取种后核验中文视频路径')
                            else:
                                continue
                        if verified is not mediainfo:
                            mediainfo = verified
                            meta.tmdbid = verified.tmdb_id
                            meta.year = verified.year
                    year_pending = bool(download_mode and mediainfo.type == MediaType.TV
                                        and media_identity(mediainfo)[0] == 'themoviedb'
                                        and pack_probe_title(title, meta, mediainfo))
                    if (mediainfo.type == MediaType.TV and media_identity(mediainfo)[0] == 'themoviedb'
                            and not year_pending):
                        # Generic, word-list-free repair for the "old show +
                        # newer namesake" mismatch. Only high-confidence cases
                        # are rebound; everything else keeps the original
                        # identity and continues to download normally.
                        corrected = season_fixer.repair(
                            mediainfo,
                            names=[getattr(meta, 'name', None),
                                   getattr(mediainfo, 'original_title', None),
                                   getattr(mediainfo, 'title', None)],
                            season=getattr(meta, 'begin_season', None),
                            query_title=title,
                        )
                        if corrected is not mediainfo:
                            mediainfo = corrected
                            meta.tmdbid = corrected.tmdb_id
                            meta.year = corrected.year
                    if (download_mode and mediainfo.type == MediaType.TV
                            and media_identity(mediainfo)[0] == 'themoviedb'):
                        season_reason = download_season_reason(mediainfo, meta, [title])
                        if year_pending and native is None:
                            logger.warning(f'RSS_SEASON_MAPPING_DEFER {title}: 整包须核验文件证据，旧兼容路径暂缓，不提交')
                            continue
                        if season_reason and not (year_pending and native is not None):
                            logger.warning(f'RSS_SEASON_MAPPING_DEFER {title}: {season_reason}；不取种、不提交，不写成功历史')
                            continue
                    if (not download_mode and mediainfo.type == MediaType.TV
                            and media_identity(mediainfo)[0] == 'themoviedb'):
                        review = reviewer.review(
                            mediainfo, names=[meta.name, getattr(mediainfo, 'original_title', None),
                                              getattr(mediainfo, 'title', None)],
                            season=meta.begin_season, episodes=meta.episode_list,
                            description=description, query_title=title)
                        if review.blocked:
                            continue
                        mediainfo = review.media
                        apply_review(meta, review)
                    if native is None and is_ambiguous_english_title(title, mediainfo, meta):
                        logger.warning(f'RSS_IDENTITY_AMBIGUOUS {title}: 英文标题歧义且未通过年份校验，延后处理')
                        continue
                    media_rule_resolution = self._tv_min_resolution if mediainfo.type == MediaType.TV else self._movie_min_resolution
                    media_rule_subtitle = self._tv_subtitle_mode if mediainfo.type == MediaType.TV else self._movie_subtitle_mode
                    rule_ok, rule_reason = rule_matches(
                        f"{title} {description}", media_rule_resolution, media_rule_subtitle
                    )
                    if not rule_ok:
                        logger.info(f"RSS_RULE_SKIP {title}: {rule_reason}")
                        continue
                    # 种子
                    torrentinfo = TorrentInfo(
                        title=title,
                        description=description,
                        enclosure=enclosure,
                        page_url=link,
                        size=size,
                        pubdate=pubdate.strftime("%Y-%m-%d %H:%M:%S") if pubdate else None,
                        site_proxy=self._proxy,
                    )
                    if download_mode:
                        try:
                            site = match_site(sites, link=link, enclosure=enclosure,
                                              source_feed=result.get("_source_feed_url", ""))
                            if site:
                                # 在副本上装饰；字段校验失败时保留完整的原始下载上下文。
                                decorated = copy(torrentinfo)
                                decorated.site, decorated.site_name = site
                                torrentinfo = decorated
                        except Exception:
                            logger.warning("RSS_SITE_METADATA_DEFER 站点信息补充失败，保留原有下载行为")
                    # 过滤种子
                    if self._filter and not download_mode:
                        result = self.chain.filter_torrents(
                            rule_groups=filter_groups,
                            torrent_list=[torrentinfo],
                            mediainfo=mediainfo
                        )
                        if not result:
                            logger.info(f"{title} {description} 不匹配过滤规则")
                            continue
                    if not download_mode:
                        # 媒体库已存在的剧集
                        exist_info: Optional[ExistMediaInfo] = media_exists_cached(mediainfo)
                        if mediainfo.type == MediaType.TV:
                            if exist_info:
                                exist_season = exist_info.seasons
                                if exist_season:
                                    exist_episodes = exist_season.get(meta.begin_season)
                                    if exist_episodes and set(meta.episode_list).issubset(set(exist_episodes)):
                                        logger.info(f'{mediainfo.title_year} {meta.season_episode} 己存在')
                                        continue
                        elif exist_info:
                            # 电影已存在
                            logger.info(f'{mediainfo.title_year} 己存在')
                            continue
                    # V3 follows the host's native selection and submission contract.
                    # Keep the shared lock across instances, not a direct qB client gate.
                    if download_mode and native is not None:
                        # 网络取种/身份查询不占提交锁；此处预检不是最终判重。
                        native.tasks = None
                        native.history.clear()
                        if not identity_pending and not year_pending and not native.needed(mediainfo, meta, media_exists_cached(mediainfo)):
                            continue
                        payload = None
                        probe_key = None
                        if year_pending:
                            feed = result.get('_source_feed_url', '')
                            resource = TorrentFetchCache.resource_key(native.site_key(torrentinfo, feed), torrentinfo)
                            probe_key = ('probe-v1-' + resource) if resource else None
                            record = probe_records.read(probe_key)
                            if record:
                                logger.info(f'RSS_PROBE_SEEN {title}: 已核验指纹，文件季集 {record.get("summary", "未知")}；仍暂缓，不重复占预算')
                                continue
                            if probe_local_count >= 50:
                                logger.info(f'RSS_YEAR_PROBE_BUDGET {title}: 本轮本地核验上限50条，暂缓')
                                continue
                            # Only an exact source title match proves this release is active.
                            if any(getattr(row, 'torrent_name', None) == title
                                   for row in native.live_rows(mediainfo)):
                                logger.info(f'RSS_PROBE_ACTIVE_SKIP {title}: 相同身份及原始标题已有活动任务，不取种')
                                continue
                            payload = native.fetch(torrentinfo, feed, cache_only=True)
                            if payload is None:
                                if not native.network_allowed(torrentinfo, feed):
                                    logger.info(f'RSS_PROBE_WAIT {title}: 单种配额或站点等待中，不取种、不占网络名额')
                                    continue
                                now = time.monotonic()
                                if year_probe_count >= 2 or (year_probe_started is not None
                                                            and now - year_probe_started >= 30):
                                    logger.info(f'RSS_YEAR_PROBE_BUDGET {title}: 本轮网络核验预算用尽，暂缓；不提交')
                                    continue
                                if year_probe_started is None:
                                    year_probe_started = now
                                year_probe_count += 1
                            probe_local_count += 1
                            logger.info(f'RSS_YEAR_PROBE {title}: 仅获取文件列表核验，缓存不占网络名额，不提交视频下载')
                        if payload is None:
                            payload = native.fetch(torrentinfo, result.get('_source_feed_url', ''))
                        if payload is None:
                            continue
                        torrent_content, torrent_files, torrent_hash = payload
                        if year_pending:
                            evidence = probe_file_evidence(torrent_files)
                            logger.info(f'RSS_PROBE_EVIDENCE {title}: 文件季集 {evidence["summary"]}；'
                                        f'未解析视频={evidence["unknown"]} 冲突={evidence["conflicts"]} 截断={evidence["truncated"]}')
                            probe_records.write(probe_key, dict(evidence, expires=time.time() + 86400))
                            logger.warning(f'RSS_SEASON_MAPPING_DEFER {title}: 尚无可靠映射及宿主整理传递保证，不提交、不写成功历史')
                            continue
                        if (mediainfo.type == MediaType.MOVIE
                                and media_identity(mediainfo)[0] == 'themoviedb'):
                            verified, blocked = identity_reviewer.review_files(mediainfo, torrent_files, description)
                            if blocked or (identity_pending and verified is mediainfo):
                                logger.warning('RSS_FILE_IDENTITY_DEFER 文件证据仍不足或冲突，不提交错误身份')
                                continue
                            if verified is not mediainfo:
                                mediainfo = verified
                                meta.tmdbid = verified.tmdb_id
                                meta.year = verified.year
                        if (mediainfo.type == MediaType.TV
                                and media_identity(mediainfo)[0] == 'themoviedb'):
                            try:
                                evidence_episodes = actual_episodes(torrent_files, meta.begin_season)
                            except (ValueError, TypeError):
                                evidence_episodes = None
                            if evidence_episodes:
                                review = reviewer.review(
                                    mediainfo, names=[meta.name, getattr(mediainfo, 'original_title', None),
                                                      getattr(mediainfo, 'title', None)],
                                    season=meta.begin_season, episodes=evidence_episodes,
                                    description=description, query_title=title)
                                if review.blocked:
                                    continue
                                mediainfo = review.media
                                apply_review(meta, review)
                        if (mediainfo.type == MediaType.TV
                                and media_identity(mediainfo)[0] == 'themoviedb'):
                            season_reason = download_season_reason(
                                mediainfo, meta, [title, *(torrent_files or [])])
                            if season_reason:
                                logger.warning(f'RSS_SEASON_MAPPING_DEFER {title}: {season_reason}；不提交、不写成功历史')
                                continue
                        if self._filter:
                            filtered = self.chain.filter_torrents(
                                rule_groups=filter_groups, torrent_list=[torrentinfo], mediainfo=mediainfo)
                            if not filtered:
                                logger.info('RSS_RULE_SKIP 不匹配用户配置的过滤规则')
                                continue
                        with exclusive(settings.PLUGIN_DATA_PATH):
                            # 清除预检快照，按最终身份实时查库/活动任务再提交。
                            native.tasks = None
                            native.history.clear()
                            live_existing = self.chain.media_exists(mediainfo=mediainfo)
                            if not native.needed(mediainfo, meta, live_existing):
                                continue
                            if self._action == 'download_subscribe' and mediainfo.type == MediaType.TV:
                                ensure_subscription(subscribechain, mediainfo, meta, logger)
                            if not native.submit(mediainfo, meta, torrentinfo,
                                                 live_existing,
                                                 torrent_content, torrent_files, self._save_path,
                                                 torrent_hash=torrent_hash):
                                continue
                    elif download_mode:
                        # A movie can appear in several RSS feeds/releases in one
                        # batch. Once one submission succeeds, defer later releases;
                        # Guard still decides quality across prior/live state.
                        if mediainfo.type == MediaType.MOVIE:
                            movie_key = (media_dedupe_identity(mediainfo), getattr(mediainfo, 'year', None))
                            if movie_key in submitted_movie_keys:
                                logger.info(f"RSS_ROUND_MOVIE_DEDUPE {mediainfo.title_year}: 本轮已提交其他版本")
                                continue
                        # 订阅在真实种子身份复核后、下载去重判断前创建；可疑资源不写订阅。
                        # Shared media-level guard: never delete existing torrents.
                        with exclusive(settings.PLUGIN_DATA_PATH):
                            module = QbittorrentModule()
                            if not module.get_instances():
                                module.init_module()
                            guard = Guard(settings.PLUGIN_DATA_PATH, module,
                                          DownloadHistoryOper(), logger,
                                          transferred=verified_transfer_candidates,
                                          max_versions=self._max_versions)
                            # Inspect real torrent metadata BEFORE adding any task.
                            # Never infer a release's contents from TMDB season totals.
                            torrent_content, _, torrent_files = downloadchain.download_torrent(torrentinfo)
                            if (mediainfo.type == MediaType.TV
                                    and media_identity(mediainfo)[0] == 'themoviedb'):
                                season_reason = download_season_reason(
                                    mediainfo, meta, [title, *(torrent_files or [])])
                                if season_reason:
                                    logger.warning(f'RSS_SEASON_MAPPING_DEFER {title}: {season_reason}；不提交、不写成功历史')
                                    continue
                            if not looks_like_torrent(torrent_content):
                                logger.warning(
                                    f"RSS_TORRENT_INVALID {title}: 站点返回的不是有效种子 "
                                    f"({torrent_payload_diagnostic(torrent_content)})；本资源冷却"
                                )
                                defer_cache.mark(defer_key, 'non-torrent payload')
                                continue
                            try:
                                torrent_hash = Torrent.from_string(torrent_content).info_hash
                            except Exception as err:
                                logger.warning(
                                    f"RSS_TORRENT_INVALID {title}: 种子解析失败 "
                                    f"({type(err).__name__}: {str(err)[:120]})；本资源冷却"
                                )
                                defer_cache.mark(defer_key, 'torrent parse failed')
                                continue
                            real_episodes = None
                            if mediainfo.type == MediaType.TV:
                                try:
                                    real_episodes = actual_episodes(torrent_files, meta.begin_season)
                                except (ValueError, TypeError) as err:
                                    logger.warning(
                                        f"RSS_EPISODE_DEFER {title}: {err}；该资源集数映射不可解，本资源冷却"
                                    )
                                    defer_cache.mark(defer_key, f'episode mapping: {err}')
                                    continue
                                if media_identity(mediainfo)[0] == 'themoviedb':
                                    review = reviewer.review(
                                        mediainfo, names=[meta.name, getattr(mediainfo, 'original_title', None),
                                                          getattr(mediainfo, 'title', None)],
                                        season=meta.begin_season, episodes=real_episodes,
                                        description=description, query_title=title)
                                    if review.blocked:
                                        continue
                                    mediainfo = review.media
                                    apply_review(meta, review)
                                requested = set(meta.episode_list or [])
                                if requested:
                                    real_episodes &= requested
                                if not real_episodes:
                                    logger.info(f"RSS_PREFLIGHT_SKIP {mediainfo.title_year}: 种子不包含目标集")
                                    continue
                                tv_key = (media_dedupe_identity(mediainfo), meta.begin_season)
                                real_episodes -= submitted_tv_episodes.get(tv_key, set())
                                if not real_episodes:
                                    logger.info(f"RSS_ROUND_TV_DEDUPE {mediainfo.title_year}: 本轮目标集已提交")
                                    continue
                                meta._rss_actual_episodes = real_episodes
                                meta.begin_episode = min(real_episodes)
                                meta.end_episode = max(real_episodes)
                            if self._filter:
                                filtered = self.chain.filter_torrents(
                                    rule_groups=filter_groups, torrent_list=[torrentinfo], mediainfo=mediainfo)
                                if not filtered:
                                    logger.info("RSS_RULE_SKIP 复核后的媒体不匹配过滤规则")
                                    continue
                            if self._action == "download_subscribe" and mediainfo.type == MediaType.TV:
                                ensure_subscription(subscribechain, mediainfo, meta, logger)
                            if hash_exists(module, torrent_hash):
                                logger.info(f"RSS_HASH_SKIP {mediainfo.title_year}: 同hash任务已存在，不重复提交")
                                continue
                            live_existing = media_exists_cached(mediainfo)
                            reason, selected = guard.decide(mediainfo, meta, live_existing)
                            if reason:
                                logger.info(f"RSS_DEDUPE_SKIP {mediainfo.title_year} {meta.season_episode}: {reason}")
                                continue
                            if selected:
                                logger.info(f"RSS_DEDUPE_PARTIAL {mediainfo.title_year}: 仅下载缺失集 {sorted(selected)}")
                            download_episodes = selected
                            if download_episodes is None and mediainfo.type == MediaType.TV:
                                download_episodes = set(real_episodes or [])
                            tv_key = None
                            if mediainfo.type == MediaType.TV:
                                tv_key = (media_dedupe_identity(mediainfo), meta.begin_season)
                                logger.info(
                                    f"RSS_FILE_SELECT_PLAN {mediainfo.title_year}: "
                                    f"目标集={sorted(download_episodes or [])}; "
                                    f"媒体库/任务已有集将由MoviePilot文件选择器设为priority=0"
                                )
                            result = downloadchain.download_single(
                                context=Context(meta_info=meta, media_info=mediainfo,
                                                torrent_info=torrentinfo),
                                episodes=download_episodes,
                                torrent_content=torrent_content,
                                save_path=(self._save_path or "").strip() or None,
                                username="RSS订阅"
                            )
                            if not result:
                                # MoviePilot can hand the task to qBittorrent and
                                # still return a falsy result when reading the
                                # freshly created task back fails. Treat a hash
                                # already present in the downloader as submitted,
                                # otherwise the next poll re-adds the same release.
                                try:
                                    if hash_exists(module, torrent_hash):
                                        logger.warning(
                                            f'{title} 下载器已存在同hash任务，但接口未返回任务信息；按已提交占位'
                                        )
                                        guard.reserve(mediainfo, meta, torrent_hash, download_episodes)
                                        if mediainfo.type == MediaType.MOVIE:
                                            submitted_movie_keys.add(movie_key)
                                        elif tv_key is not None:
                                            submitted_tv_episodes.setdefault(tv_key, set()).update(download_episodes)
                                        continue
                                except Exception as err:
                                    logger.warning(
                                        f'{title} 提交结果异常，下载器复查失败：'
                                        f'{type(err).__name__}: {str(err)[:120]}'
                                    )
                                logger.error(f'{title} 下载失败；不记录媒体占位，允许补下')
                                continue
                            guard.reserve(mediainfo, meta, result, download_episodes)
                            if mediainfo.type == MediaType.MOVIE:
                                submitted_movie_keys.add(movie_key)
                            elif tv_key is not None:
                                submitted_tv_episodes.setdefault(tv_key, set()).update(download_episodes)
                    else:
                        # 检查是否在订阅中
                        subflag = subscription_exists_cached(mediainfo, meta)
                        if subflag:
                            logger.info(f'{mediainfo.title_year} {meta.season} 正在订阅中')
                            continue
                        # 添加订阅
                        subscribechain.add(title=mediainfo.title,
                                           year=mediainfo.year,
                                           mtype=mediainfo.type,
                                           **identity_kwargs(subscribechain.add, mediainfo),
                                           season=meta.begin_season,
                                           exist_ok=True,
                                           username="RSS订阅")
                    # 存储历史记录
                    history = [h for h in history if h.get("key") != title]
                    entry = {
                        "title": f"{mediainfo.title} {meta.season}",
                        "key": f"{title}",
                        "type": mediainfo.type.value,
                        "year": mediainfo.year,
                        "poster": mediainfo.get_poster_image(),
                        "overview": mediainfo.overview,
                        "tmdbid": mediainfo.tmdb_id,
                        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    }
                    history.append(entry)
                    processed_titles.add(title)
                    history_additions.append(entry)
                except Exception as err:
                    logger.error(f'RSS_ITEM_DEFER {title if "title" in locals() else "<unknown>"}: {str(err)}')
            logger.info(f"RSS {url} 刷新完成")
        logger.info(
            f"RSS_CACHE_SUMMARY media_hits={cache_hits['media']} "
            f"library_hits={cache_hits['library']} subscription_hits={cache_hits['subscription']} "
            f"media_keys={len(media_cache)} library_keys={len(existing_cache)} "
            f"subscription_keys={len(subscription_cache)}"
        )
        if season_fixer.stats["suspect"]:
            logger.info(
                f"RSS_SEASON_IDENTITY_SUMMARY suspect={season_fixer.stats['suspect']} "
                f"fixed={season_fixer.stats['fixed']} kept={season_fixer.stats['skipped']}"
            )
        # 仅合并本轮新增，不用轮初快照覆盖并发清理、删除或其他轮新增。
        self._merge_history(history_generation, history_additions)

    def __log_and_notify_error(self, message):
        """
        记录错误日志并发送系统通知
        """
        logger.error(message)
        self.systemmessage.put(message, title="自定义订阅")

    def __validate_and_fix_config(self, config: dict = None) -> bool:
        """
        检查并修正配置值
        """
        size_range = config.get("size_range")
        if size_range and not self.__is_number_or_range(str(size_range)):
            self.__log_and_notify_error(f"自定义订阅出错，种子大小设置错误：{size_range}")
            config["size_range"] = None
            return False
        return True

    @staticmethod
    def __is_number_or_range(value):
        """
        检查字符串是否表示单个数字或数字范围（如'5', '5.5', '5-10' 或 '5.5-10.2'）
        """
        return bool(re.match(r"^\d+(\.\d+)?(-\d+(\.\d+)?)?$", value))
