"""光鸭云盘登录 / 人机校验 / 空目录识别增强（从 `guangya_adapter.py` 抽出）。

为什么单独一个文件：`backend/scripts/structure_ratchet_baseline.json` 把
`extensions/adapters/guangya_adapter.py` 冻结在 1681 行（只许降不许增），而本版要补的
四件事原本都落在该文件里。按仓库既有做法把新增逻辑放进**新文件**（新文件只受 1500 行
硬上限约束），原文件只保留等行数（或更少）的委托调用。

本模块承载：

1. `client_captcha_init` —— 按 `(action, meta)` 签发 `captcha_token`。光鸭的 token 与
   `(action, meta)` 绑定、不可跨步骤复用：`/auth/verification` 要求 meta 绑定校验手机号，
   `/auth/signin` 要求 `meta.username` 等于纯数字手机号。复用同一个 token 会得到
   `400 captcha_invalid: meta.username expect … but got map[phone_number:+86 …]`，
   表现为前端「填验证码后点验证」500。
2. `start_sms_login` —— 面板「添加账号」抽屉走 `POST /api/drive-accounts/auth/sms/start`，
   该路由用 `no_login=True` 构造适配器；适配器若没有 `start_sms_login` 会回退到 `init()`，
   而 no_login 分支不触发短信挑战，于是直接报「该凭据已有效，无需短信重新登录」，用户无法
   完成首次登录。
3. `probe_no_login` —— `init()` 的 `no_login` 不再无条件短路：该标记也被「文件管理 / 选目录」
   这类账号态调用复用（`DatabaseAccountManager(db, no_login=True)`），此时适配器已带 token，
   直接 `return False` 会让 `_ensure_login()` 抛「未登录或 Token 无效」，表现为浏览/选目录 500。
   改为带 token 时只做静默探活，**绝不触发短信登录**。
4. `is_empty_dir_success` —— 光鸭对**空目录**返回 `{"msg": "success", "data": {}}`（无 list 键），
   这是正常的「目录为空」而不是协议漂移。旧实现一律判 `ProtocolDriftError`，导致 lsdir 扫描、
   目录缓存刷新与 STRM 全量同步在遇到任一空目录时整批失败。
5. `sms_signin` —— signin 步骤改用按 `meta.username`（纯数字）单独签发的 token。

依赖方向：本模块用**函数内延迟导入**取 `guangya_adapter` 的纯工具函数，避免与其顶层
import 形成循环。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict

logger = logging.getLogger(__name__)

LIST_KEYS: tuple[str, ...] = ("list", "items", "records", "rows", "fileList", "files")
_SCALAR_TYPES = (int, float, str, bool, type(None))


def _helpers() -> tuple[Any, Any, Any]:
    """延迟取 `guangya_adapter` 的纯工具（避免循环导入）。"""
    from app.extensions.adapters.guangya_adapter import _clean_text, _deep_get, _is_success

    return _clean_text, _deep_get, _is_success


def is_empty_dir_success(payload: Any, data: Any) -> bool:
    """成功响应 + 无列表字段 + `data` 内无复合结构 → 光鸭的空目录（应返回 `[]`）。"""
    _clean_text, _deep_get, _is_success = _helpers()
    if not _is_success(payload) or not isinstance(data, dict):
        return False
    if any(key in data for key in LIST_KEYS):
        return False
    return not any(not isinstance(value, _SCALAR_TYPES) for value in data.values())


def extract_items_strict(payload: Any, extract_data: Any, list_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """严格提取列表字段：缺有效 list 键或类型非 list 抛 ProtocolDriftError，但空目录返回 `[]`。

    光鸭对**空目录**返回 `{"msg": "success", "data": {}}`（无 list 键），那是「目录为空」
    而不是协议漂移；旧实现一律抛错，导致 lsdir 扫描、目录缓存刷新与 STRM 全量同步在遇到
    任一空目录时整批失败。
    """
    from app.extensions.runtime.drive_op import ProtocolDriftError

    data = extract_data(payload)
    if is_empty_dir_success(payload, data):
        return []
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    for key in list_keys:
        holder = data if isinstance(data, dict) else payload
        if isinstance(holder, dict) and key in holder:
            value = holder.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            raise ProtocolDriftError(
                f"光鸭云盘列目录 {key} 类型非 list",
                drive_type="guangya",
                reason="invalid_items_type",
            )
    raise ProtocolDriftError(
        "光鸭云盘列目录响应缺少 list/items/records/rows/fileList/files 列表字段",
        drive_type="guangya",
        reason="missing_items",
    )


def client_captcha_init(client: Any, *, action: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    """按 (action, meta) 签发 captcha_token（匿名请求，不带账号 authorization）。"""
    body: Dict[str, Any] = {
        "client_id": client.CLIENT_ID,
        "action": action,
        "device_id": client.device_id,
        "meta": dict(meta or {}),
    }
    headers = client._account_headers()
    headers["authorization"] = None
    response = client._session.post(
        f"{client.API_ACCOUNT}/shield/captcha/init",
        headers=headers,
        json=body,
        timeout=20,
    )
    response.raise_for_status()
    return response.json()


def captcha_token_for(
    adapter: Any, action: str, meta: Dict[str, Any], *, fallback: str = ""
) -> str:
    """为指定 action 单独申请人机校验 token，失败回退 fallback（保持旧行为不倒退）。"""
    _clean_text, _deep_get, _is_success = _helpers()
    try:
        payload = client_captcha_init(adapter._client, action=action, meta=meta)
    except Exception as exc:  # noqa: BLE001
        logger.info("[guangya] captcha_init failed action=%s: %s", action, exc)
        return fallback
    return _clean_text(_deep_get(payload, "captcha_token", "captchaToken")) or fallback


def start_sms_login(adapter: Any, phone: str = "") -> Dict[str, Any]:
    """发起「手机号 + 短信验证码」登录会话（后续复用既有 send_sms / submit_sms 流程）。"""
    _clean_text, _deep_get, _is_success = _helpers()
    phone_number = _clean_text(phone) or _clean_text(adapter.config.get("phone_number"))
    if not phone_number:
        raise RuntimeError("请先填写光鸭云盘绑定的手机号")
    if phone_number != _clean_text(adapter.config.get("phone_number")):
        adapter.config["phone_number"] = phone_number
    init_result = adapter._client.login_sms_init(phone_number)
    captcha_token = _clean_text(_deep_get(init_result, "captcha_token", "captchaToken"))
    if not captcha_token:
        challenge_url = _clean_text(_deep_get(init_result, "url", "captcha_url"))
        raise RuntimeError("需要先完成人机验证" + (f": {challenge_url}" if challenge_url else ""))
    adapter._auth_state = {
        "method": "sms",
        "phone_number": phone_number,
        "captcha_token": captcha_token,
        "target": "ANY",
    }
    return {
        "mobile": adapter._mask_mobile(phone_number),
        "raw_phone": phone_number,
        "stage": "sms_login",
        "second_mode": "sms",
        "cooldown_seconds": 60,
        "editable_phone": True,
        "show_name": adapter._account_name,
        "hint": "输入光鸭云盘收到的短信验证码即可完成登录。",
    }


def probe_no_login(adapter: Any) -> Any:
    """`no_login=True` 时的静默探活：带 token 就复用，绝不触发短信登录。"""
    _clean_text, _deep_get, _is_success = _helpers()
    info = adapter._try_user_info()
    if info:
        adapter.is_active = True
        adapter.nickname = _clean_text(
            _deep_get(info, "nickname", "nickName", "username", "phoneNumber")
        ) or adapter._account_name
        adapter._sync_runtime_config()
        return info
    if adapter._client.token and adapter._validate_token_via_fs():
        adapter.is_active = True
        adapter.nickname = _clean_text(adapter.config.get("phone_number")) or adapter._account_name
        adapter._sync_runtime_config()
        return {
            "nickname": adapter.nickname,
            "phoneNumber": _clean_text(adapter.config.get("phone_number")),
        }
    return False


def sms_signin(
    adapter: Any,
    sms_code: str,
    verification_token: str,
    phone_number: str,
    captcha_token: str,
) -> Any:
    """signin 步骤：captcha token 必须按 `meta.username`（纯数字）单独签发。"""
    plain_phone = re.sub(r"\D", "", phone_number)
    signin_captcha = captcha_token_for(
        adapter, "POST:/v1/auth/signin", {"username": plain_phone}, fallback=captcha_token
    )
    return adapter._client.login_sms_signin(
        sms_code, verification_token, plain_phone, signin_captcha
    )
