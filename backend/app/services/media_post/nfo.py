"""整理后处理链：给 STRM 输出目录补写 NFO（Emby / Jellyfin 兼容）。

设计约束：
- **只写本地 STRM 输出目录**（dl302 设置的 `StrmRootDir`，默认 `/strm`）。网盘适配器没有
  「上传文本文件」原语，所以这里不尝试往网盘写任何东西。
- 位置按整理计划项推导：电影 → `<相对目录>/movie.nfo`；剧集 → `<相对目录>/tvshow.nfo`
  以及每集 `<文件名去扩展名>.nfo`。
- 元数据一律走 `get_tmdb_detail_cached`；取不到就跳过该条目并记日志，不猜。
- 幂等：文件内容与目标内容逐字节相同就不重写；目录不存在就 mkdir -p。
- 任何 IO 异常只记日志不抛，返回的统计里计入 `failed`。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
from typing import Any, Iterable
from xml.sax.saxutils import escape

import requests
from requests.adapters import HTTPAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session
from urllib3.util.retry import Retry

from app.core.media_permissions import write_media_bytes
from app.models.monitor_organize_run import MonitorOrganizePlanItem
from app.services.dl302_strm import truncate_component_utf8
from app.services.media_post.strm import DEFAULT_STRM_ROOT_DIR, load_strm_config_snapshot
from app.services.tmdb_cache import get_tmdb_detail_cached

logger = logging.getLogger(__name__)

# 这些状态/动作的计划项还没真正落盘，不写 NFO
_SKIP_STATUSES = {"failed", "skipped", "needs_confirm"}
_SKIP_ACTIONS = {"skip", "none"}

_XML_HEADER = '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
_GENRE_LIMIT = 6
_ACTOR_LIMIT = 15
_TMDB_IMG_BASE = "https://image.tmdb.org/t/p"


# ---------------------------------------------------------------- 小工具


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError) as exc:
        logger.debug("nfo _as_int parse skipped value=%r: %s", value, exc)
        return None


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        logger.debug("nfo _as_float parse skipped value=%r: %s", value, exc)
        return None
    return number if number > 0 else None


def _pick_year(*values: Any) -> int | None:
    for value in values:
        text = str(value or "").strip()
        if len(text) >= 4 and text[:4].isdigit():
            return int(text[:4])
        number = _as_int(text)
        if number and 1900 <= number <= 2200:
            return number
    return None


def _xml_text(value: Any) -> str:
    return escape(str(value), {'"': "&quot;"})


def _line(tag: str, value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    return f"  <{tag}>{_xml_text(text)}</{tag}>"


def _document(root_tag: str, lines: Iterable[str | None]) -> bytes:
    body = [line for line in lines if line]
    return (_XML_HEADER + f"<{root_tag}>\n" + "\n".join(body) + f"\n</{root_tag}>\n").encode("utf-8")


def _genres(details: dict[str, Any]) -> list[str]:
    raw = details.get("genres") if isinstance(details.get("genres"), list) else []
    names: list[str] = []
    for item in raw:
        name = str(item.get("name") if isinstance(item, dict) else item or "").strip()
        if name and name not in names:
            names.append(name)
    return names[:_GENRE_LIMIT]


def _episode_details(details: dict[str, Any], season: int | None, episode: int | None) -> dict[str, Any] | None:
    seasons = details.get("seasons_full") if isinstance(details.get("seasons_full"), list) else []
    for season_row in seasons:
        if not isinstance(season_row, dict):
            continue
        if season is not None and _as_int(season_row.get("season_number")) != season:
            continue
        episodes = season_row.get("episodes") if isinstance(season_row.get("episodes"), list) else []
        for episode_row in episodes:
            if not isinstance(episode_row, dict):
                continue
            if episode is not None and _as_int(episode_row.get("episode_number")) != episode:
                continue
            return episode_row
    return None


def _tmdb_image_url(path: Any, size: str = "w500") -> str | None:
    text = str(path or "").strip()
    if not text:
        return None
    if text.startswith("http://") or text.startswith("https://"):
        return text
    return f"{_TMDB_IMG_BASE}/{size}/{text.lstrip('/')}"


def _actor_blocks(cast: Any, *, limit: int = _ACTOR_LIMIT) -> list[str]:
    if not isinstance(cast, list):
        return []
    blocks: list[str] = []
    for row in cast[:limit]:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("original_name") or "").strip()
        if not name:
            continue
        role = str(row.get("character") or row.get("role") or "").strip()
        thumb = _tmdb_image_url(row.get("profile_path"), size="w185")
        inner = [f"    <name>{_xml_text(name)}</name>"]
        if role:
            inner.append(f"    <role>{_xml_text(role)}</role>")
        if thumb:
            inner.append(f"    <thumb>{_xml_text(thumb)}</thumb>")
        blocks.append("  <actor>\n" + "\n".join(inner) + "\n  </actor>")
    return blocks


def _directors(details: dict[str, Any]) -> list[str]:
    credits = details.get("credits") if isinstance(details.get("credits"), dict) else {}
    crew = credits.get("crew") if isinstance(credits.get("crew"), list) else []
    names: list[str] = []
    for row in crew:
        if not isinstance(row, dict):
            continue
        if str(row.get("job") or "").strip().lower() == "director":
            name = str(row.get("name") or "").strip()
            if name and name not in names:
                names.append(name)
    return names[:5]


def _studios(details: dict[str, Any]) -> list[str]:
    raw = details.get("production_companies") or details.get("networks") or []
    if not isinstance(raw, list):
        return []
    names: list[str] = []
    for row in raw[:4]:
        if isinstance(row, dict):
            name = str(row.get("name") or "").strip()
            if name and name not in names:
                names.append(name)
    return names


def _artwork_lines(details: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    poster = _tmdb_image_url(details.get("poster_path"), size="w500")
    backdrop = _tmdb_image_url(details.get("backdrop_path"), size="w780")
    if poster:
        lines.append(f'  <thumb aspect="poster">{_xml_text(poster)}</thumb>')
    if backdrop:
        lines.append(f"  <fanart>\n    <thumb>{_xml_text(backdrop)}</thumb>\n  </fanart>")
    return lines


def _cast_of(details: dict[str, Any]) -> list[Any]:
    credits = details.get("credits") if isinstance(details.get("credits"), dict) else {}
    cast = credits.get("cast")
    return cast if isinstance(cast, list) else []


# ---------------------------------------------------------------- NFO 内容


def render_movie_nfo(item: Any, details: dict[str, Any]) -> bytes:
    title = details.get("title") or getattr(item, "title", None)
    year = _pick_year(details.get("release_date"), getattr(item, "year", None))
    genres = _genres(details)
    lines: list[str | None] = [
        _line("title", title),
        _line("originaltitle", details.get("original_title")),
        _line("year", year),
        _line("premiered", details.get("release_date")),
        _line("tagline", details.get("tagline")),
        _line("plot", details.get("overview")),
        *[_line("genre", name) for name in genres],
        *[_line("studio", name) for name in _studios(details)],
        *[_line("director", name) for name in _directors(details)],
        _line("tmdbid", getattr(item, "tmdb_id", None) or details.get("id")),
        _line("rating", _as_float(details.get("vote_average"))),
        _line("runtime", _as_int(details.get("runtime"))),
        *_artwork_lines(details),
        *_actor_blocks(_cast_of(details)),
    ]
    # uniqueid 需要带属性，单独覆盖一次（_line 只产出裸标签）
    tmdb_value = getattr(item, "tmdb_id", None) or details.get("id")
    lines = [line for line in lines if line]
    lines = _replace_uniqueid(lines, tmdb_value)
    return _document("movie", lines)


def _replace_uniqueid(lines: list[str], tmdb_value: Any) -> list[str]:
    text = str(tmdb_value).strip() if tmdb_value is not None else ""
    if not text:
        return lines
    result = [line for line in lines if not line.lstrip().startswith("<uniqueid")]
    # 插到 year 之后（如果有），否则放最前面
    insert_at = 0
    for index, line in enumerate(result):
        if line.lstrip().startswith("<year"):
            insert_at = index + 1
            break
    result.insert(insert_at, f'  <uniqueid type="tmdb" default="true">{_xml_text(text)}</uniqueid>')
    return result


def render_tvshow_nfo(item: Any, details: dict[str, Any]) -> bytes:
    title = details.get("name") or getattr(item, "title", None)
    year = _pick_year(details.get("first_air_date"), getattr(item, "year", None))
    lines: list[str | None] = [
        _line("title", title),
        _line("originaltitle", details.get("original_name")),
        _line("year", year),
        _line("premiered", details.get("first_air_date")),
        _line("status", details.get("status")),
        _line("tagline", details.get("tagline")),
        _line("plot", details.get("overview")),
        *[_line("genre", name) for name in _genres(details)],
        *[_line("studio", name) for name in _studios(details)],
        _line("rating", _as_float(details.get("vote_average"))),
        *_artwork_lines(details),
        *_actor_blocks(_cast_of(details)),
    ]
    cleaned = _replace_uniqueid([line for line in lines if line], getattr(item, "tmdb_id", None) or details.get("id"))
    cleaned.append(_line("tmdbid", getattr(item, "tmdb_id", None) or details.get("id")) or "")
    return _document("tvshow", [line for line in cleaned if line])


def _resolve_variety_nfo_meta(item: Any, *, episode: int | None) -> dict[str, Any]:
    """从计划项/STRM 项的文件名提取综艺期号、分段与版本词，用于真实期号查 TMDB 与差异化标题。"""
    from app.services.monitor_organize.identify import parse_variety_tags

    candidates = [
        str(getattr(item, "target_name", "") or "").strip(),
        str(getattr(item, "file_name", "") or "").strip(),
        str(getattr(item, "origin_name", "") or "").strip(),
    ]
    merged = {"period_no": None, "date_period": None, "part": "", "version_tag": "", "is_variety_tagged": False}
    for name in candidates:
        if not name:
            continue
        parsed = parse_variety_tags(name)
        if merged["period_no"] is None and parsed["period_no"] is not None:
            merged["period_no"] = parsed["period_no"]
        if merged["date_period"] is None and parsed["date_period"] is not None:
            merged["date_period"] = parsed["date_period"]
        if not merged["part"] and parsed["part"]:
            merged["part"] = parsed["part"]
        if not merged["version_tag"] and parsed["version_tag"]:
            merged["version_tag"] = parsed["version_tag"]
        if parsed["is_variety_tagged"]:
            merged["is_variety_tagged"] = True

    period_no = merged["period_no"]
    if period_no is None and episode is not None and 100 <= episode < 10000 and (merged["part"] or merged["version_tag"]):
        period_no = episode // 100
        merged["period_no"] = period_no

    if isinstance(period_no, int) and period_no > 0:
        tmdb_ep = period_no
    else:
        tmdb_ep = episode
    merged["tmdb_episode"] = tmdb_ep
    return merged


def _build_variety_episode_title(meta: dict[str, Any], ep_name: str | None, fallback_title: str | None) -> str | None:
    period_no = meta.get("period_no")
    date_period = meta.get("date_period")
    part = str(meta.get("part") or "").strip()
    version_tag = str(meta.get("version_tag") or "").strip()
    clean_ep_name = str(ep_name or "").strip()

    if version_tag == "先导片" or period_no == 0:
        head = f"先导片（{part}）" if part else "先导片"
        if clean_ep_name and clean_ep_name != head:
            return f"{head} · {clean_ep_name}"
        return head

    head = ""
    if isinstance(period_no, int) and period_no > 0:
        head = f"第{period_no}期（{part}）" if part else f"第{period_no}期"
    elif isinstance(date_period, int) and date_period > 0:
        if date_period >= 10000000:
            ds = f"{date_period // 10000}-{(date_period // 100) % 100:02d}-{date_period % 100:02d}"
        else:
            ds = f"{date_period // 100:02d}.{date_period % 100:02d}"
        head = f"{ds}（{part}）" if part else ds
    elif part:
        head = f"（{part}）"

    if version_tag:
        if head:
            return f"{head} · {version_tag}"
        return version_tag

    if head:
        if clean_ep_name and head not in clean_ep_name:
            return f"{head} · {clean_ep_name}"
        return head
    return clean_ep_name or fallback_title


def render_episode_nfo(item: Any, details: dict[str, Any]) -> bytes:
    season = _as_int(getattr(item, "season", None))
    episode = _as_int(getattr(item, "episode", None))
    vmeta = _resolve_variety_nfo_meta(item, episode=episode)
    tmdb_episode = _as_int(vmeta.get("tmdb_episode"))
    is_variety_nfo = bool(vmeta.get("is_variety_tagged"))

    # 综艺槽位（如 S01E0340.第3期.加更版）或 Season 00 特别篇（S00E0340）：
    # 必须拿真实期号 3 去查 TMDB，而 <season>/<episode> 仍写最终落盘值（如 0 / 340）
    ep = _episode_details(details, season, tmdb_episode)
    if ep is None and tmdb_episode != episode:
        ep = _episode_details(details, season, episode)
    original_season = _as_int(getattr(item, "original_season", None))
    if ep is None and season == 0:
        fallback_season = original_season if (original_season is not None and original_season > 0) else 1
        ep = _episode_details(details, fallback_season, tmdb_episode)
        if ep is None and tmdb_episode != episode:
            ep = _episode_details(details, fallback_season, episode)

    episode_runtime = details.get("episode_run_time") if isinstance(details.get("episode_run_time"), list) else []
    show_runtime = _as_int(episode_runtime[0]) if episode_runtime else None
    ep_thumb = _tmdb_image_url((ep or {}).get("still_path"), size="w500")
    ep_guests = (ep or {}).get("guest_stars") if isinstance((ep or {}).get("guest_stars"), list) else []
    if is_variety_nfo:
        ep_title = _build_variety_episode_title(vmeta, (ep or {}).get("name"), getattr(item, "title", None))
    else:
        ep_title = (ep or {}).get("name") or getattr(item, "title", None)

    lines: list[str | None] = [
        _line("title", ep_title),
        _line("originaltitle", details.get("original_name")),
        _line("year", _pick_year((ep or {}).get("air_date"), details.get("first_air_date"), getattr(item, "year", None))),
        _line("plot", (ep or {}).get("overview") or details.get("overview")),
        *[_line("genre", name) for name in _genres(details)],
        _line("season", season),
        _line("episode", episode),
        _line("aired", (ep or {}).get("air_date")),
        _line("rating", _as_float((ep or {}).get("vote_average")) or _as_float(details.get("vote_average"))),
        _line("runtime", _as_int((ep or {}).get("runtime")) or show_runtime),
        _line("thumb", ep_thumb),
        *_actor_blocks(ep_guests or _cast_of(details), limit=8),
    ]
    if is_variety_nfo:
        lines.append(_line("lockdata", "true"))
    cleaned = _replace_uniqueid([line for line in lines if line], getattr(item, "tmdb_id", None) or details.get("id"))
    cleaned.append(_line("tmdbid", getattr(item, "tmdb_id", None) or details.get("id")) or "")
    return _document("episodedetails", [line for line in cleaned if line])


_ORIG_REQUESTS_GET = requests.get
_IMAGE_SESSION_TLS = threading.local()
_IMAGE_SESSIONS_LOCK = threading.Lock()
_IMAGE_SESSIONS: set[requests.Session] = set()
_IMAGE_SESSION_GENERATION = 0
_IMAGE_MAX_BYTES = 15 * 1024 * 1024
_IMAGE_MAX_REDIRECTS = 5
_IMAGE_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_IMAGE_CROSS_ORIGIN_STRIP = frozenset({"cookie", "authorization", "referer", "proxy-authorization"})


def _get_image_session(proxies: dict[str, Any] | None) -> requests.Session:
    """线程级长连接 Keep-Alive Session 池（带代际号防跨批复用已关闭 Session）；统一登记供任务结束集中释放。"""
    proxy_sig = tuple(sorted((str(k), str(v)) for k, v in (proxies or {}).items()))
    cached_sig = getattr(_IMAGE_SESSION_TLS, "proxy_sig", None)
    cached_gen = getattr(_IMAGE_SESSION_TLS, "generation", -1)
    sess = getattr(_IMAGE_SESSION_TLS, "session", None)
    with _IMAGE_SESSIONS_LOCK:
        cur_gen = _IMAGE_SESSION_GENERATION
        still_alive = sess is not None and cached_gen == cur_gen and sess in _IMAGE_SESSIONS
    if still_alive and cached_sig == proxy_sig:
        return sess
    if sess is not None:
        with _IMAGE_SESSIONS_LOCK:
            _IMAGE_SESSIONS.discard(sess)
        try:
            sess.close()
        except Exception as exc:
            logger.debug("close stale image session skipped: %s", exc)
    sess = requests.Session()
    retry = Retry(total=1, backoff_factor=0.3, status_forcelist=[500, 502, 503, 504], allowed_methods=["GET"])
    adapter = HTTPAdapter(max_retries=retry, pool_connections=16, pool_maxsize=16)
    sess.mount("http://", adapter)
    sess.mount("https://", adapter)
    if proxies:
        sess.proxies.update(proxies)
    with _IMAGE_SESSIONS_LOCK:
        gen_now = _IMAGE_SESSION_GENERATION
        _IMAGE_SESSIONS.add(sess)
    _IMAGE_SESSION_TLS.session = sess
    _IMAGE_SESSION_TLS.proxy_sig = proxy_sig
    _IMAGE_SESSION_TLS.generation = gen_now
    return sess


def close_all_image_sessions() -> int:
    """M-24 / P1-R11: 刮削批次结束时递增代际号并释放线程池遗留的 requests.Session，杜绝 TCP/FD 泄漏与已关闭 Session 复用。"""
    global _IMAGE_SESSION_GENERATION
    with _IMAGE_SESSIONS_LOCK:
        _IMAGE_SESSION_GENERATION += 1
        sessions = list(_IMAGE_SESSIONS)
        _IMAGE_SESSIONS.clear()
    cur_tls = getattr(_IMAGE_SESSION_TLS, "session", None)
    if cur_tls is not None:
        _IMAGE_SESSION_TLS.session = None
        _IMAGE_SESSION_TLS.proxy_sig = None
        _IMAGE_SESSION_TLS.generation = -1
    closed = 0
    for sess in sessions:
        try:
            sess.close()
            closed += 1
        except Exception as exc:
            logger.debug("close image session skipped: %s", exc)
    return closed


def _download_image(url: str, dest: Path, *, overwrite: bool = False, timeout: int = 12) -> str:
    """下载单张海报/背景图/分集缩略图（手动逐跳 SSRF 校验 + 跨源剥头 + 15 MiB 流式上限 + 长连接复用）；返回 downloaded / unchanged / failed。"""
    if dest.is_symlink():
        logger.warning("拒绝写入符号链接图片目标 dest=%s", dest)
        return "failed"
    if dest.exists() and not overwrite:
        return "unchanged"
    try:
        from urllib.parse import urljoin

        from app.core.net_safety import is_same_origin, validate_outbound_url
        from app.core.outbound import build_proxies

        use_session = requests.get is _ORIG_REQUESTS_GET
        cur_url = str(url or "").strip()
        cur_headers: dict[str, str] = {}

        for hop in range(_IMAGE_MAX_REDIRECTS + 1):
            validate_outbound_url(
                cur_url,
                allow_private_networks=False,
                allow_loopback=False,
                resolve_dns=use_session,
            )
            proxies = build_proxies("tmdb", target_url=cur_url)
            if use_session:
                sess = _get_image_session(proxies)
                resp = sess.get(
                    cur_url,
                    headers=cur_headers or None,
                    timeout=timeout,
                    allow_redirects=False,
                    stream=True,
                )
            else:
                resp = requests.get(
                    cur_url,
                    headers=cur_headers or None,
                    timeout=timeout,
                    proxies=proxies or None,
                    allow_redirects=False,
                    stream=True,
                )

            status_code = int(getattr(resp, "status_code", 200) or 200)
            resp_headers = getattr(resp, "headers", None) or {}
            if status_code in _IMAGE_REDIRECT_CODES:
                location = str(resp_headers.get("Location") or resp_headers.get("location") or "").strip()
                if hasattr(resp, "close"):
                    try:
                        resp.close()
                    except Exception as close_exc:
                        logger.debug("close redirect image resp skipped: %s", close_exc)
                if not location or hop >= _IMAGE_MAX_REDIRECTS:
                    return "failed"
                next_url = urljoin(cur_url, location)
                if not is_same_origin(cur_url, next_url):
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if str(k).strip().lower() not in _IMAGE_CROSS_ORIGIN_STRIP
                    }
                cur_url = next_url
                continue

            try:
                resp.raise_for_status()
                raw_cl = resp_headers.get("Content-Length") or resp_headers.get("content-length")
                if raw_cl:
                    try:
                        if int(raw_cl) > _IMAGE_MAX_BYTES:
                            logger.warning("拒绝超大图片下载 url=%s content_length=%s", cur_url, raw_cl)
                            return "failed"
                    except (TypeError, ValueError) as cl_exc:
                        logger.debug("parse image content-length skipped value=%r: %s", raw_cl, cl_exc)

                if hasattr(resp, "iter_content"):
                    buf = bytearray()
                    for chunk in resp.iter_content(chunk_size=16384):
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        if len(buf) > _IMAGE_MAX_BYTES:
                            logger.warning("图片响应流超过 15 MiB 安全上限 url=%s", cur_url)
                            return "failed"
                    data = bytes(buf)
                else:
                    data = bytes(getattr(resp, "content", b"") or b"")
                    if len(data) > _IMAGE_MAX_BYTES:
                        logger.warning("图片响应体超过 15 MiB 安全上限 url=%s size=%d", cur_url, len(data))
                        return "failed"
            finally:
                if hasattr(resp, "close"):
                    try:
                        resp.close()
                    except Exception as close_exc:
                        logger.debug("close image resp skipped: %s", close_exc)

            if not data:
                return "failed"
            if dest.is_symlink():
                return "failed"
            dest.parent.mkdir(parents=True, exist_ok=True)
            # v3.0.1: umask 077 会让 poster/fanart 落成 0600，媒体库非 root 扫描器读不到封面
            write_media_bytes(dest, data)
            return "downloaded"

        return "failed"
    except Exception as exc:
        logger.debug("下载图片失败 url=%s dest=%s: %s", url, dest, exc)
        return "failed"


def download_artwork_for_dir(
    dest_dir: Path,
    details: dict[str, Any],
    *,
    overwrite: bool = False,
    download_episode_thumb: bool = False,
    season: int | None = None,
    episode: int | None = None,
    tmdb_episode: int | None = None,
    episode_stem: str | None = None,
    stem_prefix: str | None = None,
) -> dict[str, int]:
    """在本地目录补齐 poster.jpg / fanart.jpg（扁平多片传 stem_prefix 写 <stem>-poster.jpg / <stem>-fanart.jpg；可选分集 <stem>-thumb.jpg）。"""
    stats = {"downloaded": 0, "unchanged": 0, "failed": 0}
    prefix = str(stem_prefix or "").strip()
    poster_name = truncate_component_utf8(f"{prefix}-poster.jpg") if prefix else "poster.jpg"
    fanart_name = truncate_component_utf8(f"{prefix}-fanart.jpg") if prefix else "fanart.jpg"
    poster_url = _tmdb_image_url(details.get("poster_path"), size="w500")
    if poster_url:
        stats[_download_image(poster_url, dest_dir / poster_name, overwrite=overwrite)] += 1
    backdrop_url = _tmdb_image_url(details.get("backdrop_path"), size="w780")
    if backdrop_url:
        stats[_download_image(backdrop_url, dest_dir / fanart_name, overwrite=overwrite)] += 1
    if download_episode_thumb and episode_stem:
        lookup_ep = tmdb_episode
        if lookup_ep is None:
            from app.services.monitor_organize.identify import parse_variety_tags

            vtags = parse_variety_tags(episode_stem)
            pno = vtags.get("period_no")
            lookup_ep = pno if (isinstance(pno, int) and pno > 0) else episode
        ep = _episode_details(details, season, lookup_ep)
        if ep is None and lookup_ep != episode:
            ep = _episode_details(details, season, episode)
        still_url = _tmdb_image_url((ep or {}).get("still_path"), size="w500")
        if still_url:
            thumb_name = truncate_component_utf8(f"{episode_stem}-thumb.jpg")
            stats[_download_image(still_url, dest_dir / thumb_name, overwrite=overwrite)] += 1
    return stats


def _sanitize_account_segment(account_name: Any) -> str:
    raw = str(account_name or "").strip().replace("\\", "/")
    if not raw:
        return ""
    seg = raw.strip("/").replace("/", "_")
    if seg in ("", ".", ".."):
        return ""
    return seg


def resolve_strm_rel_dir(
    root: Path,
    target_dir: Any,
    target_root: Any,
    *,
    account_name: Any = None,
    strm_layout: Any = None,
    strm_output_subdir: Any = None,
) -> str | None:
    """推导 NFO 相对目录；同时对齐 `account` 布局、`strm_output_subdir` 与非根 `target_root` 下的真实 STRM 目录。"""
    rel = relative_dir_of(target_dir, target_root)
    if rel is None:
        return None
    full_rel = relative_dir_of(target_dir, "")
    if full_rel is None:
        return None
    if not rel and not full_rel:
        return ""

    account_seg = _sanitize_account_segment(account_name)
    layout = str(strm_layout or "").strip().lower()
    out_subdir = _normalize_rel(strm_output_subdir).strip("/")
    if out_subdir and any(seg in {".", ".."} for seg in out_subdir.split("/")):
        out_subdir = ""

    def _with_subdir(cand: str) -> str:
        if not out_subdir:
            return cand
        return f"{out_subdir}/{cand}" if cand else out_subdir

    # 0) 若账号显式配置了 strm_output_subdir（如 video），优先匹配带子目录的真实 STRM 路径
    if out_subdir:
        sub_cands = [_with_subdir(rel)]
        if full_rel and full_rel != rel:
            sub_cands.append(_with_subdir(full_rel))
        if account_seg:
            for cand in sub_cands:
                if cand and (root / account_seg / cand).is_dir():
                    return f"{account_seg}/{cand}"
        for cand in sub_cands:
            if cand and (root / cand).exists():
                return cand
        if layout == "account" and account_seg:
            return f"{account_seg}/{_with_subdir(rel)}"
        return _with_subdir(rel)

    # 1) 若指定了账号，优先探测 <root>/<account>/full_rel 与 <root>/<account>/rel
    if account_seg:
        for cand in (full_rel, rel):
            if cand and (root / account_seg / cand).is_dir():
                return f"{account_seg}/{cand}"

    # 2) 直接探测 <root>/full_rel 与 <root>/rel
    for cand in (rel, full_rel):
        if cand and (root / cand).exists():
            return cand

    # 3) 兼容 dl302 把 STRM 放在 /strm/<账号名>/<相对目录> 的布局（仅未显式传 account_name 时扫描一级子目录，防多账号串写）
    if not account_seg:
        try:
            if root.is_dir():
                for child in sorted(root.iterdir()):
                    if not child.is_dir():
                        continue
                    for cand in (full_rel, rel):
                        if cand and (child / cand).is_dir():
                            return f"{child.name}/{cand}"
        except OSError as exc:
            logger.debug("resolve_strm_rel_dir iterdir skipped root=%s: %s", root, exc)

    # 4) 目录尚未创建时的确定性兜底：
    #    - account 布局 + 已知账号名 → 落到 <account>/<full_rel or rel>，与 dl302_strm 对齐
    #    - 非根 target_root 且 <root>/<target_root> 目录存在 → 用 full_rel 保持前缀一致
    if layout == "account" and account_seg:
        chosen = full_rel or rel
        return f"{account_seg}/{chosen}" if chosen else account_seg
    root_prefix = _normalize_rel(target_root).strip("/")
    if root_prefix and full_rel and full_rel != rel and (root / root_prefix).is_dir():
        return full_rel
    return rel


# ---------------------------------------------------------------- 落盘


def _normalize_rel(text: Any) -> str:
    return str(text or "").strip().replace("\\", "/")


def relative_dir_of(target_dir: Any, target_root: Any) -> str | None:
    """把网盘绝对路径转成 STRM 根下的相对目录；不安全（含 `..`）就返回 None。"""
    rel = _normalize_rel(target_dir).lstrip("/")
    root = _normalize_rel(target_root).strip("/")
    if not rel and not root:
        return ""
    if root:
        if rel == root:
            rel = ""
        elif rel.startswith(root + "/"):
            rel = rel[len(root) + 1 :]
    if not rel:
        return ""
    if any(segment == ".." for segment in rel.split("/")):
        return None
    return rel


def _stem(name: Any) -> str:
    return os.path.splitext(str(name or "").strip())[0]


def _safe_path(root: Path, rel_dir: str, file_name: str) -> Path | None:
    if not file_name or any(segment == ".." for segment in str(file_name).split("/")):
        return None
    try:
        root_resolved = root.resolve()
        candidate = (root / rel_dir / file_name).resolve()
    except OSError as exc:
        logger.debug("nfo _safe_path resolve failed file=%s: %s", file_name, exc)
        return None
    if candidate != root_resolved and root_resolved not in candidate.parents:
        return None
    return candidate


def _write_if_changed(path: Path, payload: bytes) -> str:
    """返回 written / unchanged / failed。"""
    try:
        if path.exists():
            try:
                if path.read_bytes() == payload:
                    return "unchanged"
            except OSError as exc:
                logger.debug("nfo read existing bytes failed path=%s: %s", path, exc)
        path.parent.mkdir(parents=True, exist_ok=True)
        # v3.0.1: umask 077 会让 .nfo 落成 0600，媒体库非 root 扫描器读不到
        write_media_bytes(path, payload)
        return "written"
    except OSError as exc:
        logger.warning("写 NFO 失败 path=%s: %s", path, exc)
        return "failed"


# ---------------------------------------------------------------- 入口


def _resolve_items(db: Session, items: Any, *, run: Any) -> list[Any]:
    if items:
        return list(items)
    run_id = getattr(run, "id", None) if run is not None else None
    if run_id is None:
        return []
    return list(
        db.execute(
            select(MonitorOrganizePlanItem)
            .where(MonitorOrganizePlanItem.run_id == int(run_id))
            .order_by(MonitorOrganizePlanItem.id.asc())
        )
        .scalars()
        .all()
    )


def _media_type_of(item: Any) -> str | None:
    media_type = str(getattr(item, "media_type", None) or "").strip().lower()
    if media_type in ("movie", "tv"):
        return media_type
    if _as_int(getattr(item, "season", None)) is not None or _as_int(getattr(item, "episode", None)) is not None:
        return "tv"
    return None


def _safe_local_dir(target_dir: Any) -> Path | None:
    from app.core.net_safety import validate_local_organize_path

    raw = str(target_dir or "").strip()
    if not raw:
        return None
    norm = raw.replace("\\", "/")
    if any(seg == ".." for seg in norm.split("/")):
        return None
    try:
        validate_local_organize_path(raw, field_name="target_dir")
        return Path(raw).resolve()
    except (OSError, ValueError) as exc:
        logger.debug("_safe_local_dir rejected dir=%s: %s", raw, exc)
        return None


def _write_nfo_for_single_item(
    item: Any,
    *,
    details: dict[str, Any],
    media_type: str,
    tmdb_id: int,
    is_local: bool,
    local_dir: Path | None,
    root: Path | None,
    rel_dir: str | None,
    target_dir: Any,
    target_name: Any,
    download_images: bool,
    written_tvshow: set[tuple[str, int]],
    stats: dict[str, int],
    log: list[str],
) -> None:
    if media_type == "movie":
        path = (local_dir / "movie.nfo") if is_local and local_dir is not None else _safe_path(root, rel_dir or "", "movie.nfo")  # type: ignore[arg-type]
        if path is None:
            stats["skipped"] += 1
            log.append(f"NFO 跳过：路径越界（{rel_dir or target_dir}）")
            return
        result = _write_if_changed(path, render_movie_nfo(item, details))
        stats[result] += 1
        if download_images:
            img_stats = download_artwork_for_dir(path.parent, details)
            stats["images_downloaded"] += img_stats["downloaded"]
        return

    if is_local and local_dir is not None:
        show_dir = local_dir.parent if local_dir.name.lower().startswith("season") else local_dir
        show_key = (str(show_dir), tmdb_id)
        tvshow_path: Path | None = show_dir / "tvshow.nfo"
    else:
        assert root is not None and rel_dir is not None
        rel_parts = [p for p in rel_dir.split("/") if p]
        show_rel_dir = (
            "/".join(rel_parts[:-1])
            if len(rel_parts) >= 2 and rel_parts[-1].lower().startswith("season")
            else rel_dir
        )
        show_key = (show_rel_dir, tmdb_id)
        tvshow_path = _safe_path(root, show_rel_dir, "tvshow.nfo")

    if show_key not in written_tvshow:
        written_tvshow.add(show_key)
        if tvshow_path is None:
            stats["skipped"] += 1
            log.append(f"NFO 跳过：路径越界（{show_key[0]}）")
        else:
            result = _write_if_changed(tvshow_path, render_tvshow_nfo(item, details))
            stats[result] += 1
            if download_images:
                img_stats = download_artwork_for_dir(tvshow_path.parent, details)
                stats["images_downloaded"] += img_stats["downloaded"]

    episode_name = _stem(target_name)
    if not episode_name or any(seg == ".." for seg in episode_name.replace("\\", "/").split("/")):
        stats["skipped"] += 1
        log.append(f"NFO 跳过：剧集缺少目标文件名（{rel_dir or target_dir}）")
        return
    ep_nfo_name = truncate_component_utf8(f"{episode_name}.nfo")
    path = (
        (local_dir / ep_nfo_name)
        if is_local and local_dir is not None
        else _safe_path(root, rel_dir or "", ep_nfo_name)  # type: ignore[arg-type]
    )
    if path is None:
        stats["skipped"] += 1
        log.append(f"NFO 跳过：路径越界（{rel_dir or target_dir}/{ep_nfo_name}）")
        return
    result = _write_if_changed(path, render_episode_nfo(item, details))
    stats[result] += 1


def write_nfo_for_items(
    db: Session,
    items: Any,
    *,
    log: list[str],
    run: Any = None,
    target_root: Any = None,
    download_images: bool = True,
    account_name: Any = None,
    is_local: bool = False,
    strm_layout: Any = None,
) -> dict[str, Any]:
    """给整理计划项写 NFO（可选一并下载 poster.jpg / fanart.jpg）。"""
    stats = {"written": 0, "skipped": 0, "unchanged": 0, "failed": 0, "images_downloaded": 0}
    eff_layout = str(strm_layout or "").strip().lower()
    root: Path | None = None
    if not is_local:
        try:
            config = load_strm_config_snapshot(db)
            root_text = str(config.get("strm_root_dir") or DEFAULT_STRM_ROOT_DIR).strip() or DEFAULT_STRM_ROOT_DIR
            if not eff_layout:
                eff_layout = str(config.get("strm_layout") or config.get("path_layout") or "").strip().lower()
        except Exception:
            logger.warning("读取 STRM 输出目录失败，回退默认值", exc_info=True)
            root_text = DEFAULT_STRM_ROOT_DIR
        root = Path(root_text)

        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.append(f"NFO 跳过：STRM 输出目录不可用（{root_text}）：{exc}")
            return {"ok": False, **stats, "message": f"STRM 输出目录不可用：{exc}"}

    try:
        rows = _resolve_items(db, items, run=run)
    except Exception as exc:
        logger.warning("NFO 补查计划项失败：%s", exc, exc_info=True)
        log.append(f"NFO 失败：补查计划项异常 {exc}")
        return {"ok": False, **stats, "message": str(exc)}

    if not rows:
        log.append("NFO 跳过：没有可写的计划项")
        return {"ok": True, **stats, "message": "没有可写的计划项"}

    detail_cache: dict[tuple[str, int], dict[str, Any] | None] = {}
    written_tvshow: set[tuple[str, int]] = set()
    account_output_subdir = ""
    if not is_local and str(account_name or "").strip():
        try:
            from sqlalchemy import select as _sa_select
            from app.models.drive_account import DriveAccount as _DriveAccount
            from app.services.dl302_settings import extract_dl302_strm_output_subdir

            acc_row = db.execute(
                _sa_select(_DriveAccount).where(_DriveAccount.name == str(account_name).strip()).limit(1)
            ).scalar_one_or_none()
            if acc_row is not None:
                account_output_subdir = extract_dl302_strm_output_subdir(acc_row)
        except Exception as exc:
            logger.debug("lookup strm_output_subdir for nfo skipped account=%s err=%s", account_name, exc)

    for item in rows:
        status = str(getattr(item, "status", None) or "").strip().lower()
        action = str(getattr(item, "action", None) or "").strip().lower()
        if status in _SKIP_STATUSES or action in _SKIP_ACTIONS:
            continue

        media_type = _media_type_of(item)
        tmdb_id = _as_int(getattr(item, "tmdb_id", None))
        target_dir = getattr(item, "target_dir", None)
        target_name = getattr(item, "target_name", None)
        if media_type is None or tmdb_id is None or not _normalize_rel(target_dir):
            stats["skipped"] += 1
            log.append(f"NFO 跳过：缺少类型/TMDB/目标目录（{getattr(item, 'origin_name', '') or target_name or '?'}）")
            continue

        local_dir: Path | None = None
        rel_dir: str | None = None
        if is_local:
            local_dir = _safe_local_dir(target_dir)
            if local_dir is None:
                stats["skipped"] += 1
                log.append(f"NFO 跳过：本地目标目录不安全（{target_dir}）")
                continue
        else:
            assert root is not None
            rel_dir = resolve_strm_rel_dir(
                root,
                target_dir,
                target_root,
                account_name=account_name,
                strm_layout=eff_layout,
                strm_output_subdir=account_output_subdir,
            )
            if rel_dir is None:
                stats["skipped"] += 1
                log.append(f"NFO 跳过：目标目录不安全（{target_dir}）")
                continue

        cache_key = (media_type, tmdb_id)
        if cache_key not in detail_cache:
            try:
                configured, details, _uw, _ew, _row = get_tmdb_detail_cached(
                    db, media_type=media_type, tmdb_id=tmdb_id  # type: ignore[arg-type]
                )
            except Exception as exc:
                logger.warning("NFO 取 TMDB 详情失败 tmdb=%s: %s", tmdb_id, exc, exc_info=True)
                configured, details = False, None
            detail_cache[cache_key] = details if (configured and isinstance(details, dict)) else None
        details = detail_cache[cache_key]
        if not details:
            stats["skipped"] += 1
            log.append(f"NFO 跳过：TMDB 无数据或未配置（{media_type} #{tmdb_id}）")
            continue

        try:
            _write_nfo_for_single_item(
                item,
                details=details,
                media_type=media_type,
                tmdb_id=tmdb_id,
                is_local=is_local,
                local_dir=local_dir,
                root=root,
                rel_dir=rel_dir,
                target_dir=target_dir,
                target_name=target_name,
                download_images=download_images,
                written_tvshow=written_tvshow,
                stats=stats,
                log=log,
            )
        except Exception as exc:  # 单条目异常不影响其它条目
            stats["failed"] += 1
            logger.warning("NFO 写入异常 item=%s: %s", getattr(item, "id", None), exc, exc_info=True)
            log.append(f"NFO 写入失败：{exc}")

    log.append(
        f"NFO 完成：写入 {stats['written']} / 未变 {stats['unchanged']} / "
        f"封面 {stats['images_downloaded']} / 跳过 {stats['skipped']} / 失败 {stats['failed']}"
    )
    return {"ok": stats["failed"] == 0, **stats}


_BACKFILL_LOCK = None
_BACKFILL_RUNNING = False


def _get_backfill_lock():
    global _BACKFILL_LOCK
    if _BACKFILL_LOCK is None:
        import threading

        _BACKFILL_LOCK = threading.Lock()
    return _BACKFILL_LOCK


def backfill_strm_nfo_and_artwork(
    db: Session,
    *,
    dir_prefix: str | None = None,
    mode: str = "missing_only",
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    strm_root: str | None = None,
    concurrency: int = 3,
    tmdb_qps: float = 5.0,
) -> dict[str, Any]:
    """R2-90 / v2.52.0: 扫描本地 STRM 库，为缺少 NFO 或 poster.jpg/fanart.jpg 的作品目录自动补齐元数据与封面。"""
    from app.services.strm_scrape import scraper

    if not scraper.begin_backfill_progress():
        return {
            "ok": False,
            "already_running": True,
            "index": {},
            "scrape": {},
            "message": "已有 NFO 补全任务正在运行中，请稍候或在设置页查看进度",
        }
    ran_scrape = False
    try:
        idx_res = scraper.refresh_index(db, strm_root=strm_root, report_progress=True)
        try:
            db.commit()
        except Exception:
            db.rollback()
        if idx_res.get("stopped"):
            scraper.finish_backfill_paused("已安全暂停（索引阶段已停止，下次可直接继续）")
            return {
                "ok": True,
                "stopped": True,
                "index": idx_res,
                "scrape": {"ok": True, "stopped": True, "scraped": 0, "skipped": 0, "failed": 0},
                "message": "已安全暂停（索引阶段已停止）",
            }
        ran_scrape = True
        scrape_res = scraper.scrape_items(
            db,
            dir_prefix=dir_prefix,
            mode=mode,
            download_images=download_images,
            download_episode_thumbs=download_episode_thumbs,
            strm_root=strm_root,
            concurrency=concurrency,
            tmdb_qps=tmdb_qps,
            _lock_preacquired=True,
        )
        try:
            db.commit()
        except Exception:
            db.rollback()
    except Exception as exc:
        if not ran_scrape:
            scraper.abort_backfill_progress(f"NFO 补全异常：{exc}")
        raise
    return {
        "ok": bool(scrape_res.get("ok", True)),
        "stopped": bool(scrape_res.get("stopped", False)),
        "index": idx_res,
        "scrape": scrape_res,
        "message": (
            f"STRM 元数据补齐完成：索引 {idx_res.get('total', 0)} 条，"
            f"刮削 {scrape_res.get('scraped', 0)} / 跳过 {scrape_res.get('skipped', 0)} / 失败 {scrape_res.get('failed', 0)}"
        ),
    }


def run_strm_nfo_backfill_sync(
    *,
    trigger: str = "strm_rebuild",
    dir_prefix: str | None = None,
    db: Session | None = None,
) -> dict[str, Any]:
    """R2-90 / P0: 同步执行 STRM 缺失 NFO 与封面补齐（带并发互斥、短会话与无 key 跳过）。"""
    global _BACKFILL_RUNNING
    from app.db.session import SessionLocal
    from app.services import tmdb_settings as tmdb_settings_service

    lock = _get_backfill_lock()
    with lock:
        if _BACKFILL_RUNNING:
            return {"ok": True, "skipped": True, "reason": "already_running"}
        _BACKFILL_RUNNING = True

    try:
        if db is not None:
            tmdb_setting = tmdb_settings_service.get_or_create_tmdb_setting(db)
            cfg = tmdb_settings_service.get_tmdb_runtime_config(tmdb_setting)
            if not str(cfg.get("api_key") or "").strip():
                return {"ok": True, "skipped": True, "reason": "no_tmdb_api_key"}
            return backfill_strm_nfo_and_artwork(
                db,
                dir_prefix=dir_prefix,
                mode="missing_only",
                download_images=True,
            )

        with SessionLocal() as wdb:
            tmdb_setting = tmdb_settings_service.get_or_create_tmdb_setting(wdb)
            cfg = tmdb_settings_service.get_tmdb_runtime_config(tmdb_setting)
            if not str(cfg.get("api_key") or "").strip():
                return {"ok": True, "skipped": True, "reason": "no_tmdb_api_key"}
            return backfill_strm_nfo_and_artwork(
                wdb,
                dir_prefix=dir_prefix,
                mode="missing_only",
                download_images=True,
            )
    except Exception as exc:
        logger.warning("STRM 自动补齐 NFO/封面失败 trigger=%s: %s", trigger, exc)
        return {"ok": False, "skipped": False, "message": str(exc)[:200]}
    finally:
        with lock:
            _BACKFILL_RUNNING = False


def trigger_async_strm_nfo_backfill(*, trigger: str = "strm_rebuild") -> bool:
    """R2-90 / P0: STRM 重建后通过 PostIngestPipeline 异步补齐缺失的 NFO 与海报封面（测试环境跳过）。"""
    from app.core.settings import settings

    if settings.environment == "test" or os.environ.get("PYTEST_CURRENT_TEST"):
        return False

    from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

    res = post_ingest_pipeline.enqueue(
        PostIngestRequest(
            account_id=0,
            storage_kind="cloud",
            trigger=trigger,
            want_strm=False,
            want_sidecar=False,
            want_nfo=True,
            want_media_refresh=False,
            want_cas=False,
            want_prewarm=False,
        )
    )
    return bool((res or {}).get("queued"))


__all__ = [
    "backfill_strm_nfo_and_artwork",
    "download_artwork_for_dir",
    "relative_dir_of",
    "render_episode_nfo",
    "render_movie_nfo",
    "render_tvshow_nfo",
    "resolve_strm_rel_dir",
    "run_strm_nfo_backfill_sync",
    "trigger_async_strm_nfo_backfill",
    "write_nfo_for_items",
]
