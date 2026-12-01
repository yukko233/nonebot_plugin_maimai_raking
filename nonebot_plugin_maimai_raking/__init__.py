"""
nonebot-plugin-maimai-raking

一个基于 NoneBot2 的舞萌 DX 分群排行榜插件
"""
from nonebot import require, get_driver, on_command, get_plugin_config, get_bots
from nonebot.plugin import PluginMetadata
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.permission import SUPERUSER
from nonebot.params import CommandArg
from nonebot.adapters.onebot.v11.permission import GROUP_ADMIN, GROUP_OWNER
from nonebot.message import event_preprocessor
from nonebot.log import logger
from nonebot.adapters.onebot.v11 import Message
from nonebot.typing import T_State
from datetime import datetime
import unicodedata
from typing import List, Optional, Tuple

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler

require("nonebot_plugin_localstore")

from .config import Config
from .database import Database
from .api import MaimaiAPI, SongSearchResult
from .song_utils import is_utage_song, split_utage_title
from .oauth import (
    OAuthConsentRequired,
    OAuthError,
    OAuthManager,
    OAuthNotConfigured,
    OAuthQuotaExceeded,
    OAuthRateLimited,
)
from .lxns_oauth import (
    LxnsOAuthConsentRequired,
    LxnsOAuthError,
    LxnsOAuthManager,
    LxnsOAuthNotConfigured,
    LxnsOAuthQuotaExceeded,
)
from .render import (
    render_ranking_image,
    clear_cover_memory_cache,
    get_help_image,
    get_song_type_display,
    pre_render_help_images,
)

__plugin_meta__ = PluginMetadata(
    name="舞萌排行榜",
    description="一个基于 NoneBot2 的舞萌 DX 分群排行榜插件",
    usage=""" 
    超管命令：
    - 刷新排行榜
    - 更新歌曲数据
    - 清理缓存
    - 清理数据库
    
    管理员命令：
    - 开启舞萌排行榜
    - 关闭舞萌排行榜
    - 刷新群昵称
    - 刷新昵称
    - 加入排行榜 <QQ号/@用户>
    - 退出排行榜 <QQ号/@用户>
    
    用户命令：
    - 绑定水鱼账号
    - 解绑水鱼账号
    - 绑定落雪账号
    - 解绑落雪账号
    - 切换查分器 [水鱼/落雪]
    - 加入排行榜 [QQ号/@用户]
    - 退出排行榜 [QQ号/@用户]
    - 刷新成绩
    - wmrk <歌曲名/别名/ID> [难度] [页码] - 按成绩排行；可在歌曲名前或后加 dx/标/宴 标签（标签与歌曲名之间可不加空格）；每页 20 人，末尾加数字翻页
    - 逆wmrk <歌曲名/别名/ID> [难度] [页码] - 只显示成绩垫底的玩家，名次倒序标注（最后一名在最上面）
    - dxrk <歌曲名/别名/ID> [难度] [页码] - 按 DX 分排行
    - wmbm <歌曲名/别名/ID>
    - wmrt [分段] - 查看本群 Rating 排行榜
      例如：wmrt 查询全部，wmrt5 查询15000分段
    - wmrk帮助 - 查看使用帮助
    - wmrk管理帮助 - 查看管理帮助
    """,
    type="application",
    homepage="https://github.com/yukko233/nonebot_plugin_maimai_raking",
    config=Config,
    supported_adapters={"~onebot.v11"},
)

# 加载配置
driver = get_driver()
config = get_plugin_config(Config)

# 初始化数据库和 API
db = Database()
oauth = OAuthManager(
    db=db,
    client_id=config.maimai_oauth_client_id,
    client_secret=config.maimai_oauth_client_secret,
    scope=config.maimai_oauth_scope,
    authorization_server=config.maimai_oauth_base_url,
)
lxns_oauth = LxnsOAuthManager(
    db=db,
    client_id=config.maimai_lxns_oauth_client_id,
    client_secret=config.maimai_lxns_oauth_client_secret,
    scope=config.maimai_lxns_oauth_scope,
    base_url=config.maimai_lxns_oauth_base_url,
)
api = MaimaiAPI(oauth, lxns_oauth)

SOURCE_DIVINGFISH = "divingfish"
SOURCE_LXNS = "lxns"
SOURCE_LABELS = {
    SOURCE_DIVINGFISH: "水鱼",
    SOURCE_LXNS: "落雪",
}


def _oauth_bind_prompt() -> str:
    return (
        "请先绑定水鱼账号：发送「绑定水鱼账号」获取授权链接。\n"
        "授权完成后再重试本命令。"
    )


def _lxns_bind_prompt() -> str:
    return (
        "请先绑定落雪账号：发送「绑定落雪账号」获取授权链接，"
        "完成授权后将授权码发回 Bot。"
    )


def _oauth_binding_message(qq: str, device: dict, retry_hint: str) -> str:
    verification_uri = (
        device.get("verification_uri_complete")
        or device.get("verification_uri")
        or "https://auth.diving-fish.com/device"
    )
    user_code = device.get("user_code", "")
    return (
        "请在浏览器中打开下面的链接完成水鱼账号授权：\n"
        f"{verification_uri}\n"
        f"设备码：{user_code}\n"
        f"请确认授权页显示的绑定身份为：{oauth.binding_label(str(qq))}\n"
        f"{retry_hint}"
    )


def _oauth_error_message(error: OAuthError) -> str:
    if isinstance(error, LxnsOAuthNotConfigured):
        return (
            "❌ 插件尚未配置落雪 OAuth 应用，请联系管理员设置 client_id 和 client_secret。"
        )
    if isinstance(error, LxnsOAuthConsentRequired):
        return f"❌ 当前落雪授权未完成，需要重新授权。\n{_lxns_bind_prompt()}"
    if isinstance(error, LxnsOAuthQuotaExceeded):
        return "❌ 落雪 OAuth 请求过于频繁，请稍后重试。"
    if isinstance(error, LxnsOAuthError):
        if error.code in {"binding_session_missing", "invalid_state"}:
            return f"❌ {error.message}"
        return "❌ 落雪 OAuth 请求失败，请稍后重试。"
    if isinstance(error, OAuthNotConfigured):
        return "❌ 插件尚未配置水鱼 OAuth 应用，请联系管理员设置 client_id 和 client_secret。"
    if isinstance(error, OAuthConsentRequired):
        return f"❌ 当前水鱼授权未完成，需要重新授权。\n{_oauth_bind_prompt()}"
    if isinstance(error, OAuthQuotaExceeded):
        return "❌ 已达到水鱼 OAuth 今日调用上限，请等待下一个 UTC 自然日再试。"
    if isinstance(error, OAuthRateLimited):
        return "❌ 水鱼 OAuth 换票过于频繁，请稍后再试。"
    return "❌ 水鱼 OAuth 请求失败，请稍后重试。"


async def _get_player_records_for_user(qq: str):
    """按用户设置的数据源获取成绩。"""
    source = await db.get_user_data_source(str(qq))
    records = await api.get_player_records(str(qq), source=source)
    return source, records


async def _delete_sent_message(bot: Bot, send_result):
    """认证成功后撤回授权链接消息；撤回失败不影响后续业务。"""
    if not isinstance(send_result, dict):
        return
    message_id = send_result.get("message_id")
    if message_id is None:
        return
    try:
        await bot.delete_msg(message_id=int(message_id))
    except Exception as e:
        logger.warning(f"撤回 OAuth 授权消息失败: {e}")


# 群昵称缓存
group_nickname_cache: dict = {}


async def refresh_custom_alias_cache():
    """同步数据库中的自定义别名至 API 缓存"""
    custom_aliases = await db.get_all_custom_aliases()
    api.set_custom_aliases(custom_aliases)


def _normalize_command_token(value: str) -> str:
    return unicodedata.normalize("NFKC", value or "").casefold().strip()


_RANKING_DIFFICULTIES = {
    "绿": 0,
    "basic": 0,
    "bas": 0,
    "黄": 1,
    "advanced": 1,
    "adv": 1,
    "红": 2,
    "expert": 2,
    "exp": 2,
    "紫": 3,
    "master": 3,
    "白": 4,
    "remaster": 4,
    "re:master": 4,
    "re master": 4,
    "宴": 10,
    "宴谱": 10,
    "utage": 10,
    "utage谱": 10,
}

_RANKING_DIFFICULTY_NAMES = {
    0: "Basic（绿）",
    1: "Advanced（黄）",
    2: "Expert（红）",
    3: "Master（紫）",
    4: "Re:Master（白）",
    10: "宴谱",
}

_RANKING_CHART_TYPES = {
    "dx": "dx",
    "标准": "standard",
    "标": "standard",
    "standard": "standard",
    "sd": "standard",
}


def _ranking_chart_type(token: str) -> Optional[str]:
    """解析排行榜查询中的 DX/标准谱面标签。"""
    return _RANKING_CHART_TYPES.get(_normalize_command_token(token))


# 允许紧贴歌曲名书写的 DX/标准谱面标签。宴谱侧只认“宴”和曲库里宴谱自带的
# 方括号标签（如 奏、協、発、玉），这些标签随曲库变化，由
# ``_utage_attached_tags`` 动态收集。
_ATTACHED_CHART_TYPE_TAGS = ("standard", "dx", "sd", "标准", "标")

# 与曲库无关的宴谱标签；其余宴谱标签取自歌曲标题的方括号。
_UTAGE_ATTACHED_FALLBACK = "宴"


def _utage_attached_tags() -> Tuple[str, ...]:
    """收集紧贴写法可用的宴谱标签：``宴`` 加上曲库中宴谱自带的标签。"""
    tags = {_UTAGE_ATTACHED_FALLBACK}
    for song in api.music_data:
        if not isinstance(song, dict) or not is_utage_song(song):
            continue
        title_parts = split_utage_title(song.get("title"))
        if title_parts is not None and title_parts[0]:
            tags.add(title_parts[0])
    return tuple(sorted(tags, key=len, reverse=True))


def _detach_ranking_candidates_once(
    text: str, utage_tags: Tuple[str, ...] = ()
) -> List[str]:
    """生成拆分紧贴标签后的候选写法（分别尝试拆前缀、拆后缀、以及两端同时拆）。"""
    text = text.strip()
    tags = tuple(
        sorted(set(_ATTACHED_CHART_TYPE_TAGS) | set(utage_tags), key=len, reverse=True)
    )
    # 预计算规范化后的标签：简繁转换不便宜，避免每次比较都重跑一遍。
    normalized_tags = tuple(
        (tag, api._normalize_search_text(tag, compact=True)) for tag in tags
    )
    normalized_utage_tags = {
        api._normalize_search_text(tag, compact=True) for tag in utage_tags
    }

    candidates: List[str] = []

    def add_candidate(value: Optional[str]):
        if value and value != text and value not in candidates:
            candidates.append(value)

    title_parts = split_utage_title(text)
    if title_parts is not None and title_parts[0] and title_parts[1]:
        marker_norm = api._normalize_search_text(title_parts[0], compact=True)
        if marker_norm in normalized_utage_tags:
            bracket_detached = f"[{title_parts[0]}] {title_parts[1]}"
            add_candidate(bracket_detached)
            suffix_after_bracket = _detach_ranking_tag_side(
                bracket_detached, normalized_tags, prefix=False
            )
            add_candidate(suffix_after_bracket)

    prefix_detached = _detach_ranking_tag_side(text, normalized_tags, prefix=True)
    suffix_detached = _detach_ranking_tag_side(text, normalized_tags, prefix=False)
    add_candidate(prefix_detached)
    add_candidate(suffix_detached)
    if prefix_detached is not None:
        both_detached = _detach_ranking_tag_side(
            prefix_detached, normalized_tags, prefix=False
        )
        add_candidate(both_detached)
    return candidates


def _detach_ranking_candidates(
    query: str, utage_tags: Tuple[str, ...] = ()
) -> List[str]:
    """把紧贴歌曲名的谱面标签拆成独立 token 候选列表。"""
    text = query.strip()
    parts = text.split()
    if len(parts) > 1:
        difficulty_options = [(1, parts[-1])]
        if len(parts) > 2:
            difficulty_options.insert(0, (2, " ".join(parts[-2:])))
        for token_count, raw_token in difficulty_options:
            difficulty_token = _normalize_command_token(raw_token)
            target_difficulty = _RANKING_DIFFICULTIES.get(difficulty_token)
            if target_difficulty is not None and target_difficulty != 10:
                song_part = " ".join(parts[:-token_count]).strip()
                if song_part:
                    return [
                        f"{candidate} {raw_token}".strip()
                        for candidate in _detach_ranking_candidates_once(
                            song_part, utage_tags
                        )
                    ]
                break
    return _detach_ranking_candidates_once(text, utage_tags)


def _detach_ranking_tags(query: str, utage_tags: Tuple[str, ...] = ()) -> str:
    """把紧贴歌曲名的谱面标签拆成独立 token。

    ``dx群青``、``群青dx``、``宴洗脑``、``洗脑宴``、``玉gdp`` 这类没有空格的
    写法会在这里补上空格，后续仍复用按空格切分的解析逻辑；原本就带空格的
    写法不受影响。
    """
    candidates = _detach_ranking_candidates(query, utage_tags)
    return candidates[0] if candidates else query.strip()


def _detach_ranking_tag_side(
    text: str, normalized_tags: Tuple[Tuple[str, str], ...], *, prefix: bool
) -> Optional[str]:
    """按最长标签拆下某一侧的紧贴标签；拆不动时返回 ``None``。"""
    # 长标签优先，避免被更短的标签抢先命中（如 standard 与 sd）；比较时用
    # 规范化后的文本，兼容日文异体字和全角字符。
    for tag, normalized_tag in normalized_tags:
        tag_length = len(tag)
        if len(text) <= tag_length:
            continue
        raw = text[:tag_length] if prefix else text[len(text) - tag_length:]
        if api._normalize_search_text(raw, compact=True) != normalized_tag:
            continue
        rest = text[tag_length:] if prefix else text[: len(text) - tag_length]
        boundary = rest[:1] if prefix else rest[-1:]
        if not boundary.strip():
            # 已经带空格，说明这个标签拆过了；换更短的标签会切坏歌名。
            return None
        return f"{tag} {rest.strip()}" if prefix else f"{rest.strip()} {tag}"
    return None


def _filter_ranking_chart_results(
    results: List[SongSearchResult], chart_type: Optional[str]
) -> List[SongSearchResult]:
    if chart_type is None:
        return results
    filtered = []
    seen_ids = set()
    for result in results:
        song = result.song
        if is_utage_song(song):
            continue
        is_dx = _normalize_command_token(str(song.get("type", ""))) == "dx"
        target_song = (
            song
            if (chart_type == "dx") == is_dx
            else api.find_chart_variant(song, chart_type)
        )
        if target_song is None:
            continue
        song_id = str(target_song.get("id", ""))
        if song_id in seen_ids:
            continue
        seen_ids.add(song_id)
        filtered.append(
            result
            if target_song is song
            else SongSearchResult(
                song=target_song,
                score=result.score,
                matched_by=result.matched_by,
            )
        )
    return filtered


def _format_song_candidates(results: List[SongSearchResult]) -> str:
    top_score = results[0].score if results else 0
    candidates = []
    for result in results:
        if top_score >= 700 and result.score < 500:
            continue
        song = result.song
        if is_utage_song(song):
            continue
        candidates.append(f"- {song.get('title', '未知歌曲')}（ID: {song.get('id', '未知')}）")
        if len(candidates) >= 5:
            break
    return (
        "匹配到多个歌曲，请使用更完整的歌曲名、别名或 ID：\n"
        + "\n".join(candidates)
    )


def _format_utage_candidates(results: List[SongSearchResult], base_query: str) -> str:
    candidates = []
    for result in results[:5]:
        song = result.song
        title_parts = split_utage_title(song.get("title"))
        marker = title_parts[0] if title_parts else "宴"
        candidates.append(
            f"- {song.get('title', '未知宴谱')}（查询：{base_query} {marker}，"
            f"ID: {song.get('id', '未知')}）"
        )
    return "该原歌有多个宴谱，请使用方括号内的标签区分：\n" + "\n".join(candidates)


async def _resolve_song_query(query: str) -> Tuple[Optional[dict], Optional[str]]:
    """解析歌曲查询；结果接近时返回候选提示，避免静默误匹配。"""
    results = await api.search_songs(query, limit=5)
    if results and results[0].score >= 940:
        return results[0].song, None
    song, _, search_hint = await _resolve_ranking_query(query)
    if song is not None or search_hint is not None:
        return song, search_hint
    if not results:
        return None, None
    if api.is_ambiguous_song_search(results):
        return None, _format_song_candidates(results)
    return results[0].song, None


async def _resolve_ranking_query(
    query: str,
) -> Tuple[Optional[dict], Optional[int], Optional[str]]:
    """解析排行榜歌曲、难度、谱面类型和宴谱标签。

    同时支持带空格与紧贴歌曲名的标签写法（如 ``dx群青``、``群青标``、``宴洗脑``、
    ``玉gdp``）。当原始查询本身已是精确匹配的歌曲名或别名，或匹配质量不低于
    拆分标签后的结果时，保留原始查询，避免把 ``refrain``、``回る空うさぎ`` 等
    正常歌名或别名误拆为标签。
    """
    query = query.strip()
    if not query:
        return None, None, None

    raw_song, raw_diff, raw_hint, raw_score = await _resolve_ranking_candidate(query)
    if raw_song is not None and raw_score >= 940:
        return raw_song, raw_diff, None

    detached_candidates = _detach_ranking_candidates(query, _utage_attached_tags())
    best_det = (None, None, None, 0)
    for detached in detached_candidates:
        det_song, det_diff, det_hint, det_score = await _resolve_ranking_candidate(
            detached
        )
        if (det_song is not None or det_hint is not None) and (
            det_score > best_det[3]
            or (det_score == best_det[3] and det_song is not None and best_det[0] is None)
        ):
            best_det = (det_song, det_diff, det_hint, det_score)

    if (best_det[0] is not None or best_det[2] is not None) and best_det[3] > raw_score:
        return best_det[0], best_det[1], best_det[2]

    return raw_song, raw_diff, raw_hint


async def _resolve_ranking_query_once(
    query: str,
) -> Tuple[Optional[dict], Optional[int], Optional[str]]:
    """解析单个候选写法；解析不到歌曲时返回空结果。"""
    song, target_difficulty, search_hint, _ = await _resolve_ranking_candidate(query)
    return song, target_difficulty, search_hint


async def _resolve_ranking_candidate(
    query: str,
) -> Tuple[Optional[dict], Optional[int], Optional[str], int]:
    """解析单个候选写法并返回最佳匹配得分。"""
    query = query.strip()
    parts = query.split()
    chart_type = None

    # DX/标准标签既可以放在歌曲名前，也可以放在歌曲名后。循环处理两端，
    # 也兼容“dx 标 歌曲名”这类组合写法。
    while len(parts) > 1:
        leading_type = _ranking_chart_type(parts[0])
        trailing_type = _ranking_chart_type(parts[-1])
        if leading_type is not None:
            chart_type = leading_type
            parts.pop(0)
            continue
        if trailing_type is not None:
            chart_type = trailing_type
            parts.pop()
            continue
        break

    target_difficulty = None
    song_query = " ".join(parts).strip()
    utage_requested = False
    utage_marker = None
    if len(parts) > 1:
        difficulty_options = [(1, parts[-1])]
        if len(parts) > 2:
            difficulty_options.insert(0, (2, " ".join(parts[-2:])))
        for token_count, raw_token in difficulty_options:
            difficulty_token = _normalize_command_token(raw_token)
            target_difficulty = _RANKING_DIFFICULTIES.get(difficulty_token)
            if target_difficulty is not None:
                song_query = " ".join(parts[:-token_count]).strip()
                if target_difficulty == 10:
                    utage_requested = True
                    target_difficulty = None
                break

    song_parts = song_query.split()
    while len(song_parts) > 1:
        leading_type = _ranking_chart_type(song_parts[0])
        trailing_type = _ranking_chart_type(song_parts[-1])
        if leading_type is not None:
            chart_type = leading_type
            song_parts.pop(0)
            continue
        if trailing_type is not None:
            chart_type = trailing_type
            song_parts.pop()
            continue
        break

    # 宴谱标签也允许放在歌曲名前；原有的后置写法继续保留。方括号会在
    # compact 规范化时去掉，因此 [宴]、［宴］和宴都可以使用。
    utage_markers = api.get_utage_markers()
    marker_indexes = []
    if len(song_parts) > 1:
        marker_indexes = [0, -1]
    for marker_index in marker_indexes:
        possible_marker = api._normalize_search_text(
            song_parts[marker_index], compact=True
        )
        if possible_marker in {"宴", "宴谱", "utage", "utage谱"}:
            utage_requested = True
            utage_marker = None
            song_parts.pop(marker_index)
            break
        if possible_marker in utage_markers:
            utage_requested = True
            utage_marker = song_parts[marker_index]
            song_parts.pop(marker_index)
            break
    song_query = " ".join(song_parts).strip()

    results = await api.search_songs(song_query, limit=20) if song_query else []
    results = _filter_ranking_chart_results(results, chart_type)

    if utage_requested:
        utage_capable = [
            result
            for result in results
            if is_utage_song(result.song)
            or bool(api.get_utage_variants(result.song, utage_marker))
        ]
        if utage_capable and utage_capable[0].score >= 720:
            utage_capable = [
                result for result in utage_capable if result.score >= 500
            ]
        if not utage_capable:
            return None, target_difficulty, None, 0
        best_score = utage_capable[0].score
        if api.is_ambiguous_song_search(utage_capable):
            return (
                None,
                target_difficulty,
                _format_song_candidates(utage_capable),
                best_score,
            )
        if is_utage_song(utage_capable[0].song):
            return utage_capable[0].song, None, None, best_score
        utage_results = api.get_utage_variants(utage_capable[0].song, utage_marker)
        if not utage_results:
            return None, None, None, 0
        if len(utage_results) > 1:
            return (
                None,
                None,
                _format_utage_candidates(utage_results, song_query),
                best_score,
            )
        return utage_results[0].song, None, None, best_score

    results = results[:5]
    if not results:
        return None, target_difficulty, None, 0
    best_score = results[0].score
    if api.is_ambiguous_song_search(results):
        return None, target_difficulty, _format_song_candidates(results), best_score
    return results[0].song, target_difficulty, None, best_score


def _equals_ignore_case(a: str, b: str) -> bool:
    return a.lower() == b.lower()

async def get_group_nickname(bot: Bot, qq: str, group_id: str) -> str:
    """获取群内昵称（从缓存中获取）"""
    cache_key = f"{group_id}_{qq}"
    return group_nickname_cache.get(cache_key, qq)

async def update_group_nicknames(bot: Bot, group_id: str):
    """更新指定群的所有排行榜用户昵称，自动清理不存在的用户"""
    try:
        users = await db.get_group_users(group_id)
        if not users:
            return
        
        logger.info(f"开始更新群 {group_id} 的 {len(users)} 个用户昵称")
        success_count = 0
        removed_count = 0
        missing_users = []  # 判定为“成员不存在”的用户，先收集再统一清理
        
        for qq in users:
            try:
                # 获取群成员信息
                member_info = await bot.get_group_member_info(group_id=int(group_id), user_id=int(qq))
                # 群名片（card）优先，如果没有则使用QQ昵称（nickname）
                nickname = member_info.get("card") or member_info.get("nickname", qq)
                if not nickname.strip():  # 如果群名片为空字符串，使用QQ昵称
                    nickname = member_info.get("nickname", qq)
                
                # 更新缓存
                cache_key = f"{group_id}_{qq}"
                group_nickname_cache[cache_key] = nickname
                success_count += 1
            except Exception as e:
                # 只有明确是“成员不存在”（ActionFailed 且 retcode=1200）时才视为退群，
                # 网络/连接类异常（如 WS 未连接、请求超时、API 不可用）不能作为删除依据。
                is_member_not_found = (
                    isinstance(e, ActionFailed)
                    and (
                        e.info.get("retcode") == 1200
                        or "成员不存在" in str(e.info.get("message", ""))
                    )
                )
                if is_member_not_found:
                    logger.warning(f"用户 {qq} 在群 {group_id} 不存在，加入待清理列表")
                    missing_users.append(qq)
                else:
                    logger.warning(f"更新群 {group_id} 中用户 {qq} 的昵称失败: {e}")
                    # 如果获取群成员信息失败，尝试获取QQ昵称作为备用
                    try:
                        info = await bot.get_stranger_info(user_id=int(qq))
                        nickname = info.get("nickname", qq)
                        cache_key = f"{group_id}_{qq}"
                        group_nickname_cache[cache_key] = nickname
                        success_count += 1
                    except Exception as e2:
                        logger.warning(f"获取QQ {qq} 昵称也失败: {e2}")
        
        # 群级保护：如果群里所有用户都被判定为“不存在”（成功 0 个），
        # 大概率是机器人离线/账号异常/不在群等系统性问题，而不是所有用户真的退群了。
        # 此时跳过清理，避免把整群玩家的成绩数据误删。
        if missing_users and len(missing_users) == len(users):
            logger.warning(
                f"群 {group_id} 的全部 {len(users)} 个用户均被判定为不存在，"
                f"疑似机器人离线或账号异常，跳过自动清理，请确认连接状态"
            )
        else:
            for qq in missing_users:
                await db.remove_invalid_user_from_group(qq, group_id)
                # 同时清理缓存
                cache_key = f"{group_id}_{qq}"
                if cache_key in group_nickname_cache:
                    del group_nickname_cache[cache_key]
                removed_count += 1
        
        logger.info(f"群 {group_id} 昵称更新完成，成功: {success_count}/{len(users)}，清理: {removed_count}")
    except Exception as e:
        logger.error(f"更新群 {group_id} 昵称时发生未预期的错误: {e}")
        raise


# ==================== OAuth 授权命令 ====================

bind_maimai_account = on_command(
    "绑定水鱼账号",
    aliases={"水鱼授权", "舞萌授权"},
    priority=5,
    block=True,
)


@bind_maimai_account.handle()
async def _(bot: Bot, event):
    """使用 Device Authorization 将当前 QQ 绑定到水鱼账号。"""
    user_id = str(event.user_id)
    try:
        device = await oauth.start_device_authorization(user_id)
    except OAuthError as e:
        await bind_maimai_account.finish(_oauth_error_message(e))
        return

    auth_message = await bind_maimai_account.send(
        MessageSegment.reply(event.message_id)
        + _oauth_binding_message(
            user_id,
            device,
            "授权完成后 Bot 会自动继续，等待期间请不要重复发送绑定命令。",
        )
    )

    try:
        await oauth.poll_device_authorization(user_id, device)
        await _delete_sent_message(bot, auth_message)
    except OAuthError as e:
        await bind_maimai_account.finish(_oauth_error_message(e))
        return

    await bind_maimai_account.finish(
        "✅ 水鱼账号绑定成功！现在可以发送「加入排行榜」或「刷新成绩」。"
    )


unbind_maimai_account = on_command(
    "解绑水鱼账号",
    aliases={"取消水鱼授权"},
    priority=5,
    block=True,
)


@unbind_maimai_account.handle()
async def _(event):
    """撤销当前 QQ 的水鱼 OAuth 授权。"""
    user_id = str(event.user_id)
    try:
        await oauth.revoke_user(user_id)
    except Exception as e:
        logger.error(f"解绑用户 {user_id} 的水鱼账号失败: {e}")
        await unbind_maimai_account.finish("❌ 解绑失败，请稍后重试！")
        return
    await unbind_maimai_account.finish("✅ 已清除本地水鱼授权并请求撤销远端 Token。")


bind_lxns_account = on_command(
    "绑定落雪账号",
    aliases={"落雪授权", "绑定落雪", "绑定lxns", "lxbind"},
    priority=5,
    block=True,
)


@bind_lxns_account.handle()
async def _(event, args: Message = CommandArg()):
    """使用授权码流程绑定当前 QQ 的落雪账号。"""
    user_id = str(event.user_id)
    text = args.extract_plain_text().strip()

    if not text:
        try:
            authorization_url = lxns_oauth.build_authorization_url(user_id)
        except OAuthError as e:
            await bind_lxns_account.finish(_oauth_error_message(e))
            return
        await bind_lxns_account.finish(
            "请在浏览器中打开下面的链接完成落雪账号授权：\n"
            f"{authorization_url}\n"
            "授权完成后，请发送「绑定落雪账号 授权码」；也可以直接把完整回调链接作为参数发送。"
        )
        return

    code, state = lxns_oauth.extract_authorization_response(text)
    if not code:
        await bind_lxns_account.finish(
            "❌ 未识别到有效的落雪授权码，请发送授权码或完整回调链接。"
        )
        return

    try:
        await lxns_oauth.exchange_code(user_id, code, state)
    except OAuthError as e:
        await bind_lxns_account.finish(_oauth_error_message(e))
        return
    except Exception as e:
        logger.error(f"绑定用户 {user_id} 的落雪账号失败: {e}")
        await bind_lxns_account.finish("❌ 落雪账号绑定失败，请稍后重试！")
        return

    await bind_lxns_account.finish(
        "✅ 落雪账号绑定成功！现在可以发送「切换查分器 落雪」并刷新成绩。"
    )


unbind_lxns_account = on_command(
    "解绑落雪账号",
    aliases={"取消落雪授权", "解绑落雪", "解绑lxns"},
    priority=5,
    block=True,
)


@unbind_lxns_account.handle()
async def _(event):
    """清除当前 QQ 的落雪 OAuth 授权。"""
    user_id = str(event.user_id)
    try:
        await lxns_oauth.clear_tokens(user_id)
    except Exception as e:
        logger.error(f"解绑用户 {user_id} 的落雪账号失败: {e}")
        await unbind_lxns_account.finish("❌ 解绑失败，请稍后重试！")
        return
    await unbind_lxns_account.finish(
        "✅ 已清除本地落雪授权；如需撤销远端授权，请在落雪账号设置中操作。"
    )


switch_data_source = on_command(
    "切换查分器",
    aliases={"查分器", "切换数据源", "数据源"},
    priority=5,
    block=True,
)


@switch_data_source.handle()
async def _(event, args: Message = CommandArg()):
    """切换当前用户使用的成绩数据源。"""
    user_id = str(event.user_id)
    value = args.extract_plain_text().strip().casefold()
    source_aliases = {
        "水鱼": SOURCE_DIVINGFISH,
        "水鱼查分器": SOURCE_DIVINGFISH,
        "divingfish": SOURCE_DIVINGFISH,
        "df": SOURCE_DIVINGFISH,
        "落雪": SOURCE_LXNS,
        "落雪查分器": SOURCE_LXNS,
        "lxns": SOURCE_LXNS,
        "lx": SOURCE_LXNS,
    }

    if not value:
        current = await db.get_user_data_source(user_id)
        await switch_data_source.finish(
            f"当前查分器：{SOURCE_LABELS[current]}\n"
            "发送「切换查分器 水鱼」或「切换查分器 落雪」进行切换。"
        )
        return

    source = source_aliases.get(value)
    if source is None:
        await switch_data_source.finish(
            "❌ 不支持的数据源，请选择：水鱼 或 落雪。"
        )
        return

    if source == SOURCE_LXNS and not lxns_oauth.is_configured:
        await switch_data_source.finish(
            "❌ 管理员尚未配置落雪 OAuth，暂时无法使用落雪查分器。"
        )
        return
    if source == SOURCE_DIVINGFISH and not oauth.is_configured:
        await switch_data_source.finish(
            "❌ 管理员尚未配置水鱼 OAuth，暂时无法使用水鱼查分器。"
        )
        return

    await db.set_user_data_source(user_id, source)
    token = (
        await db.get_lxns_oauth_tokens(user_id)
        if source == SOURCE_LXNS
        else await db.get_oauth_tokens(user_id)
    )
    if not token:
        bind_prompt = _lxns_bind_prompt() if source == SOURCE_LXNS else _oauth_bind_prompt()
        await switch_data_source.finish(
            f"✅ 已切换到{SOURCE_LABELS[source]}查分器。\n{bind_prompt}"
        )
        return
    await switch_data_source.finish(f"✅ 已切换到{SOURCE_LABELS[source]}查分器。")

# ==================== 管理员命令 ====================

enable_ranking = on_command(
    "开启舞萌排行榜",
    permission=SUPERUSER | GROUP_ADMIN | GROUP_OWNER,
    priority=5,
    block=True,
)

@enable_ranking.handle()
async def _(event: GroupMessageEvent):
    """开启舞萌排行榜功能"""
    group_id = str(event.group_id)
    await db.enable_group(group_id)
    await enable_ranking.finish("✅ 已在本群开启舞萌排行榜功能！")


disable_ranking = on_command(
    "关闭舞萌排行榜",
    permission=SUPERUSER | GROUP_ADMIN | GROUP_OWNER,
    priority=5,
    block=True,
)

@disable_ranking.handle()
async def _(event: GroupMessageEvent):
    """关闭舞萌排行榜功能"""
    group_id = str(event.group_id)
    await db.disable_group(group_id)
    await disable_ranking.finish("❌ 已在本群关闭舞萌排行榜功能！")


refresh_ranking = on_command(
    "刷新排行榜",
    permission=SUPERUSER,
    priority=5,
    block=True,
)

@refresh_ranking.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """手动刷新排行榜"""
    group_id = str(event.group_id)
    
    if not await db.is_group_enabled(group_id):
        return
    
    await refresh_ranking.send("正在刷新排行榜数据，请稍候...")
    
    users = await db.get_group_users(group_id)
    if not users:
        await refresh_ranking.finish("本群暂无用户加入排行榜！")
        return
    
    success_count = 0
    fail_count = 0
    
    for qq in users:
        try:
            source, records = await _get_player_records_for_user(qq)
            if records:
                await db.update_user_records(qq, records)
                success_count += 1
            else:
                fail_count += 1
                logger.warning(f"获取用户 {qq} 的成绩失败")
        except OAuthError as e:
            fail_count += 1
            logger.warning(f"获取用户 {qq} 的 OAuth 成绩失败: {e.code or 'oauth_error'}")
        except Exception as e:
            fail_count += 1
            logger.error(f"获取用户 {qq} 的成绩时出错: {e}")
    msg = f"刷新完成！\n成功: {success_count} 人\n失败: {fail_count} 人"
    await refresh_ranking.finish(msg)


refresh_nicknames = on_command(
    "刷新群昵称",
    permission=SUPERUSER | GROUP_ADMIN | GROUP_OWNER,
    priority=5,
    block=True,
)

refresh_nickname = on_command(
    "刷新昵称",
    permission=SUPERUSER | GROUP_ADMIN | GROUP_OWNER,
    priority=5,
    block=True,
)

update_music_data = on_command(
    "更新歌曲数据",
    permission=SUPERUSER,
    priority=5,
    block=True,
)

@refresh_nicknames.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """手动刷新群昵称"""
    group_id = str(event.group_id)
    
    if not await db.is_group_enabled(group_id):
        return
    
    users = await db.get_group_users(group_id)
    if not users:
        await refresh_nicknames.finish("本群暂无用户加入排行榜！")
        return
    
    await refresh_nicknames.send(f"正在刷新群昵称，共 {len(users)} 位用户...")
    
    try:
        await update_group_nicknames(bot, group_id)
        # 使用 send 而不是 finish，避免 FinishedException
        await refresh_nicknames.send("✅ 群昵称刷新完成！")
    except Exception as e:
        logger.error(f"刷新群昵称失败: {e}")
        # 使用 send 而不是 finish，避免 FinishedException
        await refresh_nicknames.send("❌ 刷新群昵称失败，请稍后重试！")


@refresh_nickname.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """手动刷新群昵称"""
    group_id = str(event.group_id)
    
    if not await db.is_group_enabled(group_id):
        return
    
    users = await db.get_group_users(group_id)
    if not users:
        await refresh_nickname.finish("本群暂无用户加入排行榜！")
        return
    
    await refresh_nickname.send(f"正在刷新群昵称，共 {len(users)} 位用户...")
    
    try:
        await update_group_nicknames(bot, group_id)
        # 使用 send 而不是 finish，避免 FinishedException
        await refresh_nickname.send("✅ 群昵称刷新完成！")
    except Exception as e:
        logger.error(f"刷新群昵称失败: {e}")
        # 使用 send 而不是 finish，避免 FinishedException
        await refresh_nickname.send("❌ 刷新群昵称失败，请稍后重试！")


@update_music_data.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """更新水鱼歌曲数据"""
    await update_music_data.send("正在更新歌曲数据，请稍候...")
    
    try:
        await api.load_music_data()
        await api.load_alias_data_force()
        await refresh_custom_alias_cache()
        
        # 检查是否成功加载
        if api.music_data:
            song_count = len(api.music_data)
            alias_count = len(api.alias_data)
            await update_music_data.send(
                f"✅ 歌曲数据更新完成！\n"
                f"共加载 {song_count} 首歌曲、{alias_count} 条别名"
            )
        else:
            await update_music_data.send("❌ 歌曲数据更新失败，未加载到任何歌曲数据！")
            
    except Exception as e:
        logger.error(f"更新歌曲数据时出错: {e}")
        await update_music_data.send("❌ 更新歌曲数据失败，请稍后重试！")


clear_cache_cmd = on_command(
    "清理缓存",
    permission=SUPERUSER,
    priority=5,
    block=True,
)

@clear_cache_cmd.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """清理所有歌曲封面缓存"""
    await clear_cache_cmd.send("正在清理缓存，请稍候...")
    
    try:
        # 清理数据库缓存
        db_count = await api.clear_cover_cache()
        # 清理内存缓存
        memory_count = clear_cover_memory_cache()
        
        total_count = db_count + memory_count
        
        await clear_cache_cmd.send(
            f"✅ 缓存清理完成！\n"
            f"数据库缓存：{db_count} 条\n"
            f"内存缓存：{memory_count} 条\n"
            f"总计：{total_count} 条"
        )
        
    except Exception as e:
        logger.error(f"清理缓存时出错: {e}")
        await clear_cache_cmd.send("❌ 清理缓存失败，请稍后重试！")


refresh_records = on_command("刷新成绩", priority=10, block=True)

@refresh_records.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """刷新自己的成绩"""
    group_id = str(event.group_id)
    user_id = str(event.user_id)
    
    if not await db.is_group_enabled(group_id):
        return
    
    # 检查用户是否在排行榜中
    if not await db.is_user_in_group(user_id, group_id):
        await refresh_records.finish("你还未加入本群排行榜！")
        return
    
    # 保留刷新日志，供定时任务判断当天是否已经手动刷新过。
    today = datetime.now().strftime("%Y-%m-%d")
    await refresh_records.send("正在刷新你的成绩数据，请稍候...")
    
    try:
        # 获取最新成绩
        source, records = await _get_player_records_for_user(user_id)
        if not records:
            await refresh_records.finish(
                "❌ 无法获取你的成绩数据！\n"
                f"请确认已完成{SOURCE_LABELS.get(source, '当前')}查分器授权并同意用户协议，且网络连接正常。"
            )
            return
        
        # 读取本地缓存的上一次成绩，用于计算 Rating 增量。
        previous = await db.get_user_records(user_id, source=source)
        previous_rating = previous.get("rating") if isinstance(previous, dict) else None

        # 更新成绩
        await db.update_user_records(user_id, records)
        
        # 记录刷新操作
        await db.log_refresh(user_id, today)
        
        # 获取更新后的信息
        nickname = records.get("nickname", "未知")
        rating = records.get("rating")
        rating_text = f"{rating if rating is not None else 0}"
        if rating is not None and previous_rating is not None:
            delta = rating - previous_rating
            if delta:
                rating_text += f"（{delta:+g}）"
        
        # 发送成功消息
        await refresh_records.send(
            f"✅ 成绩刷新完成！\n"
            f"昵称: {nickname}\n"
            f"Rating: {rating_text}"
        )
        
    except OAuthError as e:
        logger.warning(f"获取用户 {user_id} 的 OAuth 成绩失败: {e.code or 'oauth_error'}")
        await refresh_records.finish(_oauth_error_message(e))
    except Exception as e:
        logger.error(f"刷新用户 {user_id} 的成绩时出错: {e}")
        # 使用 send 而不是 finish，避免 FinishedException
        await refresh_records.send("❌ 刷新成绩失败，请稍后重试！")


# ==================== 用户命令 ====================

join_ranking = on_command("加入排行榜", priority=10, block=True)

@join_ranking.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """加入排行榜"""
    current_group_id = str(event.group_id)
    user_id = str(event.user_id)
    
    # 解析参数：支持QQ号或@用户 + 可选的群号
    arg_text = args.extract_plain_text().strip()
    target_qq = None
    target_group_id = None
    
    # 检查是否有@用户
    if event.message:
        for segment in event.message:
            if segment.type == "at":
                target_qq = str(segment.data.get("qq", ""))
                break
    
    # 解析参数
    if arg_text:
        parts = arg_text.split()
        if target_qq:
            # 有@用户，第一个参数是@用户，后面的是群号
            if len(parts) >= 1:
                target_group_id = parts[0] if parts[0].isdigit() else None
        else:
            # 没有@用户，第一个参数是QQ号，第二个参数是群号（如果有）
            if len(parts) >= 1:
                if parts[0].isdigit():
                    target_qq = parts[0]
                    if len(parts) >= 2 and parts[1].isdigit():
                        target_group_id = parts[1]
    
    # 确定目标QQ号
    if target_qq:
        # 有@用户，使用@的用户
        qq = target_qq
    elif target_qq is None and arg_text:
        # 有文本参数，使用文本参数作为QQ号
        parts = arg_text.split()
        qq = parts[0] if parts and parts[0].isdigit() else user_id
    else:
        # 无参数，使用自己
        qq = user_id
    
    # 确定目标群号
    if target_group_id:
        # 指定了群号
        group_id = target_group_id
        # 检查是否为有效的群号格式
        if not group_id.isdigit():
            await join_ranking.finish("❌ 群号格式错误，请输入正确的群号！")
            return
    else:
        # 未指定群号，默认为当前群
        group_id = current_group_id
    
    # 如果指定了其他QQ号或群号，需要管理员权限
    # 特殊处理：如果指定了群号，则只有超管可以操作
    is_specified_group = group_id != current_group_id
    is_other_user = qq != user_id
    
    if is_other_user or is_specified_group:
        # 检查权限
        has_permission = False
        try:
            # 检查是否为超管
            if await SUPERUSER(bot, event):
                has_permission = True
            else:
                # 对于指定群的操作，仅允许超管
                if is_specified_group:
                    has_permission = False
                else:
                    # 检查是否为群主或群管理员（仅为他人加入当前群的情况）
                    member_info = await bot.get_group_member_info(group_id=int(current_group_id), user_id=int(user_id))
                    role = member_info.get("role", "member")
                    if role in ["owner", "admin"]:
                        has_permission = True
        except Exception as e:
            logger.error(f"权限检查失败: {e}")
            await join_ranking.finish("❌ 权限检查失败，请稍后重试！")
            return
        
        if not has_permission:
            if is_other_user and is_specified_group:
                await join_ranking.finish("❌ 只有超级管理员才能为他人加入指定群的排行榜！")
            elif is_other_user:
                await join_ranking.finish("❌ 只有群主、管理员或超级管理员才能为他人加入排行榜！")
            else:
                await join_ranking.finish("❌ 只有超级管理员才能加入指定群的排行榜！")
            return
    
    # 检查目标群是否启用了排行榜功能
    if not await db.is_group_enabled(group_id):
        if group_id == current_group_id:
            await join_ranking.finish("❌ 当前群未启用排行榜功能！")
        else:
            await join_ranking.finish(f"❌ 群 {group_id} 未启用排行榜功能！")
        return
    
    # 如果指定了其他QQ号且是当前群，检查该用户是否在本群中
    if arg_text and arg_text != user_id and group_id == current_group_id:
        try:
            # 尝试获取群成员信息来验证用户是否在群中
            await bot.get_group_member_info(group_id=int(current_group_id), user_id=int(qq))
        except Exception as e:
            logger.warning(f"检查用户 {qq} 是否在群 {current_group_id} 中失败: {e}")
            await join_ranking.finish(f"❌ 用户 {qq} 不在本群中，无法加入排行榜！")
            return
    
    # 检查用户是否已经加入
    if await db.is_user_in_group(qq, group_id):
        if qq == user_id:
            if group_id == current_group_id:
                await join_ranking.finish("你已经在本群排行榜中了！")
            else:
                await join_ranking.finish(f"你已经在群 {group_id} 的排行榜中了！")
        else:
            if group_id == current_group_id:
                await join_ranking.finish(f"用户 {qq} 已经在本群排行榜中了！")
            else:
                await join_ranking.finish(f"用户 {qq} 已经在群 {group_id} 的排行榜中了！")
        return
    
    # 尝试获取用户数据验证
    try:
        source, records = await _get_player_records_for_user(qq)
    except OAuthConsentRequired:
        try:
            device = await oauth.start_device_authorization(qq)
        except OAuthError as e:
            logger.warning(f"为用户 {qq} 创建 OAuth 授权链接失败: {e.code or 'oauth_error'}")
            await join_ranking.finish(_oauth_error_message(e))
            return
        auth_message = await join_ranking.send(
            MessageSegment.reply(event.message_id)
            + _oauth_binding_message(
                qq,
                device,
                "授权完成后 Bot 会自动继续加入排行榜，请耐心等待。",
            )
        )
        try:
            # 设备码授权成功后继续当前命令，无需用户再次发送“加入排行榜”。
            await oauth.poll_device_authorization(qq, device)
            await _delete_sent_message(bot, auth_message)
            source, records = await _get_player_records_for_user(qq)
        except OAuthError as e:
            logger.warning(f"用户 {qq} 完成 OAuth 授权后获取成绩失败: {e.code or 'oauth_error'}")
            await join_ranking.finish(_oauth_error_message(e))
            return
        except Exception as e:
            logger.error(f"用户 {qq} 完成 OAuth 授权后加入排行榜失败: {e}")
            await join_ranking.finish("❌ 授权成功但获取成绩失败，请稍后重试！")
            return
    except OAuthError as e:
        logger.warning(f"获取用户 {qq} 的 OAuth 成绩失败: {e.code or 'oauth_error'}")
        await join_ranking.finish(_oauth_error_message(e))
        return
    except Exception as e:
        logger.error(f"获取用户 {qq} 的成绩时出错: {e}")
        await join_ranking.finish("❌ 加入排行榜失败，请稍后重试！")
        return
    
    if not records:
        await join_ranking.finish(
            "❌ 无法获取你的成绩数据！\n"
            f"请确认已完成{SOURCE_LABELS.get(source, '当前')}账号授权、同意查分器用户协议，且 QQ 号输入正确。"
        )
        return
    
    # 添加用户到排行榜
    await db.add_user_to_group(qq, group_id)
    await db.update_user_records(qq, records)
    
    nickname = records.get("nickname", "未知")
    rating = records.get("rating", 0)
    
    # 自动刷新该群所有成员的群昵称
    try:
        await update_group_nicknames(bot, group_id)
        logger.info(f"用户 {qq} 加入排行榜后，已自动刷新群 {group_id} 的所有成员昵称")
    except Exception as e:
        logger.warning(f"自动刷新群昵称失败: {e}")
    
    if qq == user_id:
        await join_ranking.finish(
            f"✅ 已成功加入排行榜！\n"
            f"昵称: {nickname}\n"
            f"Rating: {rating}"
        )
    else:
        await join_ranking.finish(
            f"✅ 已成功为用户 {qq} 加入排行榜！\n"
            f"昵称: {nickname}\n"
            f"Rating: {rating}"
        )


leave_ranking = on_command("退出排行榜", priority=10, block=True)

@leave_ranking.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """退出排行榜"""
    current_group_id = str(event.group_id)
    user_id = str(event.user_id)
    
    # 解析参数：支持QQ号或@用户 + 可选的群号
    arg_text = args.extract_plain_text().strip()
    target_qq = None
    target_group_id = None
    
    # 检查是否有@用户
    if event.message:
        for segment in event.message:
            if segment.type == "at":
                target_qq = str(segment.data.get("qq", ""))
                break
    
    # 解析参数
    if arg_text:
        parts = arg_text.split()
        if target_qq:
            # 有@用户，第一个参数是@用户，后面的是群号
            if len(parts) >= 1:
                target_group_id = parts[0] if parts[0].isdigit() else None
        else:
            # 没有@用户，第一个参数是QQ号，第二个参数是群号（如果有）
            if len(parts) >= 1:
                if parts[0].isdigit():
                    target_qq = parts[0]
                    if len(parts) >= 2 and parts[1].isdigit():
                        target_group_id = parts[1]
    
    # 确定目标QQ号
    if not target_qq:
        # 无指定QQ号，使用自己
        qq = user_id
    else:
        qq = target_qq
    
    # 确定目标群号
    if target_group_id:
        # 指定了群号
        group_id = target_group_id
        # 检查是否为有效的群号格式
        if not group_id.isdigit():
            await leave_ranking.finish("❌ 群号格式错误，请输入正确的群号！")
            return
    else:
        # 未指定群号，默认为当前群
        group_id = current_group_id
    
    # 如果指定了其他QQ号或群号，需要管理员权限
    # 特殊处理：如果指定了群号，则只有超管可以操作
    is_specified_group = group_id != current_group_id
    is_other_user = qq != user_id
    
    if is_other_user or is_specified_group:
        # 检查权限
        has_permission = False
        try:
            # 检查是否为超管
            if await SUPERUSER(bot, event):
                has_permission = True
            else:
                # 对于指定群的操作，仅允许超管
                if is_specified_group:
                    has_permission = False
                else:
                    # 检查是否为群主或群管理员（仅为他人退出当前群的情况）
                    member_info = await bot.get_group_member_info(group_id=int(current_group_id), user_id=int(user_id))
                    role = member_info.get("role", "member")
                    if role in ["owner", "admin"]:
                        has_permission = True
        except Exception as e:
            logger.error(f"权限检查失败: {e}")
            await leave_ranking.finish("❌ 权限检查失败，请稍后重试！")
            return
        
        if not has_permission:
            if is_other_user and is_specified_group:
                await leave_ranking.finish("❌ 只有超级管理员才能为他人退出指定群的排行榜！")
            elif is_other_user:
                await leave_ranking.finish("❌ 只有群主、管理员或超级管理员才能为他人退出排行榜！")
            else:
                await leave_ranking.finish("❌ 只有超级管理员才能退出指定群的排行榜！")
            return
    
    # 检查目标群是否启用了排行榜功能
    if not await db.is_group_enabled(group_id):
        if group_id == current_group_id:
            await leave_ranking.finish("❌ 当前群未启用排行榜功能！")
        else:
            await leave_ranking.finish(f"❌ 群 {group_id} 未启用排行榜功能！")
        return
    
    # 检查用户是否在排行榜中
    if not await db.is_user_in_group(qq, group_id):
        if qq == user_id:
            if group_id == current_group_id:
                await leave_ranking.finish("你还未加入本群排行榜！")
            else:
                await leave_ranking.finish(f"你还未加入群 {group_id} 的排行榜！")
        else:
            if group_id == current_group_id:
                await leave_ranking.finish(f"用户 {qq} 还未加入本群排行榜！")
            else:
                await leave_ranking.finish(f"用户 {qq} 还未加入群 {group_id} 的排行榜！")
        return
    
    # 从排行榜中移除用户
    await db.remove_user_from_group(qq, group_id)
    
    if qq == user_id:
        if group_id == current_group_id:
            await leave_ranking.finish("✅ 已退出本群排行榜！")
        else:
            await leave_ranking.finish(f"✅ 已退出群 {group_id} 的排行榜！")
    else:
        if group_id == current_group_id:
            await leave_ranking.finish(f"✅ 已成功为用户 {qq} 退出本群排行榜！")
        else:
            await leave_ranking.finish(f"✅ 已成功为用户 {qq} 退出群 {group_id} 的排行榜！")


query_ranking = on_command("wmrk", priority=10, block=True)
query_reverse_ranking = on_command("逆wmrk", priority=10, block=True)
query_dx_ranking = on_command("dxrk", priority=10, block=True)
query_song_info = on_command("wmbm", priority=10, block=True)
query_rating_ranking = on_command("wmrt", priority=10, block=True)

add_alias_command = on_command(
    "wmbm+",
    priority=10,
    block=True,
    permission=SUPERUSER | GROUP_ADMIN | GROUP_OWNER,
)

remove_alias_command = on_command(
    "wmbm-",
    priority=10,
    block=True,
    permission=SUPERUSER | GROUP_ADMIN | GROUP_OWNER,
)

# wmrt功能开关命令，仅允许群主、管理员和超管操作
toggle_wmrt = on_command("开启wmrt", aliases={"关闭wmrt"}, priority=10, block=True, 
                        permission=SUPERUSER | GROUP_ADMIN | GROUP_OWNER)

_RANKING_PAGE_SIZE = 20


def _extract_page_number(query: str) -> Tuple[str, Optional[int]]:
    """剥离排行榜查询末尾的页码。

    页码必须与歌名/难度以空格分隔的纯数字（支持全角），返回 (剩余查询, 页码)；
    末尾不是有效页码时原样返回 (原查询, None)。
    """
    parts = query.rsplit(None, 1)
    if len(parts) != 2:
        return query, None
    base, token = parts
    token = _normalize_command_token(token)
    if not token.isdigit():
        return query, None
    page = int(token)
    base = base.strip()
    if page < 1 or not base:
        return query, None
    return base, page


def _sort_ranking_data(
    ranking_data: List[dict],
    *,
    sort_by: str = "achievements",
    ascending: bool = False,
    page: int = 1,
    page_size: int = _RANKING_PAGE_SIZE,
) -> Tuple[List[dict], int, int]:
    """排序、分页并写入图片里显示的名次，返回 (当前页行, 实际页码, 总页数)。

    ``ascending`` 供逆wmrk 使用：第一页取成绩垫底的若干名，名次同样倒序，垫底的
    人名次等于参与人数，自上而下依次递减（43、42、41……）。页码超出范围时
    回落到最后一页。
    """
    def _numeric_value(value) -> float:
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    if sort_by == "dxScore":
        ranking_data.sort(
            key=lambda item: _numeric_value(item.get("dxScore")), reverse=True
        )
    else:
        ranking_data.sort(
            key=lambda item: _numeric_value(item.get("achievements")),
            reverse=not ascending,
        )

    # 名次取自参与统计的全量玩家，再按页截取
    total_players = len(ranking_data)
    total_pages = max(1, (total_players + page_size - 1) // page_size)
    page = min(max(page, 1), total_pages)
    start = (page - 1) * page_size
    page_data = ranking_data[start:start + page_size]

    rows = []
    for index, item in enumerate(page_data):
        row = dict(item)
        row["display_rank"] = (
            total_players - (start + index) if ascending else start + index + 1
        )
        rows.append(row)
    return rows, page, total_pages


async def _handle_song_ranking(
    matcher,
    bot: Bot,
    event: GroupMessageEvent,
    args: Message,
    *,
    sort_by: str = "achievements",
    ascending: bool = False,
):
    """执行歌曲排行榜查询，供 wmrk、逆wmrk 和 dxrk 共用。"""
    group_id = str(event.group_id)
    
    if not await db.is_group_enabled(group_id):
        return
    
    query = args.extract_plain_text().strip()
    if not query:
        await matcher.finish(
            "请输入歌曲名称、别名或 ID！\n"
            "例如: wmrk 群青\n"
            "可选难度: wmrk 群青 紫\n"
            "翻页: wmrk 群青 2（末尾加页码，每页 20 人）\n"
            "谱面标签: wmrk dx 群青 / wmrk dx群青 / wmrk 群青 标准（空格可省略）\n"
            "宴谱: wmrk 宴 原歌名/别名（标签前后均可，空格可省略，如 宴太空哈利 / 太空哈利宴 / 玉gdp）"
        )
        return

    # 剥离末尾页码；若去掉页码后搜不到歌曲，则把数字当作歌名一部分重试，
    # 兼容以数字结尾的歌名（页码必须与歌名/难度以空格分隔）。
    page = 1
    page_query, page_number = _extract_page_number(query)
    try:
        if page_number is not None:
            song, target_difficulty, search_hint = await _resolve_ranking_query(
                page_query
            )
            if song is None and search_hint is None:
                song, target_difficulty, search_hint = await _resolve_ranking_query(
                    query
                )
            else:
                page = page_number
        else:
            song, target_difficulty, search_hint = await _resolve_ranking_query(query)
    except Exception as e:
        logger.error(f"查找歌曲时出错: {e}")
        await matcher.finish("❌ 查询失败，请稍后重试！")
        return
    
    if search_hint:
        await matcher.finish(f"❌ {search_hint}")
        return
    if not song:
        await matcher.finish("❌ 未找到歌曲")
        return
    
    song_id = int(song["id"])  # 确保转换为整数
    song_title = song["title"]
    
    # 获取群内用户的该歌曲成绩
    users = await db.get_group_users(group_id)
    if not users:
        await matcher.finish("本群暂无用户加入排行榜！")
        return
    
    # 收集成绩数据
    ranking_data = []
    for qq in users:
        current_source = await db.get_user_data_source(qq)
        records = await db.get_user_records(qq, current_source)
        if not records or "records" not in records:
            continue
        
        # 查找该歌曲的成绩
        for record in records["records"]:
            try:
                record_song_id = int(record.get("song_id"))
            except (TypeError, ValueError):
                continue
            if record_song_id == song_id:
                try:
                    level_index = int(record.get("level_index", 0))
                except (TypeError, ValueError):
                    level_index = 0
                # 获取群内昵称
                group_nickname = await get_group_nickname(bot, qq, group_id)
                ranking_data.append({
                    "qq": qq,
                    "nickname": group_nickname,  # 使用群内昵称
                    "achievements": record.get("achievements", 0),
                    "dxScore": record.get("dxScore", record.get("dx_score", 0)),
                    "fc": record.get("fc", ""),
                    "fs": record.get("fs", ""),
                    "level_label": record.get("level_label", ""),
                    "level_index": level_index,
                    "ds": record.get("ds", 0),
                    "rate": record.get("rate", ""),
                })
    
    if not ranking_data:
        await matcher.finish(f"本群暂无人游玩过《{song_title}》！")
        return
    
    # 如果指定了难度，只显示该难度的成绩
    if target_difficulty is not None:
        ranking_data = [r for r in ranking_data if r["level_index"] == target_difficulty]
        if not ranking_data:
            difficulty_name = _RANKING_DIFFICULTY_NAMES.get(
                target_difficulty, str(target_difficulty)
            )
            await matcher.finish(
                f"本群暂无人游玩过《{song_title}》的 {difficulty_name} 难度！"
            )
            return
    else:
        # 默认：只显示最高难度的成绩
        max_difficulty = max(r["level_index"] for r in ranking_data)
        ranking_data = [r for r in ranking_data if r["level_index"] == max_difficulty]
    
    # 排序、按页截取并决定图片里的显示顺序
    ranking_data, page, total_pages = _sort_ranking_data(
        ranking_data, sort_by=sort_by, ascending=ascending, page=page
    )

    # 生成排行榜图片
    try:
        image_bytes = await render_ranking_image(
            song, ranking_data, api, page=page, total_pages=total_pages
        )
    except Exception as e:
        logger.error(f"生成排行榜图片时出错: {e}")
        await matcher.finish("❌ 生成图片失败，请稍后重试！")
        return
    
    msg = MessageSegment.image(image_bytes)
    await matcher.finish(msg)


@query_ranking.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """查询歌曲排行榜。"""
    await _handle_song_ranking(query_ranking, bot, event, args)


@query_reverse_ranking.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """按成绩从低到高查询歌曲排行榜。"""
    await _handle_song_ranking(
        query_reverse_ranking, bot, event, args, ascending=True
    )


@query_dx_ranking.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """按 DX 分从高到低查询歌曲排行榜。"""
    await _handle_song_ranking(
        query_dx_ranking, bot, event, args, sort_by="dxScore"
    )


@query_song_info.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """查询歌曲信息（名称、ID、别名）"""
    query = args.extract_plain_text().strip()
    if not query:
        await query_song_info.finish("请输入歌曲名称、别名或 ID！\n例如: wmbm 群青")
        return
    
    # 获取歌曲信息
    try:
        song, search_hint = await _resolve_song_query(query)
    except Exception as e:
        logger.error(f"查找歌曲时出错: {e}")
        await query_song_info.finish("❌ 查询失败，请稍后重试！")
        return
    
    if search_hint:
        await query_song_info.finish(f"❌ {search_hint}")
        return
    if not song:
        await query_song_info.finish("❌ 未找到歌曲，请检查歌曲名称或尝试其他关键词")
        return
    
    song_id = int(song["id"])
    song_title = song["title"]
    
    # 查找该歌曲的所有别名
    aliases = []
    for alias_item in api.alias_data:
        if "SongID" in alias_item and alias_item["SongID"] == song_id:
            if "Alias" in alias_item and isinstance(alias_item["Alias"], list):
                aliases.extend(alias_item["Alias"])
    
    # 去重并排序
    aliases = sorted(list(set(aliases)))
    
    # 构建返回消息
    result = f"🎵 歌曲信息\n"
    result += f"📝 名称: {song_title}\n"
    result += f"🆔 ID: {song_id}\n"
    result += f"📊 类型: {get_song_type_display(song)}\n"
    
    if aliases:
        result += f"🏷️ 别名 ({len(aliases)}个):\n"
        # 每个别名单独一行
        for alias in aliases:
            result += f"{alias}\n"
    else:
        result += "🏷️ 别名: 暂无别名\n"
    
    await query_song_info.finish(result)


@add_alias_command.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """为歌曲新增自定义别名"""
    group_id = str(event.group_id)

    if not await db.is_group_enabled(group_id):
        return

    arg_text = args.extract_plain_text().strip()
    if not arg_text:
        await add_alias_command.finish("请提供歌曲关键词和要添加的别名。\n格式：wmbm+ 歌曲关键词 新别名")
        return

    if not api.alias_data:
        await api.load_alias_data()
        await refresh_custom_alias_cache()

    parts = arg_text.rsplit(maxsplit=1)
    if len(parts) < 2:
        await add_alias_command.finish("格式错误！请使用：wmbm+ 歌曲关键词 新别名")
        return

    song_query = parts[0].strip()
    new_alias = parts[1].strip()

    if not song_query or not new_alias:
        await add_alias_command.finish("歌曲关键词和新别名均不能为空。")
        return

    if len(new_alias) > 40:
        await add_alias_command.finish("别名过长，请控制在40个字符以内。")
        return

    try:
        song, search_hint = await _resolve_song_query(song_query)
    except Exception as e:
        logger.error(f"查找歌曲时出错: {e}")
        await add_alias_command.finish("❌ 查询失败，请稍后重试！")
        return

    if search_hint:
        await add_alias_command.finish(f"❌ {search_hint}")
        return
    if not song:
        await add_alias_command.finish("❌ 未找到对应歌曲，请检查输入。")
        return

    song_id = int(song["id"])
    song_title = song.get("title", "未知")

    if _equals_ignore_case(song_title, new_alias):
        await add_alias_command.finish("别名不能与歌曲原名完全相同。")
        return

    existing_song_id = api.find_song_id_by_alias(new_alias)
    if existing_song_id:
        if existing_song_id == song_id:
            await add_alias_command.finish("该别名已存在于当前歌曲中，无需重复添加。")
        else:
            await add_alias_command.finish("该别名已被其他歌曲使用，无法重复添加。")
        return

    success = await db.add_custom_alias(song_id, new_alias)
    if not success:
        await add_alias_command.finish("添加别名失败，可能已存在同名别名。")
        return

    api.add_custom_alias(song_id, new_alias)

    custom_aliases = await db.get_custom_aliases(song_id)
    custom_display = "、".join(custom_aliases) if custom_aliases else "无"

    msg = (
        "✅ 别名添加成功！\n"
        f"歌曲: {song_title}\n"
        f"新增别名: {new_alias}\n"
        f"当前自定义别名: {custom_display}"
    )
    await add_alias_command.finish(msg)


@remove_alias_command.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """移除歌曲的自定义别名"""
    group_id = str(event.group_id)

    if not await db.is_group_enabled(group_id):
        return

    arg_text = args.extract_plain_text().strip()
    if not arg_text:
        await remove_alias_command.finish("请提供歌曲关键词和要删除的别名。\n格式：wmbm- 歌曲关键词 目标别名")
        return

    if not api.alias_data:
        await api.load_alias_data()
        await refresh_custom_alias_cache()

    parts = arg_text.rsplit(maxsplit=1)
    if len(parts) < 2:
        await remove_alias_command.finish("格式错误！请使用：wmbm- 歌曲关键词 目标别名")
        return

    song_query = parts[0].strip()
    target_alias = parts[1].strip()

    if not song_query or not target_alias:
        await remove_alias_command.finish("歌曲关键词和目标别名均不能为空。")
        return

    try:
        song, search_hint = await _resolve_song_query(song_query)
    except Exception as e:
        logger.error(f"查找歌曲时出错: {e}")
        await remove_alias_command.finish("❌ 查询失败，请稍后重试！")
        return

    if search_hint:
        await remove_alias_command.finish(f"❌ {search_hint}")
        return
    if not song:
        await remove_alias_command.finish("❌ 未找到对应歌曲，请检查输入。")
        return

    song_id = int(song["id"])
    song_title = song.get("title", "未知")

    custom_aliases = await db.get_custom_aliases(song_id)
    if not custom_aliases:
        await remove_alias_command.finish("该歌曲暂无自定义别名。")
        return

    if not any(_equals_ignore_case(alias, target_alias) for alias in custom_aliases):
        await remove_alias_command.finish("未找到要移除的自定义别名。")
        return

    success = await db.remove_custom_alias(song_id, target_alias)
    if not success:
        await remove_alias_command.finish("移除别名失败，请稍后再试。")
        return

    api.remove_custom_alias(song_id, target_alias)

    remaining_aliases = await db.get_custom_aliases(song_id)
    remaining_display = "、".join(remaining_aliases) if remaining_aliases else "无"

    msg = (
        "✅ 别名已移除！\n"
        f"歌曲: {song_title}\n"
        f"已移除别名: {target_alias}\n"
        f"当前自定义别名: {remaining_display}"
    )
    await remove_alias_command.finish(msg)


@toggle_wmrt.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """切换wmrt功能开关"""
    group_id = str(event.group_id)
    command = event.get_message().extract_plain_text().strip()
    
    
    # 根据命令切换wmrt功能开关
    if command == "开启wmrt":
        await db.enable_wmrt(group_id)
        await toggle_wmrt.finish("✅ 已开启本群的Rating排行榜功能！")
    elif command == "关闭wmrt":
        await db.disable_wmrt(group_id)
        await toggle_wmrt.finish("✅ 已关闭本群的Rating排行榜功能！")


@query_rating_ranking.handle()
async def _(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    """查询群内 Rating 排行榜"""
    group_id = str(event.group_id)
    


    
    # 解析分段参数
    arg_text = args.extract_plain_text().strip()
    rating_segment = None
    min_rating = 0
    max_rating = 999999
    segment_display = "全部"
    
    if arg_text:
        # 尝试解析分段参数（例如：wmrt5 表示 15000+ 分段）
        try:
            segment = int(arg_text)
            if 0 <= segment <= 7:
                rating_segment = segment
                if segment == 0:
                    min_rating = 10000
                    max_rating = 10999
                    segment_display = "10000~10999"
                else:
                    min_rating = segment * 1000 + 10000  # 1->11000, 2->12000, ..., 7->17000
                    max_rating = min_rating + 999  # 例如 15000-15999
                    segment_display = f"{min_rating}~{max_rating}"
            else:
                await query_rating_ranking.finish(
                    "❌ 分段参数错误！\n"
                    "请使用 0-7 的数字，例如：\n"
                    "• wmrt0 - 查询 10000-10999 分段\n"
                    "• wmrt5 - 查询 15000-15999 分段\n"
                    "• wmrt7 - 查询 17000-17999 分段\n"
                    "• wmrt - 查询全部玩家"
                )
                return
        except ValueError:
            await query_rating_ranking.finish(
                "❌ 参数格式错误！\n"
                "请使用数字参数，例如：\n"
                "• wmrt0 - 查询 10000-10999 分段\n"
                "• wmrt5 - 查询 15000-15999 分段\n"
                "• wmrt - 查询全部玩家"
            )
            return
    
    # 获取群内用户
    users = await db.get_group_users(group_id)
    if not users:
        await query_rating_ranking.finish("本群暂无用户加入排行榜！")
        return
    
    # 收集用户 Rating 数据
    rating_data = []
    for qq in users:
        source = await db.get_user_data_source(qq)
        records = await db.get_user_records(qq, source)
        if not records:
            continue
        
        rating = records.get("rating", 0)
        nickname = records.get("nickname", "未知")
        
        # 如果指定了分段，只统计该分段的玩家
        if rating_segment is not None:
            if not (min_rating <= rating <= max_rating):
                continue
        
        # 获取群内昵称
        group_nickname = await get_group_nickname(bot, qq, group_id)
        
        rating_data.append({
            "qq": qq,
            "nickname": group_nickname,
            "maimai_nickname": nickname,
            "rating": rating
        })
    
    if not rating_data:
        if rating_segment is not None:
            await query_rating_ranking.finish(f"本群 {segment_display} 分段暂无玩家！")
        else:
            await query_rating_ranking.finish("本群暂无用户有成绩记录！")
        return
    
    # 按 rating 降序排序
    rating_data.sort(key=lambda x: x["rating"], reverse=True)
    
    # 取前十名
    top_10 = rating_data[:10]
    
    # 构建返回消息
    if rating_segment is not None:
        result = f"🏆 本群 Rating 排行榜 W{rating_segment} TOP {len(top_10)}\n"
    else:
        result = f"🏆 本群 Rating 排行榜 TOP {len(top_10)}\n"
    
    result += "=" * 30 + "\n"
    
    for i, data in enumerate(top_10, 1):
        # 排名图标
        if i == 1:
            rank_icon = "🥇"
        elif i == 2:
            rank_icon = "🥈"
        elif i == 3:
            rank_icon = "🥉"
        else:
            rank_icon = f"{i}."
        
        nickname = data["nickname"]
        rating = data["rating"]
        
        # 昵称长度限制：超过12字添加省略号
        if len(nickname) > 12:
            nickname = nickname[:12] + "..."
        
        result += f"{rank_icon} {nickname}\n"
        result += f"   Rating: {rating}\n"
    
    result += "=" * 30
    
    # 如果该分段有更多玩家，显示总人数
    if len(rating_data) > 10:
        result += f"\n该分段共 {len(rating_data)} 人"
    
    await query_rating_ranking.finish(result)


# ==================== 定时任务 ====================

# ==================== 超管命令 ====================

clean_database = on_command(
    "清理数据库",
    permission=SUPERUSER,
    priority=5,
    block=True,
)

@clean_database.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """清理已退出群组的数据（仅超管可用）"""
    # 发送清理消息
    try:
        await clean_database.send("正在清理已退出群组的数据，请稍候...")
    except Exception as e:
        logger.error(f"发送清理消息时出错: {e}")
        # 如果发送消息失败，直接返回而不继续执行
        return
    
    try:
        # 获取当前机器人加入的所有群组
        groups = await bot.get_group_list()
        current_group_ids = [str(group["group_id"]) for group in groups]
        
        # 清理数据库中已退出的群组数据
        cleaned_count = await db.clean_left_groups(current_group_ids)
        
        if cleaned_count > 0:
            await clean_database.finish(f"✅ 清理完成！共清理了 {cleaned_count} 个已退出群组的数据。")
        else:
            await clean_database.finish("✅ 数据库清理完成！没有发现已退出群组。")
    except FinishedException:
        # 如果是FinishedException异常，说明已经调用了finish()，直接返回
        return
    except Exception as e:
        logger.error(f"清理数据库时出错: {e}", exc_info=True)
        try:
            await clean_database.finish("❌ 清理数据库时发生错误，请查看日志！")
        except FinishedException:
            # 如果是FinishedException异常，说明已经调用了finish()，直接返回
            return
        except Exception as send_error:
            # 如果发送错误消息也失败，至少记录日志
            logger.error(f"发送错误消息时也出错: {send_error}", exc_info=True)
        return


# ==================== 帮助命令 ====================

help_cmd = on_command("wmrk帮助", priority=8, block=True)
help_admin_cmd = on_command("wmrk管理帮助", priority=8, block=True)


@help_cmd.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """显示普通用户帮助"""
    img_data = await get_help_image(is_admin=False, api=api)
    if img_data:
        await help_cmd.finish(MessageSegment.image(img_data))
    else:
        await help_cmd.finish("❌ 帮助图片未生成，请联系管理员")


@help_admin_cmd.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    """显示管理帮助"""
    img_data = await get_help_image(is_admin=True, api=api)
    if img_data:
        await help_admin_cmd.finish(MessageSegment.image(img_data))
    else:
        await help_admin_cmd.finish("❌ 帮助图片未生成，请联系管理员")


# ==================== 定时任务 ====================

@scheduler.scheduled_job("cron", hour=0, minute=15, id="maimai_auto_update_records")
async def auto_update_records():
    """每天0点15分自动更新所有用户的成绩"""
    logger.info("开始自动更新舞萌排行榜数据...")
    
    all_users = await db.get_all_users()
    success_count = 0
    fail_count = 0
    today = datetime.now().strftime("%Y-%m-%d")
    
    for qq in all_users:
        # 如果当日已有手动刷新记录，则跳过自动更新
        if await db.get_daily_refresh_count(qq, today) > 0:
            logger.info(f"用户 {qq} 当日已有手动刷新记录，跳过自动更新")
            continue
        try:
            source, records = await _get_player_records_for_user(qq)
            if records:
                await db.update_user_records(qq, records)
                success_count += 1
            else:
                fail_count += 1
        except OAuthError as e:
            fail_count += 1
            logger.warning(f"自动更新用户 {qq} 的 OAuth 成绩失败: {e.code or 'oauth_error'}")
        except Exception as e:
            fail_count += 1
            logger.error(f"自动更新用户 {qq} 的成绩时出错: {e}")
    
    logger.info(f"自动更新成绩完成！成功: {success_count} 人，失败: {fail_count} 人")


@scheduler.scheduled_job("cron", hour=0, minute=5, id="maimai_auto_update_alias")
async def auto_update_alias():
    """每天0点05分自动更新别名数据"""
    logger.info("开始自动更新别名数据...")
    
    try:
        await api.load_alias_data_force()
        await refresh_custom_alias_cache()
        logger.info("别名数据自动更新完成！")
    except Exception as e:
        logger.error(f"自动更新别名数据时出错: {e}")


@scheduler.scheduled_job("cron", hour=0, minute=10, id="maimai_auto_update_nicknames")
async def auto_update_nicknames():
    """每天0点10分自动更新所有启用群的昵称"""
    logger.info("开始自动更新群昵称...")
    
    try:
        # 获取所有连接的 bot
        bots = get_bots()
        if not bots:
            logger.warning("没有连接的 bot，跳过昵称更新")
            return
        
        # 获取所有启用的群
        enabled_groups = await db.get_all_enabled_groups()
        if not enabled_groups:
            logger.info("没有启用的群，跳过昵称更新")
            return
        
        logger.info(f"开始更新 {len(enabled_groups)} 个群的用户昵称")
        success_count = 0
        fail_count = 0
        
        # 遍历所有 bot（通常只有一个）
        for bot_id, bot in bots.items():
            for group_id in enabled_groups:
                try:
                    await update_group_nicknames(bot, group_id)
                    success_count += 1
                except Exception as e:
                    fail_count += 1
                    logger.warning(f"更新群 {group_id} 昵称失败: {e}")
        
        logger.info(f"自动更新群昵称完成！成功: {success_count} 个群，失败: {fail_count} 个群")
    except Exception as e:
        logger.error(f"自动更新群昵称时出错: {e}")


@scheduler.scheduled_job("cron", hour=0, minute=0, id="maimai_auto_update_music_data")
async def auto_update_music_data():
    """每天0点自动更新歌曲数据"""
    logger.info("开始自动更新歌曲数据...")
    
    try:
        await api.load_music_data()
        if api.music_data:
            song_count = len(api.music_data)
            logger.info(f"歌曲数据自动更新完成！共加载 {song_count} 首歌曲")
        else:
            logger.warning("歌曲数据自动更新失败，未加载到任何歌曲数据！")
    except Exception as e:
        logger.error(f"自动更新歌曲数据时出错: {e}")


# ==================== 启动和关闭事件 ====================

@driver.on_startup
async def _():
    """插件启动时的初始化"""
    logger.info("舞萌排行榜插件已加载")
    # 异步初始化数据库和缓存
    await db.init()
    await api.init()
    # 预加载歌曲数据和别名数据
    await api.load_music_data()
    await api.load_alias_data()
    await refresh_custom_alias_cache()
    logger.info("歌曲数据和别名数据加载完成")
    
    # 预渲染帮助图片
    await pre_render_help_images(api=api)

    if not oauth.is_configured:
        logger.warning(
            "未配置水鱼 OAuth 应用，完整成绩查询不可用；"
            "请设置 MAIMAI_OAUTH_CLIENT_ID 和 MAIMAI_OAUTH_CLIENT_SECRET"
        )
    if not lxns_oauth.is_configured:
        logger.warning(
            "未配置落雪 OAuth 应用，落雪成绩查询不可用；"
            "请设置 MAIMAI_LXNS_OAUTH_CLIENT_ID、"
            "MAIMAI_LXNS_OAUTH_CLIENT_SECRET 和 MAIMAI_LXNS_OAUTH_REDIRECT_URI"
        )


@driver.on_shutdown
async def _shutdown():
    """插件关闭时释放 HTTP 客户端。"""
    await api.close()
    await oauth.close()
    await lxns_oauth.close()


@driver.on_bot_connect
async def _(bot: Bot):
    """Bot连接成功后的初始化"""
    logger.info("Bot已连接，开始初始化用户昵称缓存")
    
    try:
        enabled_groups = await db.get_all_enabled_groups()
        if not enabled_groups:
            logger.info("没有启用的群，跳过昵称缓存初始化")
            return
        
        logger.info(f"开始初始化 {len(enabled_groups)} 个群的用户昵称缓存")
        
        for group_id in enabled_groups:
            try:
                await update_group_nicknames(bot, group_id)
            except Exception as e:
                logger.warning(f"更新群 {group_id} 昵称失败: {e}")
                continue  # 继续处理其他群
        
        logger.info("用户昵称缓存初始化完成")
    except Exception as e:
        logger.warning(f"初始化用户昵称缓存失败: {e}")


@driver.on_shutdown
async def _():
    """插件关闭时的清理"""
    logger.info("舞萌排行榜插件已卸载")
