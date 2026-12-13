"""v2.61.0 Batch A1: Shell ↔ Core 共享纯契约底座（零 app.services / models / extensions / api 依赖）。

本模块收口被控制面与播放核心共同依赖的纯常量、纯异常类、纯 URL/HMAC 锚点函数、
代理脱敏函数、反代端口解析函数以及播放加速/首播配置归一化函数，作为单一真相源。
原 5 个业务模块保留 100% 向后兼容的 re-export，绝不破坏既有导入路径与签名。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import logging
import math
import re
from typing import Any
from urllib.parse import unquote, urlsplit

from app.core.net_safety import normalize_account_proxy_url as _core_normalize_account_proxy_url
from app.core.settings import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 1. /dl2/ 网盘规格、路径正则与异常体系（原 services/dl2_redirect_parts/primitives.py）
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Dl2DriveSpec:
    drive_key: str
    drive_type: str
    label: str
    mode: str = "redirect"  # "redirect" (307 真 302) | "proxy" (服务端 Range 流式反代 + 片头片尾快缓)
    ua_bound: bool = False
    follow_cdn_hop: bool = False
    default_ttl: int = 1200
    note: str = ""


# v3.0.2: 传输策略取值与归一化（/dl2/ 反代驱动的 proxy / redirect 二态单一真相源）
DL2_TRANSPORTS: tuple[str, ...] = ("proxy", "redirect")


def normalize_dl2_transport(raw: str, default: str = "proxy") -> str:
    """归一化传输策略：合法值原样返回，空值/非法值回落 default（防拼写错误把反代变成不可用）。"""
    value = str(raw or "").strip().lower()
    return value if value in DL2_TRANSPORTS else (default if default in DL2_TRANSPORTS else "proxy")


DL2_DRIVE_SPECS: dict[str, Dl2DriveSpec] = {
    "189": Dl2DriveSpec(
        drive_key="189",
        drive_type="cloud189",
        label="天翼云盘",
        mode="redirect",
        ua_bound=False,
        follow_cdn_hop=True,
        default_ttl=1800,
        note="网页 Cookie 直出真 302（>950MB 自动短路直调 getFileInfo）",
    ),
    "115": Dl2DriveSpec(
        drive_key="115",
        drive_type="115",
        label="115 网盘",
        mode="redirect",
        ua_bound=True,
        follow_cdn_hop=False,
        default_ttl=1200,
        note="m115 proapi 直链，按播放器 User-Agent 独立分桶缓存防 403",
    ),
    "139": Dl2DriveSpec(
        drive_key="139",
        drive_type="cloud139",
        label="中国移动云盘",
        mode="redirect",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=1200,
        note="hcy/file/getDownloadUrl 真 302 直链",
    ),
    "123": Dl2DriveSpec(
        drive_key="123",
        drive_type="123pan",
        label="123 云盘",
        mode="redirect",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=1200,
        note="download_info 签名 + params 解包提取最终直链",
    ),
    "aliyun": Dl2DriveSpec(
        drive_key="aliyun",
        drive_type="aliyun",
        label="阿里云盘",
        mode="redirect",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=900,
        note="优先开放平台 openFile/getDownloadUrl，回退 v2 直链",
    ),
    "quark": Dl2DriveSpec(
        drive_key="quark",
        drive_type="quark",
        label="夸克网盘",
        mode="proxy",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=600,
        note="服务端 Range 流式反代 + 长连接池 + 片头 2MB/片尾 1MB 内存快缓",
    ),
    "uc": Dl2DriveSpec(
        drive_key="uc",
        drive_type="uc",
        label="UC 网盘",
        mode="proxy",
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=600,
        note="服务端 Range 流式反代 + 长连接池 + 片头 2MB/片尾 1MB 内存快缓",
    ),
    "guangya": Dl2DriveSpec(
        drive_key="guangya",
        drive_type="guangya",
        label="光鸭云盘",
        # v3.0.2: 支持 DL2_GUANGYA_TRANSPORT=redirect 切真 302（客户端直连 CDN，服务器零流量），默认仍为流式反代
        mode=normalize_dl2_transport(getattr(settings, "dl2_guangya_transport", "")),
        ua_bound=False,
        follow_cdn_hop=False,
        default_ttl=600,
        note="服务端 Range 流式反代 + 长连接池 + 片头 2MB/片尾 1MB 内存快缓（DL2_GUANGYA_TRANSPORT=redirect 可切真 302）",
    ),
}

# v2.31.0: 8 大网盘全接入（5 盘真 302 + 3 盘流式反代）
DL2_SUPPORTED: dict[str, str] = {spec.drive_key: spec.drive_type for spec in DL2_DRIVE_SPECS.values()}

# 反向映射：DriveAccount.drive_type -> /dl2/{drive_key}
DL2_DRIVE_TYPE_TO_KEY: dict[str, str] = {spec.drive_type: spec.drive_key for spec in DL2_DRIVE_SPECS.values()}

# 保留字典常量向后兼容（v2.31.0 起 quark/uc/guangya 均已通过流式反代原生接入 /dl2/）
DL2_NON_REDIRECTABLE: dict[str, tuple[str, str]] = {}

# v2.61.1: 115 空/缺失 User-Agent 签链统一默认 UA 单一真相源（adapter / redirect / dl2 / :8097 / webdav 共用）
DEFAULT_115_DOWNLOAD_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# v2.61.2: 123 云盘流式代理/HEAD 探测统一默认 Referer 与 UA 单一真相源（与 Pan123Adapter.WEB_USER_AGENT 一致）
DEFAULT_123_REFERER = "https://www.123pan.cn/"
DEFAULT_123_DOWNLOAD_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)
# v2.61.3 (WP-4.1): 123 云盘默认传输策略单一真相源（内网真 302 + 外网单跳流代防跨城 realc 1010 / Referer 403）
DEFAULT_PAN123_TRANSPORT = "wan_proxy"

# v3.1.0: 同网盘多账户主/子号分流单一真相源常量
DRIVE_ACCOUNT_ROLES: tuple[str, ...] = ("standalone", "master", "sub_player")
MASTER_PLAYBACK_POLICIES: tuple[str, ...] = (
    "master_fallback_only",
    "master_storage_only",
    "master_active",
)
OFFLOAD_MODES: tuple[str, ...] = ("auto", "post_ingest_mirror", "jit", "mirror_only")
DL2_STICKY_SCOPES: tuple[str, ...] = ("auto", "client_ip", "client_ip_path", "device_id")
DEFAULT_REPLICA_CACHE_DIR = "/_cloudautostrm_play_cache"
DEFAULT_REPLICA_QUOTA_GB = 200
CLOUD189_STORAGE_SPACES: tuple[str, ...] = ("personal", "family")
PLAYBACK_REPLICA_ACTIVE_SHARES_KEY = "playback_replica_active_shares"


def should_proxy_pan123(
    *,
    transport: str = DEFAULT_PAN123_TRANSPORT,
    is_intranet: bool,
    is_head: bool,
    mode_override: str = "",
    has_account_proxy: bool = False,
) -> tuple[bool, str]:
    """判定 123 云盘播放请求是否切服务端单跳流代（纯函数，全三入口复用）。"""
    if is_head:
        return False, ""
    mo = str(mode_override or "").strip().lower()
    if mo in ("302", "redirect"):
        return False, ""
    if mo == "proxy":
        return True, "pan123-query-mode-proxy"
    tr = str(transport or DEFAULT_PAN123_TRANSPORT).strip().lower()
    if tr == "proxy":
        return True, "pan123-config-proxy"
    if tr == "wan_proxy" and (not is_intranet or has_account_proxy):
        return True, "pan123-account-proxy" if (is_intranet and has_account_proxy) else "pan123-wan-proxy"
    return False, ""


def ensure_115_upstream_user_agent(
    headers: tuple[tuple[str, str], ...] | list[tuple[str, str]] | None,
    *,
    drive_key: str,
    user_agent: str = "",
) -> tuple[tuple[str, str], ...]:
    """为 115 流式代理请求补齐与签链时完全一致的 User-Agent（空 UA 自动使用 DEFAULT_115_DOWNLOAD_UA），防 115 CDN 403。"""
    out = [(str(k), str(v)) for k, v in (headers or ()) if str(k or "").strip()]
    if str(drive_key or "").strip().lower() != "115":
        return tuple(out)
    if not any(k.lower() == "user-agent" for k, _ in out):
        eff_ua = str(user_agent or "").strip() or DEFAULT_115_DOWNLOAD_UA
        out.append(("User-Agent", eff_ua))
    return tuple(out)


def ensure_upstream_playback_headers(
    headers: tuple[tuple[str, str], ...] | list[tuple[str, str]] | None,
    *,
    drive_key: str,
    user_agent: str = "",
) -> tuple[tuple[str, str], ...]:
    """按网盘协议补齐服务端单跳流代必需头：115 补 User-Agent，123 补 Referer 与 User-Agent。"""
    dk = str(drive_key or "").strip().lower()
    if dk == "115":
        return ensure_115_upstream_user_agent(headers, drive_key=dk, user_agent=user_agent)
    out = [(str(k), str(v)) for k, v in (headers or ()) if str(k or "").strip()]
    if dk == "123":
        if not any(k.lower() == "referer" for k, _ in out):
            out.append(("Referer", DEFAULT_123_REFERER))
        if not any(k.lower() == "user-agent" for k, _ in out):
            eff_ua = str(user_agent or "").strip() or DEFAULT_123_DOWNLOAD_UA
            out.append(("User-Agent", eff_ua))
    return tuple(out)


# v2.61.3 (PB-06 / INV-15): 显式同厂商 CDN 信任域族（严格按完全匹配或 .suffix 判定，严禁裸 substring 匹配）
_SAME_VENDOR_CDN_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("123pan.cn", "123pan.com", "123295.com", "cjjd19.com", "123684.com", "123865.com", "123912.com", "123592.com", "123242.com"),
    ("quark.cn",),
    ("uc.cn",),
    ("115.com", "115cdn.net"),
    ("aliyundrive.com", "alipan.com"),
    ("cloud.189.cn", "189.cn", "ctfile.com", "ctyunxs.cn"),
    ("139.com", "mcloud.139.com"),
)


def _normalized_origin_and_host(url: str) -> tuple[str, str]:
    parsed = urlsplit(str(url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not scheme or not host:
        return "", ""
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    eff_port = port if port is not None else default_port
    origin = f"{scheme}://{host}:{eff_port}" if eff_port is not None else f"{scheme}://{host}"
    return origin, host


def _host_matches_suffixes(host: str, suffixes: tuple[str, ...]) -> bool:
    if not host:
        return False
    for sfx in suffixes:
        if host == sfx or host.endswith("." + sfx):
            return True
    return False


def _is_same_vendor_cdn_host(host_a: str, host_b: str) -> bool:
    if not host_a or not host_b:
        return False
    for family in _SAME_VENDOR_CDN_FAMILIES:
        if _host_matches_suffixes(host_a, family) and _host_matches_suffixes(host_b, family):
            return True
    return False


def strip_cross_origin_redirect_headers(
    headers: dict[str, str],
    initial_url: str,
    next_url: str,
) -> dict[str, str]:
    """跨源重定向精准保头策略（INV-15）：
    - 同源（scheme+host+port 一致）：全保留；
    - 跨源：永远无条件剥离 Authorization；
      - 仅当 initial_url 与 next_url 属于同一显式同厂商 CDN 信任域族时保留 Referer/Cookie；
      - 跨到任意非同族外部域或仿冒域名时同时剥离 Authorization/Cookie/Referer。
    """
    out = dict(headers or {})
    init_origin, init_host = _normalized_origin_and_host(initial_url)
    next_origin, next_host = _normalized_origin_and_host(next_url)
    if init_origin and next_origin and init_origin == next_origin:
        return out
    if init_host and next_host and _is_same_vendor_cdn_host(init_host, next_host):
        return {k: v for k, v in out.items() if str(k).lower() != "authorization"}
    sensitive = {"authorization", "cookie", "referer"}
    return {k: v for k, v in out.items() if str(k).lower() not in sensitive}


_URL_SCRUB_RE = re.compile(r"(?:https?|socks(?:4a?|5h?))://\S+", re.IGNORECASE)
_STRM_DL_RE = re.compile(r"/dl2?/([^/]+)/([^?#]+)")


class Dl2Error(Exception):
    def __init__(self, code: str, message: str, *, http_status: int, detail: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.detail = detail


class Dl2DisabledError(Dl2Error):
    def __init__(self) -> None:
        super().__init__("DL2_DISABLED", "旁路 302 通道已关闭（DL2_ENABLED=0）", http_status=503)


class Dl2DriveNotRedirectableError(Dl2Error):
    def __init__(self, drive: str) -> None:
        msg, hint = DL2_NON_REDIRECTABLE.get(
            drive,
            (
                f"{drive} 直链绑定登录会话，无法 302 重定向",
                f"请继续使用 /dl/{drive}/（dl302 代理）；S1 仅覆盖真 302 驱动（当前：天翼 189）",
            ),
        )
        super().__init__(
            "DL2_DRIVE_NOT_REDIRECTABLE",
            msg,
            http_status=501,
            detail=hint,
        )


class Dl2DriveUnsupportedError(Dl2Error):
    def __init__(self, drive: str) -> None:
        supported_text = " / ".join(sorted(DL2_SUPPORTED.keys()))
        super().__init__(
            "DL2_DRIVE_UNSUPPORTED",
            f"自研 302 暂不支持驱动：{drive}（当前支持：{supported_text}）",
            http_status=501,
        )


class Dl2InvalidPathError(Dl2Error):
    def __init__(self, message: str = "请求路径非法") -> None:
        super().__init__("DL2_INVALID_PATH", message, http_status=400)


class Dl2PathNotFoundError(Dl2Error):
    def __init__(self, message: str = "目标路径不存在或为目录") -> None:
        super().__init__("DL2_PATH_NOT_FOUND", message, http_status=404)


class Dl2NoAccountError(Dl2Error):
    def __init__(self, drive: str) -> None:
        super().__init__("DL2_NO_ACCOUNT", f"未找到可用的 {drive} 启用账号", http_status=503)


class Dl2UpstreamError(Dl2Error):
    def __init__(self, raw_message: str) -> None:
        from app.core.net_safety import mask_url_credentials

        pre_masked = mask_url_credentials(str(raw_message or "上游换链失败").strip())
        scrubbed = _URL_SCRUB_RE.sub("[redacted-url]", pre_masked)
        safe_detail = scrubbed[:200] if scrubbed else "上游换链失败"
        super().__init__("DL2_UPSTREAM_FAILED", "上游换链失败", http_status=502, detail=safe_detail)


class Dl2QuarkStreamingUnavailableError(Dl2Error):
    def __init__(self, raw_message: str = "夸克转码直链暂不可用") -> None:
        from app.core.net_safety import mask_url_credentials

        pre_masked = mask_url_credentials(str(raw_message or "夸克转码直链暂不可用").strip())
        scrubbed = _URL_SCRUB_RE.sub("[redacted-url]", pre_masked)
        safe_detail = scrubbed[:240] if scrubbed else "夸克转码直链暂不可用"
        super().__init__(
            "DL2_QUARK_STREAMING_UNAVAILABLE",
            "夸克转码直链暂不可用（已开启严格仅转码模式）",
            http_status=503,
            detail=safe_detail,
        )


class Dl2MasterPlaybackBlockedError(Dl2Error):
    def __init__(self, raw_message: str = "主号已启用仅存储硬隔离策略，且全部播放子号不可用") -> None:
        from app.core.net_safety import mask_url_credentials

        pre_masked = mask_url_credentials(str(raw_message or "主号已启用仅存储硬隔离策略，且全部播放子号不可用").strip())
        scrubbed = _URL_SCRUB_RE.sub("[redacted-url]", pre_masked)
        safe_detail = scrubbed[:240] if scrubbed else "主号已启用仅存储硬隔离策略，且全部播放子号不可用"
        super().__init__(
            "DL2_MASTER_PLAYBACK_BLOCKED",
            "主号已启用仅存储硬隔离策略，且全部播放子号不可用",
            http_status=503,
            detail=safe_detail,
        )


def normalize_dl2_path(raw_path: str, *, decode: bool = True) -> str:
    """P2-2 (M-18): 规范化路径（decode=True 时执行一次 unquote，已解码入口传 decode=False 防双重解码），去掉前导 /，禁止 .. 段。"""
    text = str(raw_path or "")
    decoded = unquote(text) if decode else text
    decoded = decoded.replace("\\", "/")
    parts = [seg for seg in decoded.split("/") if seg != ""]
    if not parts:
        raise Dl2InvalidPathError("文件路径不能为空")
    for seg in parts:
        if seg in (".", ".."):
            raise Dl2InvalidPathError("路径包含非法段（禁止 . 或 ..）")
    return "/".join(parts)


def rel_media_path(file_path: str, base_paths: list[str]) -> str:
    """将网盘绝对文件路径按最长匹配 base_path 裁为相对媒体路径（与 native_cas._rel_media_path 100% 等价）。"""
    norm = "/" + str(file_path or "").strip().strip("/")
    for bp in sorted(base_paths, key=len, reverse=True):
        nb = "/" + str(bp or "").strip().strip("/")
        if nb == "/":
            return norm.lstrip("/")
        if norm.startswith(nb + "/"):
            return norm[len(nb) + 1:].lstrip("/")
    return norm.lstrip("/")


_ANCHOR_PARAM_RE = re.compile(r"^[A-Za-z0-9._:@~-]{1,128}$")
_ANCHOR_SIG_RE = re.compile(r"^[0-9a-f]{16,64}$")


def sanitize_dl2_anchor_param(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text or not _ANCHOR_PARAM_RE.match(text):
        return None
    return text


def resolve_dl2_drive_key(drive_type_or_key: str) -> str:
    raw = str(drive_type_or_key or "").strip().lower()
    if raw in DL2_DRIVE_SPECS:
        return raw
    return str(DL2_DRIVE_TYPE_TO_KEY.get(raw) or raw)


def _get_dl2_anchor_hmac_key(url_token: str | None = None) -> bytes:
    """v2.50.0 (B-01): 派生锚点 HMAC-SHA256 签名密钥（优先绑定 dl2_url_token，为空时派生自本机持久化服务端密钥）。"""
    tok = str(url_token or "").strip()
    server_secret = (
        str(getattr(settings, "jwt_secret_key", "") or "").strip()
        or str(getattr(settings, "internal_runtime_notify_token", "") or "").strip()
        or str(getattr(settings, "credential_encryption_key", "") or "").strip()
        or "cloudautostrm-fallback-anchor-key"
    )
    material = f"dl2-anchor-v1|{tok}|{server_secret}".encode("utf-8")
    return hashlib.sha256(material).digest()


def sign_dl2_anchor(
    *,
    drive_key: str,
    clean_path: str,
    fid: str,
    pick_code: str = "",
    account_id: int = 0,
    file_size: int = 0,
    url_token: str | None = None,
) -> str:
    """v2.50.0 (B-01/B-02/M-03/M-04): 对 (drive, path, aid, fid, pc, sz) 生成 20-hex 截断 HMAC-SHA256 签名。"""
    dkey = resolve_dl2_drive_key(drive_key)
    norm_p = normalize_dl2_path(clean_path, decode=False)
    fid_s = str(fid or "").strip()
    pc_s = str(pick_code or "").strip() if dkey == "115" else ""
    aid_i = max(0, int(account_id or 0))
    sz_i = max(0, int(file_size or 0))
    payload = f"v1|{dkey}|{norm_p}|{aid_i}|{fid_s}|{pc_s}|{sz_i}".encode("utf-8")
    key = _get_dl2_anchor_hmac_key(url_token)
    return hmac.new(key, payload, hashlib.sha256).hexdigest()[:20]


def verify_dl2_anchor(
    *,
    drive_key: str,
    clean_path: str,
    fid: str | None,
    pick_code: str | None = None,
    account_id: int | None = None,
    file_size: int | None = None,
    sig: str | None = None,
    url_token: str | None = None,
) -> tuple[str | None, str, int | None, int, bool]:
    """v2.50.0 (B-01): 严格校验 URL 锚点 HMAC 签名；未签名或任何字段被篡改均静默丢弃并回退 DB 路径查表。

    返回 (verified_fid, verified_pick_code, verified_account_id, verified_size, verified_ok)。
    """
    fid_clean = sanitize_dl2_anchor_param(fid)
    sig_clean = str(sig or "").strip().lower()
    if not fid_clean or not sig_clean or not _ANCHOR_SIG_RE.match(sig_clean):
        return None, "", None, 0, False
    dkey = resolve_dl2_drive_key(drive_key)
    pc_clean = sanitize_dl2_anchor_param(pick_code) or "" if dkey == "115" else ""
    try:
        aid_i = max(0, int(account_id or 0))
    except (TypeError, ValueError):
        return None, "", None, 0, False
    try:
        sz_i = max(0, int(file_size or 0))
    except (TypeError, ValueError):
        return None, "", None, 0, False
    expected = sign_dl2_anchor(
        drive_key=dkey,
        clean_path=clean_path,
        fid=fid_clean,
        pick_code=pc_clean,
        account_id=aid_i,
        file_size=sz_i,
        url_token=url_token,
    )
    if not hmac.compare_digest(sig_clean, expected):
        return None, "", None, 0, False
    return fid_clean, pc_clean, (aid_i if aid_i > 0 else None), sz_i, True


# ---------------------------------------------------------------------------
# 2. 单账号代理规范化与脱敏（原 services/dl2_redirect_parts/pool_cache.py）
# ---------------------------------------------------------------------------

_PROXY_MASK_RE = re.compile(r"^((?:https?|socks(?:4a?|5h?))://)([^/@]+)@", re.I)


def normalize_account_proxy_url(raw: str | None) -> str:
    """校验并规范化单账号独立出口代理 URL（非法或触发 SSRF 时降级返回空串，确保运行时安全）。"""
    return _core_normalize_account_proxy_url(raw)


def mask_proxy_url(raw: str | None) -> str:
    """脱敏代理 URL 中的账密凭据，统一四星 **** 对齐占位符识别，仅保留协议与主机端口。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    return _PROXY_MASK_RE.sub(r"\1****@", text)


# ---------------------------------------------------------------------------
# 3. 反代保留端口与监听地址解析（原 services/dl2_reverse_proxy.py）
# ---------------------------------------------------------------------------

RESERVED_PORTS = frozenset({5115, 8000, 8001})


def parse_proxy_target_listen_addr(target: dict[str, Any]) -> tuple[str, int]:
    """统一解析 proxy_targets 的监听地址与端口：同时兼容 listen_addr（如 ':8097'/'0.0.0.0:8097'）与 listen_port。"""
    if not isinstance(target, dict):
        return "", 0
    if target.get("enabled") is False:
        return "", 0

    host = "0.0.0.0"
    port = 0
    raw_port = target.get("listen_port")
    if raw_port is not None and str(raw_port).strip() != "":
        try:
            port = int(str(raw_port).strip())
        except (TypeError, ValueError):
            port = 0

    raw_addr = str(target.get("listen_addr") or "").strip()
    if port <= 0 and raw_addr:
        if raw_addr.isdigit():
            port = int(raw_addr)
        elif raw_addr.startswith("[") and "]:" in raw_addr:
            h_part, p_part = raw_addr.rsplit("]:", 1)
            host = h_part.lstrip("[").strip() or "::"
            if p_part.strip().isdigit():
                port = int(p_part.strip())
        elif ":" in raw_addr:
            h_part, p_part = raw_addr.rsplit(":", 1)
            host = h_part.strip() or "0.0.0.0"
            if p_part.strip().isdigit():
                port = int(p_part.strip())
    elif raw_addr and ":" in raw_addr:
        h_part = raw_addr.rsplit(":", 1)[0].strip().strip("[]")
        if h_part:
            host = h_part

    return host, port


# ---------------------------------------------------------------------------
# 4. 播放加速配置默认值与归一化（原 services/playback_accel.py）
# ---------------------------------------------------------------------------

DEFAULT_ACCEL_CONFIG: dict[str, Any] = {
    "head_cache_enabled": True,
    "head_cache_mb_per_file": 16,
    "head_cache_max_total_mb": 512,
    "prefetch_chunks": 1,
    "nginx_zero_buffering": True,
}


def normalize_accel_config(raw: dict[str, Any] | None, *, strict: bool = False) -> dict[str, Any]:
    """校验并规范化播放加速配置；strict=True 时严格校验 bool 与整数字段范围（供 backup_restore 与写接口使用）。"""
    if strict and raw is not None and not isinstance(raw, dict):
        raise ValueError("playback_accel_config 必须是 JSON 对象")
    data = dict(raw or {})

    def _parse_bool(key: str, default: bool) -> bool:
        if key not in data or (not strict and data[key] is None):
            return default
        val = data[key]
        if strict:
            if not isinstance(val, bool):
                raise ValueError(f"{key} 必须是布尔值 (true/false)")
            return val
        return bool(val)

    def _parse_int(key: str, default: int, lo: int, hi: int) -> int:
        if key not in data or (not strict and data[key] is None):
            return default
        val = data[key]
        if strict:
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{key} 必须是整数 ({lo}..{hi})")
            if val < lo or val > hi:
                raise ValueError(f"{key} 超出允许范围 ({lo}..{hi})：{val}")
            return val
        try:
            iv = int(val)
        except (TypeError, ValueError):
            iv = default
        return max(lo, min(hi, iv))

    return {
        "head_cache_enabled": _parse_bool("head_cache_enabled", True),
        "head_cache_mb_per_file": _parse_int("head_cache_mb_per_file", 16, 2, 64),
        "head_cache_max_total_mb": _parse_int("head_cache_max_total_mb", 512, 64, 8192),
        "prefetch_chunks": _parse_int("prefetch_chunks", 1, 1, 4),
        "nginx_zero_buffering": _parse_bool("nginx_zero_buffering", True) if strict else True,
    }


# ---------------------------------------------------------------------------
# 5. 首播秒开 / MediaInfo 预探测配置默认值与归一化（原 services/mediainfo_sync.py）
# ---------------------------------------------------------------------------

DEFAULT_PLAYBACK_FIRST_PLAY_CONFIG: dict[str, Any] = {
    "mediainfo_preprobe_enabled": True,
    "max_changed_strm_trigger": 50,
    "max_batch_items": 15,
    "delay_seconds": 10.0,
    "interval_115_seconds": 3.0,
    "interval_other_seconds": 2.0,
    "write_sidecar_json": True,
}


def normalize_playback_first_play_config(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    """规整并校验首播秒开 / 增量 MediaInfo 预探测配置（落 SystemConfig，零迁移）。"""
    out = dict(DEFAULT_PLAYBACK_FIRST_PLAY_CONFIG)
    if raw is None:
        return out
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("playback_first_play_config 必须为 JSON 对象")
        return out

    def _parse_bool(key: str) -> bool:
        if key not in raw:
            return bool(out[key])
        val = raw[key]
        if isinstance(val, bool):
            return val
        if strict:
            raise ValueError(f"playback_first_play_config.{key} 必须为布尔值")
        if isinstance(val, str):
            low = val.strip().lower()
            if low in {"1", "true", "yes", "on"}:
                return True
            if low in {"0", "false", "no", "off"}:
                return False
        return bool(out[key])

    def _parse_int(key: str, lo: int, hi: int) -> int:
        if key not in raw:
            return int(out[key])
        val = raw[key]
        if val is None:
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 不能为空")
            return int(out[key])
        if isinstance(val, bool) or (strict and not isinstance(val, int)):
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为 {lo}-{hi} 之间的整数")
            return int(out[key])
        try:
            iv = int(val)
        except (TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为整数") from exc
            logger.debug("playback_first_play_config invalid int %s=%r: %s", key, val, exc)
            return int(out[key])
        if strict and (iv < lo or iv > hi):
            raise ValueError(f"playback_first_play_config.{key} 必须在 {lo}-{hi} 之间")
        return max(lo, min(hi, iv))

    def _parse_float(key: str, lo: float, hi: float) -> float:
        if key not in raw:
            return float(out[key])
        val = raw[key]
        if val is None:
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 不能为空")
            return float(out[key])
        if isinstance(val, bool) or (strict and not isinstance(val, (int, float))):
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为 {lo}-{hi} 之间的数值")
            return float(out[key])
        try:
            fv = float(val)
        except (TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为数值") from exc
            logger.debug("playback_first_play_config invalid float %s=%r: %s", key, val, exc)
            return float(out[key])
        if not math.isfinite(fv):
            if strict:
                raise ValueError(f"playback_first_play_config.{key} 必须为有限数值")
            return float(out[key])
        if strict and (fv < lo or fv > hi):
            raise ValueError(f"playback_first_play_config.{key} 必须在 {lo}-{hi} 之间")
        return round(max(lo, min(hi, fv)), 2)

    out["mediainfo_preprobe_enabled"] = _parse_bool("mediainfo_preprobe_enabled")
    out["write_sidecar_json"] = _parse_bool("write_sidecar_json")
    out["max_changed_strm_trigger"] = _parse_int("max_changed_strm_trigger", 1, 500)
    out["max_batch_items"] = _parse_int("max_batch_items", 1, 30)
    out["delay_seconds"] = _parse_float("delay_seconds", 0.0, 120.0)
    out["interval_115_seconds"] = _parse_float("interval_115_seconds", 3.0, 30.0)
    out["interval_other_seconds"] = _parse_float("interval_other_seconds", 2.0, 30.0)
    return out
