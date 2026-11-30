"""
@input: aiohttp/http 接口, pysilk 语音解码; bot_core 与插件层的调用契约
@output: WechatAPIClient 全接口动态调用能力、显式 auth 探测/唤醒/拉码 helper、30000 类型 AuthKey 生成与 bot_core 兼容方法；媒体下载器统一缓存（引用/重复下载先命中本地磁盘+内存缓存，避免重复走网关）
@position: 微信协议客户端，提供统一动态调用能力与共享登录判定
@auto-doc: Update header and folder INDEX.md when this file changes
"""

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import string
import threading
import time
from random import choice
from typing import Any, Dict, Iterable, Optional, Tuple, Union
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import aiohttp
from loguru import logger
try:
    import pysilk
except Exception:  # 可选依赖：缺失时仅语音转码功能不可用
    pysilk = None
try:
    from pydub import AudioSegment
except Exception:  # 可选依赖：缺失时仅音频转码功能不可用
    AudioSegment = None

from .errors import UserLoggedOut
from .base import WechatAPIClientBase
from . import protocol875


TEXT_VALUE_KEYS = ("string", "String", "str", "Str", "value", "Value", "text", "Text")

KEY_AUTH_KEY_CANDIDATES = ("AuthKey", "auth_key", "Key", "key", "License", "license")
KEY_TOKEN_CANDIDATES = ("TokenKey", "token_key", "tokenKey")
KEY_POLL_CANDIDATES = ("PollKey", "poll_key", "Uuid", "uuid")
KEY_DISPLAY_UUID_CANDIDATES = ("DisplayUuid", "display_uuid", "Uuid", "uuid")
KEY_LOGIN_TX_ID_CANDIDATES = ("LoginTxId", "login_tx_id")
KEY_QR_URL_CANDIDATES = ("QrCodeUrl", "QrUrl", "qr_code_url", "qr_url", "Url", "url")
KEY_UUID_CANDIDATES = ("Uuid", "uuid", "DisplayUuid", "display_uuid")

KEY_WXID_CANDIDATES = ("Wxid", "wxid", "UserName", "user_name", "UserNameStr", "FromUserName")
KEY_STATUS_CANDIDATES = ("Status", "status", "LoginStatus", "login_status", "state", "State")
KEY_LOGIN_BOOL_CANDIDATES = ("IsLogin", "is_login", "LoggedIn", "logged_in", "Status", "status")

KEY_DATA62_CANDIDATES = ("Data62", "data62")
KEY_TICKET_CANDIDATES = ("Ticket", "ticket")

KEY_LOGIN_STATE_CANDIDATES = ("loginState", "LoginState")
KEY_LOGIN_ERRMSG_CANDIDATES = ("loginErrMsg", "LoginErrMsg", "errMsg", "ErrMsg", "message", "Message", "Text", "text")
KEY_EXPIRY_TIME_CANDIDATES = ("expiryTime", "ExpiryTime", "expireTime", "ExpireTime")

KEY_PROFILE_WXID_CANDIDATES = ("UserName", "userName", "Wxid", "wxid")
KEY_PROFILE_NICKNAME_CANDIDATES = ("NickName", "nickName", "nickname")
KEY_PROFILE_ALIAS_CANDIDATES = ("Alias", "alias", "Wechat", "wechat")
KEY_PROFILE_PHONE_CANDIDATES = ("BindMobile", "bindMobile", "Phone", "phone")

KEY_SEND_CLIENT_MSG_ID_CANDIDATES = ("ClientMsgid", "ClientMsgId", "clientMsgId", "client_msg_id")
KEY_SEND_CREATE_TIME_CANDIDATES = ("Createtime", "CreateTime", "createTime", "create_time")
KEY_SEND_NEW_MSG_ID_CANDIDATES = ("NewMsgId", "newMsgId", "new_msg_id")

DEFAULT_VIDEO_THUMB_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAPAAAACgCAIAAAC9uXYyAAABxklEQVR4nO3SQQ3AIADAwDFNiMUbZjBBQtLcKeijY679QcX/OgBuMjQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUgxNiqFJMTQphibF0KQYmhRDk2JoUg41RwLn0Myb+wAAAABJRU5ErkJggg=="
)

INVALID_AUTH_TEXT_MARKERS = (
    "该 key 无效",
    "该key无效",
    "key 无效",
    "key无效",
)

# "该链接不存在/链接不存在" 仅表示无登录会话（未扫码过），不是卡密无效
# wxserver 的 checkLicense 拒绝时返回 "该 key 无效! 请 检查正确性"，与此区分
NO_SESSION_TEXT_MARKERS = (
    "该链接不存在",
    "链接不存在",
    "数据库UserInfo表未找到",
)

ONLINE_LOGIN_TEXT_MARKERS = (
    "在线状态良好",
    "无需唤醒",
    "账号已登录",
    "已登录",
)

# 媒体下载统一缓存：下载结果按 key 落盘（缓存目录），小文件同时进内存，后续引用/重复下载直接命中
MEDIA_MEM_CACHE_MAX_BYTES = 1 * 1024 * 1024  # ≤1MB 进内存缓存；大文件仅落盘
MEDIA_CACHE_FILE_EXT = {"video": ".mp4", "voice": ".silk", "attach": ".bin"}


def _sanitize_cache_key(key: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]", "_", key)


def _extract_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, dict):
        for key in TEXT_VALUE_KEYS:
            candidate = value.get(key)
            if candidate not in (None, ""):
                return str(candidate)
        return default
    return str(value)


def _extract_uuid_from_qr_url(qr_url: str) -> str:
    if not qr_url:
        return ""
    candidate = qr_url
    parsed = urlparse(qr_url)
    query = parse_qs(parsed.query)
    for key in ("url", "u", "q"):
        value = query.get(key, [""])[0]
        if value and "weixin.qq.com/x/" in value:
            candidate = value
            break
    marker = "weixin.qq.com/x/"
    index = candidate.find(marker)
    if index == -1:
        return ""
    value = candidate[index + len(marker) :]
    value = value.split("?", 1)[0].split("&", 1)[0].strip()
    return value


def _extract_auth_keys(payload: Any) -> Iterable[str]:
    items = payload if isinstance(payload, list) else [payload]
    for item in items:
        if isinstance(item, str):
            value = item.strip()
            if value:
                yield value
            continue
        if isinstance(item, dict):
            value = _pick_first(item, KEY_AUTH_KEY_CANDIDATES, "")
            if value:
                yield str(value).strip()


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        if value in (None, ""):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _pick_first(mapping: Dict[str, Any], keys: Iterable[str], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping.get(key) not in (None, ""):
            return mapping.get(key)
    return default


def _looks_like_base64(content: str) -> bool:
    if not content or len(content) % 4 != 0:
        return False
    return True


def _normalize_proxy_value(proxy: Any) -> str:
    if proxy is None:
        return ""

    if isinstance(proxy, str):
        return proxy.strip()

    proxy_ip = getattr(proxy, "ip", "")
    proxy_port = getattr(proxy, "port", "")
    proxy_user = getattr(proxy, "username", "")
    proxy_password = getattr(proxy, "password", "")
    if proxy_ip and proxy_port:
        auth_prefix = f"{proxy_user}:{proxy_password}@" if proxy_user else ""
        return f"socks5://{auth_prefix}{proxy_ip}:{proxy_port}"
    return ""
    try:
        base64.b64decode(content, validate=True)
        return True
    except Exception:
        return False


class OperationGroupProxy:
    def __init__(self, client: "WechatAPIClient", group: str):
        self._client = client
        self._group = group

    def __getattr__(self, action: str):
        async def _caller(body: Optional[Dict[str, Any]] = None, **kwargs: Any):
            method = kwargs.pop("method", None)
            key = kwargs.pop("key", None)
            params = kwargs.pop("params", None)
            raw = kwargs.pop("raw", False)
            payload = body if body is not None else (kwargs if kwargs else None)
            return await self._client.invoke(
                self._group,
                action,
                body=payload,
                method=method,
                key=key,
                params=params,
                raw=raw,
            )

        return _caller


class WechatAPIClient(WechatAPIClientBase):
    DEFAULT_GROUPS = {
        "admin",
        "applet",
        "equipment",
        "favor",
        "finder",
        "friend",
        "group",
        "label",
        "login",
        "message",
        "other",
        "pay",
        "qy",
        "shop",
        "sns",
        "user",
        "ws",
    }

    KNOWN_GET_OPERATIONS = {
        ("login", "checkloginstatus"),
        ("login", "getloginstatus"),
        ("user", "getprofile"),
        ("ws", "getsyncmsg"),
    }


    def __init__(
        self,
        ip: str,
        port: int,
        protocol_version: Optional[str] = None,
        admin_key: str = "",
        ws_url: str = "",
        media_cache_dir: str = "",
    ):
        self.ip = ip
        self.port = port
        self.protocol_version = (protocol_version or "875").lower()

        self.admin_key = admin_key
        self.auth_key = ""
        self.auth_keys: list[str] = []
        self.token_key = ""
        self.poll_key = ""
        self.display_uuid = ""
        self.login_tx_id = ""
        self.data62 = ""
        self.ticket = ""
        self.device_type = ""
        self.device_id = ""

        self.ws_url = ws_url

        self.wxid = ""
        self.nickname = ""
        self.alias = ""
        self.phone = ""

        self.ignore_protect = False
        self.reply_router = None

        self.api_prefix = "/api"
        self._api_prefix = "/api"

        self._operation_map_loaded = False
        self._operation_map: Dict[Tuple[str, str], Tuple[str, str]] = {}
        self._op_map_lock = asyncio.Lock()

        # 媒体下载缓存（引用/重复下载时先命中本地，避免重复走网关）
        self.media_cache_dir = media_cache_dir or os.path.join("admin", "static", "temp", "875", "media")
        self._media_cache_mem: Dict[str, str] = {}
        self._media_cache_lock = threading.Lock()

        # new_msg_id(svrid) -> msg_id 映射，供引用消息按 svrid 反查客户端 msg_id
        self._msg_id_map: Dict[str, str] = {}
        self._msg_id_map_lock = threading.Lock()
        self._msg_id_map_path = os.path.join(os.path.dirname(self.media_cache_dir), "media_msg_id_map.json")
        self._load_msg_id_map()

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        lowered = name.lower()
        if lowered in self.DEFAULT_GROUPS:
            return OperationGroupProxy(self, lowered)
        raise AttributeError(name)

    @property
    def base_url(self) -> str:
        return f"http://{self.ip}:{self.port}"

    def set_reply_router(self, router: Any):
        self.reply_router = router

    def _should_route_via_reply_router(self, wxid: str) -> bool:
        """判断当前消息是否应走 ReplyRouter（多平台适配器队列）。

        约定：
        - 默认平台为 wechat（无前缀/或普通 wxid/chatroom），应直发本客户端；
        - 带前缀的平台（如 wxfilehelper-xxx、tg-xxx、web-xxx）才走 ReplyRouter。
        """
        if not self.reply_router:
            return False
        if not wxid:
            return False
        base_id = wxid[:-9] if str(wxid).endswith("@chatroom") else str(wxid)
        if "-" not in base_id:
            return False
        prefix = base_id.split("-", 1)[0].strip().lower()
        return bool(prefix) and prefix != "wechat"

    def _resolve_active_key(self) -> str:
        # 875：业务接口的 Access Token 必须是「原始卡密」——服务端按卡密查
        # 服务端持久化的设备身份(PERM:<卡密>.Deviceid_str)。拉码响应里的 Uuid
        # 会被填进 poll_key，若让它盖过卡密，协议会为 uuid 建一个无设备绑定的
        # 临时会话 → 微信判「新设备」→ 每次重新扫码都要重新人脸，形成死循环。
        # poll_key/uuid 只用于 CheckQR 的 query uuid 参数，绝不作为认证 key。
        if str(getattr(self, "protocol_version", "") or "") == "875":
            auth = str(getattr(self, "auth_key", "") or "").strip()
            if auth:
                return auth
            keys = getattr(self, "auth_keys", None)
            if isinstance(keys, list) and keys and str(keys[0]).strip():
                return str(keys[0]).strip()
            return str(getattr(self, "admin_key", "") or "").strip()
        return self.token_key or self.poll_key or self.auth_key

    def _resolve_request_key(self, path: str, provided: Optional[str]) -> str:
        """解析请求 key。

        约定：
        - 业务接口优先使用授权码（token_key/poll_key/auth_key），避免误用 admin_key；
        - /admin/* 仅在调用方未显式传 key 时才自动使用 admin_key。
        """
        if provided is not None:
            return provided
        request_path = self._coerce_path(path).lower()
        if request_path.startswith("/admin/"):
            return self.admin_key or ""
        return self._resolve_active_key()

    async def ensure_auth_key(self, exclude_keys: Optional[Iterable[str]] = None) -> str:
        excluded = {str(item or "").strip() for item in (exclude_keys or []) if str(item or "").strip()}

        if self.auth_key and self.auth_key not in excluded:
            return self.auth_key
        if not self.admin_key:
            raise RuntimeError("缺少 admin_key，无法生成 AuthKey")

        if isinstance(self.auth_keys, list):
            self.auth_keys = [
                str(x).strip()
                for x in self.auth_keys
                if str(x).strip() and str(x).strip() not in excluded
            ]
        else:
            self.auth_keys = []
        self.auth_key = ""

        if self.auth_keys:
            self.auth_key = self.auth_keys[0]
            return self.auth_key

        generated = await self.call_path(
            "/admin/GenAuthKey3",
            method="POST",
            key=self.admin_key,
            body={"Type": 30000, "Count": 1},
        )
        for value in _extract_auth_keys(generated):
            if value not in excluded and value not in self.auth_keys:
                self.auth_keys.append(value)

        if self.auth_keys:
            self.auth_key = self.auth_keys[0]
        if not self.auth_key:
            raise RuntimeError("生成 AuthKey 失败")
        return self.auth_key

    @staticmethod
    def _coerce_path(path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            return f"/{path}"
        return path

    def _resolve_request_path(self, path: str) -> str:
        """按协议版本做路径映射替换。

        - 875: 查 ROUTE_MAP_875，未命中自动补 /api 前缀
        """
        if self.protocol_version == "875":
            return protocol875.resolve_875_path(path)
        return path

    def _resolve_request_body(self, path: str, body: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """按协议版本转换请求体。

        875 用扁平参数（ToWxid/Content/Base64），必须在发请求前转换。
        """
        if self.protocol_version == "875":
            return protocol875.to_875_body(path, body)
        return body

    async def _ensure_operation_map(self):
        if self._operation_map_loaded:
            return
        async with self._op_map_lock:
            if self._operation_map_loaded:
                return

            for candidate in ("/docs/swagger.json", "/swagger.json"):
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(f"{self.base_url}{candidate}", timeout=8) as response:
                            if response.status != 200:
                                continue
                            payload = await response.json(content_type=None)
                            paths = payload.get("paths", {})
                            if not isinstance(paths, dict):
                                continue

                            for path, methods in paths.items():
                                if not isinstance(methods, dict):
                                    continue
                                parts = [part for part in str(path).split("/") if part]
                                if len(parts) < 2:
                                    continue
                                group = parts[0].lower()
                                action = parts[1].lower()

                                http_method = ""
                                for method_name in ("get", "post", "put", "patch", "delete"):
                                    if method_name in methods:
                                        http_method = method_name.upper()
                                        break
                                if not http_method:
                                    continue

                                self._operation_map[(group, action)] = (path, http_method)
                except Exception as error:
                    logger.debug("加载 Swagger 失败 {}: {}", candidate, error)

                if self._operation_map:
                    break

            self._operation_map_loaded = True
            if self._operation_map:
                logger.info("WechatAPIClient 已加载 {} 条 Swagger 接口映射", len(self._operation_map))
            else:
                logger.warning("WechatAPIClient 未加载到 Swagger 映射，动态调用将使用路径推断")

    async def _resolve_operation(
        self,
        group: str,
        action: str,
        method: Optional[str] = None,
    ) -> Tuple[str, str]:
        if method:
            return f"/{group}/{action}", method.upper()

        await self._ensure_operation_map()
        key = (group.lower(), action.lower())
        if key in self._operation_map:
            return self._operation_map[key]

        inferred_method = "GET" if key in self.KNOWN_GET_OPERATIONS else "POST"
        return f"/{group}/{action}", inferred_method

    async def request(
        self,
        path: str,
        method: str = "POST",
        body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        key: Optional[str] = None,
        timeout: int = 30,
        raise_for_api_error: bool = True,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        request_method = method.upper().strip()
        headers_arg = headers  # 避免与下方局部变量 headers 重名
        # 875 协议时用映射表替换路径，并转换请求体
        if self.protocol_version == "875":
            request_path = self._resolve_request_path(path)
            body = self._resolve_request_body(path, body)
        else:
            request_path = self._coerce_path(path)
        query: Dict[str, Any] = dict(params or {})

        active_key = self._resolve_request_key(path, key)
        headers: Dict[str, str] = {}
        if self.protocol_version == "875":
            # 875 认证：query authcode + header X-Access-Token（卡密即授权码）
            if active_key:
                query[protocol875.AUTH_QUERY_KEY_875] = active_key
                headers[protocol875.AUTH_HEADER_KEY_875] = active_key
        elif active_key:
            query["key"] = active_key

        # 合并调用方额外 header（如 CheckQR 的 X-QR-Check-Token），调用方优先
        if headers_extra := (headers_arg or {}):
            headers.update(headers_extra)

        self._log_request_preview(request_method, request_path, body)

        request_url = request_path
        if not request_url.startswith("http://") and not request_url.startswith("https://"):
            request_url = f"{self.base_url}{request_path}"

        async with aiohttp.ClientSession() as session:
            if request_method == "GET":
                response = await session.get(request_url, params=query, timeout=timeout, headers=headers or None)
            else:
                response = await session.request(
                    request_method,
                    request_url,
                    params=query,
                    json=body if body is not None else {},
                    timeout=timeout,
                    headers=headers or None,
                )

            content_type = response.headers.get("Content-Type", "")
            if "application/json" in content_type or "json" in content_type:
                payload = await response.json(content_type=None)
            else:
                payload = await response.text()

        if isinstance(payload, dict):
            self._log_response_preview(request_method, request_path, payload)
            if raise_for_api_error:
                code = payload.get("Code")
                text = payload.get("Text") or payload.get("Message") or payload.get("message") or ""
                success_flag = payload.get("Success")

                # 875 实测成功返回 Code:1（见 REPORT-875.md 第六节），
                # 因此 875 分支接受 Code in (0, 1, 200)，避免把成功判为失败
                if self.protocol_version == "875":
                    _ok_codes = (None, 0, 1, 200)
                else:
                    _ok_codes = (None, 0, 200)
                if code not in _ok_codes:
                    raise RuntimeError(text or f"协议接口请求失败: Code={code}")

                if success_flag is False:
                    # 协议 quirk：部分网关接口（如 /message/SendCdnDownload）返回 Code=200、
                    # Data 有实际内容，但 Success=false。此时不应视为失败，否则会把已拿到的数据丢掉。
                    if self._has_usable_data(payload):
                        logger.warning(
                            "WechatAPIClient 接口 Success=false 但 Data 非空(协议 quirk，按成功处理): path={} text={}",
                            request_path,
                            text,
                        )
                    elif self._is_send_related_path(request_path):
                        if self._looks_like_send_ack(payload):
                            logger.warning(
                                "WechatAPIClient 发送接口 Success=false 但有发送回执(可能协议 quirk): path={} text={}",
                                request_path,
                                text,
                            )
                        else:
                            raise RuntimeError(
                                text or f"协议发送失败: path={request_path} Success=false 无回执"
                            )
                    else:
                        raise RuntimeError(
                            text or f"协议接口请求失败: path={request_path} Success=false"
                        )
        elif self._is_send_related_path(request_path):
            text_preview = str(payload).strip().replace("\n", " ")
            logger.warning(
                "WechatAPIClient 响应: {} {} 非JSON payload={}",
                request_method,
                request_path,
                text_preview[:200],
            )
        return payload

    @staticmethod
    def _has_usable_data(payload: Any) -> bool:
        """判断响应体里是否带有可用的业务数据。

        用于兜住「Code=200 + Data 有内容 + Success=false」这类协议 quirk，
        避免误判为失败把已返回的数据丢掉。
        """
        if not isinstance(payload, dict):
            return False
        data = payload.get("Data")
        if data is None:
            return False
        if isinstance(data, dict):
            if not data:
                return False
            # 只有显式错误码（非 0）才算真失败
            ret_code = data.get("RetCode") or data.get("ret") or data.get("Code")
            if isinstance(ret_code, (int, str)) and str(ret_code).strip() not in ("", "0"):
                try:
                    if int(ret_code) != 0:
                        return False
                except (TypeError, ValueError):
                    return False
            return True
        if isinstance(data, (list, str, bytes, bytearray)):
            return len(data) > 0
        return True

    @staticmethod
    def _is_send_related_path(path: str) -> bool:
        if not path:
            return False
        lowered = path.lower()
        if lowered.startswith("/message/"):
            return any(
                token in lowered
                for token in (
                    "sendtextmessage",
                    "sendimagemessage",
                    "sendimagenewmessage",
                    "sendvoice",
                    "cdnuploadvideo",
                    "sendappmessage",
                    "sharecardmessage",
                    "sendemojimessage",
                    "forward",
                    "groupmassmsg",
                )
            )
        return lowered.startswith("/other/uploadappattach")

    def _log_request_preview(self, method: str, path: str, body: Optional[Dict[str, Any]]) -> None:
        if not self._is_send_related_path(path):
            return

        receiver = ""
        msg_type = ""
        if isinstance(body, dict):
            if isinstance(body.get("MsgItem"), list) and body["MsgItem"]:
                item = body["MsgItem"][0] if isinstance(body["MsgItem"][0], dict) else {}
                receiver = str(item.get("ToUserName") or "")
                msg_type = str(item.get("MsgType") or "")
            elif isinstance(body.get("AppList"), list) and body["AppList"]:
                item = body["AppList"][0] if isinstance(body["AppList"][0], dict) else {}
                receiver = str(item.get("ToUserName") or "")
                msg_type = f"app:{item.get('ContentType')}"
            elif isinstance(body.get("EmojiList"), list) and body["EmojiList"]:
                item = body["EmojiList"][0] if isinstance(body["EmojiList"][0], dict) else {}
                receiver = str(item.get("ToUserName") or "")
                msg_type = "emoji"
            else:
                receiver = str(body.get("ToUserName") or "")

        logger.info("WechatAPIClient 请求: {} {} to={} type={}", method, path, receiver, msg_type)

    def _log_response_preview(self, method: str, path: str, payload: Dict[str, Any]) -> None:
        if not self._is_send_related_path(path):
            return

        code = payload.get("Code")
        text = payload.get("Text") or payload.get("Message") or ""
        success_flag = payload.get("Success")
        data = payload.get("Data")
        send_success = None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            send_success = data[0].get("isSendSuccess")

        logger.info(
            "WechatAPIClient 响应: {} {} code={} success={} isSendSuccess={} text={}",
            method,
            path,
            code,
            success_flag,
            send_success,
            str(text)[:120],
        )

    async def call_path(
        self,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        method: str = "POST",
        key: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        raw: bool = False,
    ) -> Any:
        payload = await self.request(path, method=method, body=body, params=params, key=key)
        if raw:
            return payload
        if isinstance(payload, dict) and "Data" in payload:
            return payload.get("Data")
        return payload

    async def invoke(
        self,
        group: str,
        action: str,
        body: Optional[Dict[str, Any]] = None,
        method: Optional[str] = None,
        key: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        raw: bool = False,
    ) -> Any:
        path, request_method = await self._resolve_operation(group, action, method)
        return await self.call_path(
            path,
            body=body,
            method=request_method,
            key=key,
            params=params,
            raw=raw,
        )

    @staticmethod
    def create_device_name() -> str:
        first_names = [
            "Oliver", "Emma", "Liam", "Ava", "Noah", "Sophia", "Elijah", "Isabella",
            "James", "Mia", "William", "Amelia", "Benjamin", "Harper", "Lucas", "Evelyn",
        ]
        last_names = [
            "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis",
            "Rodriguez", "Martinez", "Wilson", "Anderson", "Taylor", "Moore", "Jackson", "Martin",
        ]
        return choice(first_names) + " " + choice(last_names) + "'s Pad"

    @staticmethod
    def create_device_id(seed: str = "") -> str:
        value = seed or "".join(choice(string.ascii_letters) for _ in range(15))
        md5_hash = hashlib.md5(value.encode()).hexdigest()
        return "49" + md5_hash[2:]

    def _sync_key_from_url(self, url: str):
        if not url:
            return
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        key = query.get("key", [""])[0]
        if key and not self.token_key:
            self.token_key = key

    def set_active_auth_key(self, auth_key: str, *, promote: bool = True) -> str:
        value = str(auth_key or "").strip()
        if not value:
            return ""

        existing = self.auth_keys if isinstance(self.auth_keys, list) else []
        ordered = [value, *existing] if promote else [*existing, value]
        normalized: list[str] = []
        seen = set()
        for candidate in ordered:
            text = str(candidate or "").strip()
            if not text or text in seen:
                continue
            seen.add(text)
            normalized.append(text)

        self.auth_keys = normalized
        self.auth_key = value
        return value

    def remove_auth_keys(self, auth_keys: Iterable[str]) -> list[str]:
        removed = {str(item or "").strip() for item in auth_keys if str(item or "").strip()}
        existing = self.auth_keys if isinstance(self.auth_keys, list) else []
        self.auth_keys = [str(item).strip() for item in existing if str(item).strip() and str(item).strip() not in removed]
        if str(self.auth_key or "").strip() in removed:
            self.auth_key = self.auth_keys[0] if self.auth_keys else ""
        return list(self.auth_keys)

    def clear_login_session_cache(self) -> None:
        self.token_key = ""
        self.poll_key = ""
        self.display_uuid = ""
        self.login_tx_id = ""
        self.data62 = ""
        self.ticket = ""

    def _append_key_to_ws_url(self, ws_url: str, key: str) -> str:
        parsed = urlparse(ws_url)
        query = parse_qs(parsed.query)
        if key and "key" not in query:
            query["key"] = [key]
        new_query = urlencode({k: v[-1] if isinstance(v, list) else v for k, v in query.items()})
        return urlunparse(parsed._replace(query=new_query))

    async def is_running(self) -> bool:
        try:
            async with aiohttp.ClientSession() as session:
                response = await session.get(f"{self.base_url}/docs", timeout=5)
            return response.status == 200
        except Exception:
            return False

    @staticmethod
    def _extract_login_response_text(payload: Any) -> str:
        if not isinstance(payload, dict):
            return str(payload or "").strip()

        parts = [
            _extract_text(payload.get("Text"), "").strip(),
            _extract_text(payload.get("Message"), "").strip(),
            _extract_text(payload.get("message"), "").strip(),
        ]
        data = payload.get("Data") if isinstance(payload.get("Data"), dict) else {}
        if data:
            for key in KEY_LOGIN_ERRMSG_CANDIDATES:
                value = _extract_text(data.get(key), "").strip()
                if value:
                    parts.append(value)

        return " ".join(part for part in parts if part).strip()

    @classmethod
    def is_invalid_auth_response(cls, payload: Any) -> bool:
        text = cls._extract_login_response_text(payload)
        if not text:
            return False
        lowered = text.lower()
        return any(marker in text or marker in lowered for marker in INVALID_AUTH_TEXT_MARKERS)

    @classmethod
    def _has_online_login_hint(cls, payload: Any) -> bool:
        text = cls._extract_login_response_text(payload)
        if not text:
            return False
        lowered = text.lower()
        return any(marker in text or marker in lowered for marker in ONLINE_LOGIN_TEXT_MARKERS) or "online" in lowered

    def _summarize_login_status(
        self,
        payload: Any,
        *,
        request_key: str,
        expected_wxid: Optional[str] = None,
    ) -> Dict[str, Any]:
        data = payload.get("Data") if isinstance(payload, dict) and isinstance(payload.get("Data"), dict) else {}
        text = self._extract_login_response_text(payload)
        code = _safe_int(payload.get("Code") if isinstance(payload, dict) else 0, 0)
        wxid = _extract_text(_pick_first(data, KEY_WXID_CANDIDATES, ""), "").strip()
        login_state = _safe_int(_pick_first(data, KEY_LOGIN_STATE_CANDIDATES, 0), 0)
        raw_status = _pick_first(data, KEY_STATUS_CANDIDATES, "")
        status_text = str(raw_status or "").strip().lower()
        login_flag = _pick_first(data, KEY_LOGIN_BOOL_CANDIDATES, False)
        expiry_time = _extract_text(_pick_first(data, KEY_EXPIRY_TIME_CANDIDATES, ""), "").strip()

        invalid = self.is_invalid_auth_response(payload)
        online = False
        if not invalid:
            if login_state in {1, 2, 200, 201}:
                online = True
            elif isinstance(login_flag, (int, float)) and int(login_flag) in {1, 2, 200, 201}:
                online = True
            elif status_text in {"online", "loggedin", "logged_in"}:
                online = True
            elif bool(login_flag) or bool(wxid):
                online = True
            elif self._has_online_login_hint(payload):
                online = True

        wxid_mismatch = bool(expected_wxid and wxid and str(expected_wxid).strip() != wxid)
        if wxid_mismatch:
            online = False

        return {
            "key": str(request_key or "").strip(),
            "code": code,
            "text": text,
            "payload": payload if isinstance(payload, dict) else {},
            "data": data,
            "wxid": wxid,
            "expiry_time": expiry_time,
            "login_state": login_state,
            "invalid": invalid,
            "valid": bool(request_key) and not invalid,
            "online": online,
            "wxid_mismatch": wxid_mismatch,
        }

    def _apply_login_material_from_payload(
        self,
        payload: Any,
        *,
        auth_key: str = "",
        device_name: str = "",
        device_id: str = "",
    ) -> Dict[str, Any]:
        top = payload if isinstance(payload, dict) else {}
        data = top.get("Data") if isinstance(top.get("Data"), dict) else {}

        auth_key_value = _extract_text(
            _pick_first(data, KEY_AUTH_KEY_CANDIDATES, "") or _pick_first(top, KEY_AUTH_KEY_CANDIDATES, ""),
            "",
        ).strip() or str(auth_key or "").strip()
        if auth_key_value:
            self.set_active_auth_key(auth_key_value)

        token_key = _extract_text(
            _pick_first(data, KEY_TOKEN_CANDIDATES, "") or _pick_first(top, KEY_TOKEN_CANDIDATES, ""),
            "",
        ).strip()
        poll_key = _extract_text(
            _pick_first(data, KEY_POLL_CANDIDATES, "") or _pick_first(top, KEY_POLL_CANDIDATES, ""),
            "",
        ).strip()
        display_uuid = _extract_text(
            _pick_first(data, KEY_DISPLAY_UUID_CANDIDATES, "") or _pick_first(top, KEY_DISPLAY_UUID_CANDIDATES, ""),
            "",
        ).strip()
        login_tx_id = _extract_text(
            _pick_first(data, KEY_LOGIN_TX_ID_CANDIDATES, "") or _pick_first(top, KEY_LOGIN_TX_ID_CANDIDATES, ""),
            "",
        ).strip()
        qr_url = _extract_text(
            _pick_first(data, KEY_QR_URL_CANDIDATES, "") or _pick_first(top, KEY_QR_URL_CANDIDATES, ""),
            "",
        ).strip()
        uuid = _extract_text(
            _pick_first(data, KEY_UUID_CANDIDATES, "") or _pick_first(top, KEY_UUID_CANDIDATES, ""),
            "",
        ).strip() or _extract_uuid_from_qr_url(qr_url)
        data62 = _extract_text(
            _pick_first(top, KEY_DATA62_CANDIDATES, "") or _pick_first(data, KEY_DATA62_CANDIDATES, ""),
            "",
        ).strip()
        ticket = _extract_text(
            _pick_first(top, KEY_TICKET_CANDIDATES, "") or _pick_first(data, KEY_TICKET_CANDIDATES, ""),
            "",
        ).strip()
        wxid = _extract_text(_pick_first(data, KEY_WXID_CANDIDATES, ""), "").strip()

        if token_key:
            self.token_key = token_key
        if poll_key:
            self.poll_key = poll_key
        elif uuid and not self.poll_key:
            self.poll_key = uuid
        elif auth_key_value and not self.poll_key:
            self.poll_key = auth_key_value

        if display_uuid:
            self.display_uuid = display_uuid
        elif uuid:
            self.display_uuid = uuid
        if login_tx_id:
            self.login_tx_id = login_tx_id
        if data62:
            self.data62 = data62
        if ticket:
            self.ticket = ticket
        if wxid:
            self.wxid = wxid
        if device_id:
            self.device_id = str(device_id)
        if device_name:
            requested_device = str(device_name).strip().lower()
            self.device_type = "mac" if requested_device == "mac" else "ipad"
        if qr_url:
            self._sync_key_from_url(qr_url)

        return {
            "auth_key": auth_key_value,
            "token_key": self.token_key,
            "poll_key": self.poll_key,
            "display_uuid": self.display_uuid,
            "login_tx_id": self.login_tx_id,
            "data62": self.data62,
            "ticket": self.ticket,
            "wxid": self.wxid,
            "uuid": uuid,
            "qrcode_url": qr_url,
            "device_type": self.device_type,
            "device_id": self.device_id,
        }

    async def probe_login_key(self, key: str, wxid: Optional[str] = None) -> Dict[str, Any]:
        request_key = str(key or "").strip()
        if not request_key:
            return {
                "key": "",
                "code": 0,
                "text": "缺少登录 key",
                "payload": {},
                "data": {},
                "wxid": "",
                "expiry_time": "",
                "login_state": 0,
                "invalid": False,
                "valid": False,
                "online": False,
                "wxid_mismatch": False,
                "error": "缺少登录 key",
            }

        try:
            response = await self.request(
                "/login/GetLoginStatus",
                method="GET",
                key=request_key,
                raise_for_api_error=False,
            )
        except Exception as error:
            return {
                "key": request_key,
                "code": 0,
                "text": str(error),
                "payload": {},
                "data": {},
                "wxid": "",
                "expiry_time": "",
                "login_state": 0,
                "invalid": False,
                "valid": False,
                "online": False,
                "wxid_mismatch": False,
                "error": str(error),
            }

        summary = self._summarize_login_status(response, request_key=request_key, expected_wxid=wxid)
        if summary["wxid"]:
            self.wxid = summary["wxid"]
        return summary

    async def wake_up_with_auth(
        self,
        auth_key: str,
        *,
        device_name: str = "",
        device_id: str = "",
    ) -> Dict[str, Any]:
        request_key = self.set_active_auth_key(auth_key)
        if not request_key:
            return {
                "key": "",
                "code": 0,
                "text": "缺少 auth_key",
                "payload": {},
                "invalid": False,
                "valid": False,
                "online": False,
                "error": "缺少 auth_key",
            }

        login_device = "mac" if str(device_name or self.device_type or "").strip().lower() == "mac" else "ipad"
        payload = {"IpadOrmac": login_device, "Check": False}

        try:
            response = await self.request(
                "/login/WakeUpLogin",
                method="POST",
                body=payload,
                key=request_key,
                raise_for_api_error=False,
            )
        except Exception as error:
            return {
                "key": request_key,
                "code": 0,
                "text": str(error),
                "payload": {},
                "invalid": False,
                "valid": False,
                "online": False,
                "error": str(error),
            }

        state = self._apply_login_material_from_payload(
            response,
            auth_key=request_key,
            device_name=login_device,
            device_id=device_id,
        )
        summary = self._summarize_login_status(response, request_key=request_key)
        summary.update(state)
        return summary

    async def get_qr_code_with_auth(
        self,
        auth_key: str,
        *,
        device_name: str,
        device_id: str = "",
        proxy: Any = None,
        print_qr: bool = False,
    ) -> Dict[str, Any]:
        request_key = self.set_active_auth_key(auth_key)
        if not request_key:
            return {
                "ok": False,
                "key": "",
                "code": 0,
                "text": "缺少 auth_key",
                "payload": {},
                "invalid": False,
                "valid": False,
                "online": False,
                "error": "缺少 auth_key",
            }

        proxy_value = _normalize_proxy_value(proxy) or _normalize_proxy_value(getattr(self, "login_qrcode_proxy", ""))
        login_device = "mac" if str(device_name or "").strip().lower() == "mac" else "ipad"
        payload = {"IpadOrmac": login_device, "Check": False}
        if proxy_value:
            payload["Proxy"] = proxy_value


        # 875：按设备类型路由到对应拉码接口（官方 18 个 GetQR* 端点，接口区分而非参数区分）
        # 设备 → 端点映射（依据 swagger /Login/*）
        if self.protocol_version == "875":
            _dev = str(device_name or "").strip().lower()
            qr_endpoint_875 = {
                # 默认 / iPad
                "ipad": "/api/Login/GetQR",
                "ipad_oversea": "/api/Login/GetQR_oversea",
                "ipadx": "/api/Login/GetQRx",
                "ipadx_oversea": "/api/Login/GetQRx_oversea",
                "ipad862": "/api/Login/GetLoginQRCode862",
                # Mac
                "mac": "/api/Login/GetQRMac",
                "mac_oversea": "/api/Login/GetQRMac_oversea",
                # Pad / 安卓平板
                "pad": "/api/Login/GetQRPad",
                "androidpad": "/api/Login/GetQRPad",
                "padx": "/api/Login/GetQRPadx",
                "padcloud": "/api/Login/GetQRPadCloud",
                "padppmt": "/api/Login/GetQRPadPPMT",
                # Windows
                "win": "/api/Login/GetQRWin",
                "winuwp": "/api/Login/GetQRWinUwp",
                "winunified": "/api/Login/GetQRWinUnified",
                # 手表
                "watch": "/api/Login/GetQRWatch",
                # 鸿蒙
                "harmony": "/api/Login/HarmonyLoginApi",
            }.get(_dev)
            if qr_endpoint_875:
                qr_path = qr_endpoint_875
            # 875 body：官方 Login.GetQRReq = {DeviceName, oversea, Proxy}
            payload = {
                "DeviceName": str(device_name or "iPad").strip(),
                "oversea": False,
            }
            if proxy_value:
                payload["Proxy"] = proxy_value
            login_device = _dev or "ipad"

        try:
            response = await self.request(
                qr_path,
                method="POST",
                body=payload,
                key=request_key,
                raise_for_api_error=False,
            )
        except Exception as error:
            return {
                "ok": False,
                "key": request_key,
                "code": 0,
                "text": str(error),
                "payload": {},
                "invalid": False,
                "valid": False,
                "online": False,
                "error": str(error),
            }

        state = self._apply_login_material_from_payload(
            response,
            auth_key=request_key,
            device_name=login_device,
            device_id=device_id,
        )
        summary = self._summarize_login_status(response, request_key=request_key)
        qr_url = state.get("qrcode_url", "")
        uuid = state.get("uuid", "")

        if print_qr and qr_url:
            logger.info("二维码链接: {}", qr_url)

        summary.update(state)
        summary.update(
            {
                "ok": bool(qr_url or uuid),
                "qrcode_url": qr_url,
                "uuid": uuid,
                "login_mode": login_device,
            }
        )
        return summary

    async def get_qr_code(
        self,
        device_name: str,
        device_id: str = "",
        proxy: Any = None,
        print_qr: bool = False,
    ) -> Tuple[str, str]:
        auth_key = await self.ensure_auth_key()
        result = await self.get_qr_code_with_auth(
            auth_key,
            device_name=device_name,
            device_id=device_id,
            proxy=proxy,
            print_qr=print_qr,
        )
        if result.get("ok"):
            return str(result.get("uuid", "")), str(result.get("qrcode_url", ""))
        raise RuntimeError(str(result.get("text") or "获取二维码失败"))

    async def check_login_uuid(self, uuid: str, device_id: str = "") -> Tuple[bool, Union[Dict[str, Any], int, str]]:
        check_key = self.token_key or self.poll_key or self.auth_key or uuid
        if not check_key:
            return False, "缺少登录 Key"

        try:
            response = await self.request(
                "/login/CheckLoginStatus",
                method="GET",
                key=str(check_key),
            )
        except Exception as error:
            return False, str(error)

        ticket = _pick_first(response, KEY_TICKET_CANDIDATES, "")
        if ticket:
            self.ticket = str(ticket)

        data = response.get("Data", {}) if isinstance(response, dict) else {}
        if not isinstance(data, dict):
            data = {}

        login_wxid = _pick_first(data, KEY_WXID_CANDIDATES, "")

        status_code = _safe_int(_pick_first(data, KEY_STATUS_CANDIDATES, 0), 0)
        is_logged = bool(login_wxid) or status_code in {1, 2, 200, 201}

        key_from_data = _pick_first(data, KEY_TOKEN_CANDIDATES, "")
        if key_from_data:
            self.token_key = str(key_from_data)

        if login_wxid:
            self.wxid = str(login_wxid)

        if device_id:
            self.device_id = device_id

        merged: Dict[str, Any] = dict(data)
        if self.data62 and "data62" not in merged and "Data62" not in merged:
            merged["data62"] = self.data62
        if self.ticket and "ticket" not in merged and "Ticket" not in merged:
            merged["ticket"] = self.ticket
        return is_logged, merged if merged else data if data else response

    async def verify_code(self, code: str, *, data62: str = "", ticket: str = "", key: str = "") -> Dict[str, Any]:
        payload = {
            "code": str(code or "").strip(),
            "data62": str(data62 or self.data62 or "").strip(),
            "ticket": str(ticket or self.ticket or "").strip(),
        }
        active_key = key or self.token_key or self.poll_key or self.auth_key
        return await self.request("/login/VerifyCode", method="POST", body=payload, key=active_key)

    # ==================== 875 协议专用方法 ====================

    async def check_qr_875(self, uuid: str, check_token: str = "") -> Dict[str, Any]:
        """875 协议：查询二维码扫码状态。

        官方规范：POST /api/Login/CheckQR
          - query:  uuid（必填）、check_token（可选）
          - header: X-QR-Check-Token（可选，优先放这里）
        ⚠️ 官方是 POST（beego 按方法匹配），用 GET 会 405/404 导致扫码轮询失效。

        返回统一结构：{"status": int, "wxid": str, "nickname": str,
                       "message": str, "ok": bool, "raw": dict}
        """
        params: Dict[str, Any] = {"uuid": str(uuid or "")}
        extra_headers: Dict[str, str] = {}
        if check_token:
            # 官方支持 header 与 query 两种方式，header 为官方推荐位
            extra_headers["X-QR-Check-Token"] = str(check_token)
            params["check_token"] = check_token

        try:
            # CheckQR 必须用「取码时同一个 Access Token」= 原始卡密。
            # 拉码后 poll_key 会被设成 uuid，_resolve_active_key() 优先 poll_key
            # 会把 uuid 当卡密发出去 → 协议回「授权码已停用」并丢弃验证会话。
            check_key = str(getattr(self, "admin_key", "") or "").strip()
            if not check_key and isinstance(getattr(self, "auth_keys", None), list) and self.auth_keys:
                check_key = str(self.auth_keys[0])
            response = await self.request(
                "/login/CheckLoginStatus",
                method="POST",
                params=params,
                headers=extra_headers or None,
                key=check_key or None,
                raise_for_api_error=False,
            )
        except Exception as error:
            return {"status": -1, "wxid": "", "nickname": "", "message": str(error), "ok": False, "raw": {}}

        parsed = protocol875.parse_875_login_status(response)
        parsed["raw"] = response if isinstance(response, dict) else {}

        # 登录成功时落库 wxid / nickname
        if parsed.get("ok"):
            if parsed.get("wxid"):
                self.wxid = parsed["wxid"]
            if parsed.get("nickname"):
                self.nickname = parsed["nickname"]

        return parsed

    async def awaken_875(self) -> bool:
        """875 免扫码唤醒（POST /api/Login/Awaken）。

        服务端用会话内持久化的 Deviceid_str 唤醒已登录的扫码会话，
        客户端只需 X-Access-Token（卡密），不需要传设备码。
        """
        try:
            response = await self.request(
                "/login/WakeUpLogin", method="POST", raise_for_api_error=False
            )
        except Exception as exc:
            logger.debug("875 免扫码唤醒失败: {}", exc)
            return False
        if not isinstance(response, dict):
            return False
        ok = response.get("Success") is True or response.get("Code") == 0
        if ok:
            logger.info("875 免扫码唤醒成功: {}", str(response.get("Message") or "")[:40])
        else:
            logger.debug("875 免扫码唤醒未成功: {}", str(response.get("Message") or "")[:80])
        return ok

    async def fetch_login_device_id_875(self) -> str:
        """875：登录成功后从协议状态/缓存接口取回真实设备码（Deviceid_str）。

        协议会话的设备码由服务端 persistent_device_seed 持久化，与客户端
        本地 seed 推算值不同。/api/Login/Get62Data 返回 NSKeyedArchiver 的
        bplist(hex)，解出 49 开头的真实设备码，用于校准唤醒/二次登录所用
        device_id，避免被判「新设备」。取不到返回空串，调用方保留原值。
        """
        try:
            response = await self.request(
                "/login/Get62Data", method="POST", raise_for_api_error=False
            )
        except Exception as exc:
            logger.debug("875 取回设备码失败: {}", exc)
            return ""
        if not isinstance(response, dict):
            return ""
        data = response.get("Data")
        if not isinstance(data, str) or not data:
            return ""
        import binascii
        try:
            raw = binascii.unhexlify(data)
        except Exception:
            return ""
        try:
            import plistlib
            pl = plistlib.loads(raw)
            for obj in (pl.get("$objects", []) if isinstance(pl, dict) else []):
                if isinstance(obj, str) and re.fullmatch(r"49[0-9a-f]{30}", obj):
                    return obj
        except Exception:
            pass
        m = re.search(rb"49[0-9a-f]{30}", raw)
        return m.group(0).decode() if m else ""

    async def get_login_status_875(self, wxid: str = "") -> Dict[str, Any]:
        """875 协议：查询当前卡密的登录状态（/api/Login/GetLoginStatus）。

        返回统一结构：
          {"online": bool, "wxid": str, "nickname": str, "message": str, "raw": dict}
        """
        # 875 的 GET query 不接受 bool（会报 "Invalid variable type"），统一转字符串
        params: Dict[str, Any] = {"autoLogin": "true"}
        if wxid:
            params["wxid"] = wxid

        try:
            response = await self.request(
                "/login/GetLoginStatus",
                method="GET",
                params=params,
                raise_for_api_error=False,
            )
        except Exception as error:
            return {"online": False, "wxid": "", "nickname": "", "message": str(error), "raw": {}}

        parsed = protocol875.parse_875_login_status(response)
        parsed["online"] = bool(parsed.get("ok"))
        parsed["raw"] = response if isinstance(response, dict) else {}
        # 真活判据：online/sessionReady 是缓存登录态（服务端掉线后仍 True，假在线）。
        # live 只认「心跳确凿在跑」或「最近确实心跳成功过且未超时」。
        # 注意：不能用 fails==0 兜底——协议重启后台账归零
        # (running=False/lastSuccessAt=0/fails=0) 会被误判成 live=True，
        # 又变成假在线。宁可短暂判离线，也不误报在线。
        raw_data = parsed["raw"].get("Data") if isinstance(parsed["raw"], dict) else {}
        hb = raw_data.get("heartbeatStatus") if isinstance(raw_data, dict) else None
        hb = hb if isinstance(hb, dict) else {}
        stale_sec = 300
        last_ok = _safe_int(hb.get("lastSuccessAt"), 0)
        parsed["live"] = bool(
            hb.get("running")
            or (last_ok > 0 and (time.time() - last_ok) <= stale_sec)
        )
        parsed["heartbeat"] = hb

        if parsed.get("wxid"):
            self.wxid = parsed["wxid"]
        if parsed.get("nickname"):
            self.nickname = parsed["nickname"]

        return parsed

    async def heartbeat_875(self) -> bool:
        """875 协议：心跳保活（/api/Login/HeartBeat，POST + authcode）。"""
        try:
            response = await self.request(
                "/login/HeartBeat",
                method="POST",
                raise_for_api_error=False,
            )
        except Exception:
            return False

        if not isinstance(response, dict):
            return False

        # 875 心跳成功：Success=true 或 Code=0/200
        code = response.get("Code")
        success = response.get("Success")
        if success is True:
            return True
        return code in (None, 0, 200)

    async def get_websocket_ticket_875(self) -> str:
        """875 协议：换取 WebSocket 短时票据（用于收消息）。

        调用 /api/Runtime/WebSocketTicket，返回 ticket 字符串。
        未扫码登录时 875 返回 SESSION_NOT_READY，此时返回空串。
        """
        try:
            response = await self.request(
                "/runtime/WebSocketTicket",
                method="POST",
                raise_for_api_error=False,
            )
        except Exception:
            return ""

        if not isinstance(response, dict):
            return ""

        data = response.get("Data")
        if isinstance(data, dict):
            ticket = data.get("ticket") or data.get("Ticket") or ""
            if ticket:
                self.ticket = str(ticket)
                return str(ticket)

        # 未就绪（SESSION_NOT_READY）时静默返回空串
        return ""

    async def ensure_newinit_875(self, max_retries: int = 3, retry_delay: float = 3.0) -> bool:
        """875 协议：确保会话已完成 newinit（AutoHeartBeat 的硬性前置）。

        协议登录成功后会话停在 auto_authenticated 中间态，必须先调 Newinit
        完成初始化，AutoHeartBeat/HeartBeat/Msg/Sync 才可用。原适配器只调
        AutoHeartBeat 而漏了这一步，导致心跳起不来、判掉线、收不到消息。
        Newinit 偶发 UPSTREAM_REQUEST_FAILED（上游抖动），故带重试。
        返回 True=已就绪（本次成功或状态已就绪），False=多次重试仍失败。
        """
        for attempt in range(1, max_retries + 1):
            try:
                resp = await self.newinit_875()
            except Exception as e:
                logger.warning("875 ensure_newinit 异常(第{}/{}次): {}", attempt, max_retries, e)
                resp = {}
            if isinstance(resp, dict):
                code = resp.get("Code")
                success = resp.get("Success")
                cv = str(resp.get("CodeValue") or "")
                # 成功：Code=0/1 或 Success=true
                if success is True or code in (0, 1, 200):
                    logger.info("875 newinit 完成(第{}次)", attempt)
                    return True
                # 已经初始化过：某些协议版本会报 ALREADY/已完成，视为就绪
                if "ALREADY" in cv.upper() or "已完成" in str(resp.get("Message") or ""):
                    return True
                msg = str(resp.get("Message") or "")
                logger.warning(
                    "875 newinit 未就绪(第{}/{}次): Code={} CodeValue={} Msg={}",
                    attempt, max_retries, code, cv, msg[:60],
                )
            if attempt < max_retries:
                await asyncio.sleep(retry_delay)
        return False

    async def start_auto_heartbeat_875(self) -> bool:
        """875 协议：开启自动心跳（/api/Login/AutoHeartBeat，authcode 必填）。

        与单次 HeartBeat 不同，AutoHeartBeat 让服务端持续保活 + 自动二次登录。
        """
        try:
            response = await self.request(
                "/login/AutoHeartBeat",
                method="POST",
                raise_for_api_error=False,
            )
        except Exception as e:
            logger.warning("875 开启自动心跳失败: {}", e)
            return False
        if not isinstance(response, dict):
            return False
        if response.get("Success") is True:
            return True
        return response.get("Code") in (None, 0, 1, 200)

    async def newinit_875(self, max_synckey: str = "", current_synckey: str = "") -> Dict[str, Any]:
        """875 协议：登录后初始化（/api/Login/Newinit）。

        官方参数：query authcode + MaxSynckey + CurrentSynckey，header X-Access-Token。
        返回初始化结果（含 synckey 游标），用于后续消息同步。
        """
        params: Dict[str, Any] = {}
        if max_synckey:
            params["MaxSynckey"] = str(max_synckey)
        if current_synckey:
            params["CurrentSynckey"] = str(current_synckey)
        try:
            response = await self.request(
                "/login/NewInit",
                method="POST",
                params=params or None,
                raise_for_api_error=False,
            )
        except Exception as e:
            logger.warning("875 Newinit 失败: {}", e)
            return {}
        return response if isinstance(response, dict) else {}

    async def fetch_ws_url_875(self) -> str:
        """875 协议：拼接收消息的 WebSocket 地址。

        端口取配置里的 websocketport（默认 18089），路径 /ws/sync?ticket=xxx
        """
        ticket = await self.get_websocket_ticket_875()
        if not ticket:
            return ""
        ws_port = getattr(self, "ws_port", 0) or 18089
        return f"ws://{self.ip}:{ws_port}/ws/sync?ticket={ticket}"

    async def sync_messages_875(self, synckey: str = "initial") -> Dict[str, Any]:
        """875 协议：HTTP 轮询拉取消息（WebSocket 不可用时的兜底）。

        调用 /api/Msg/Sync（Scene=0, Synckey=游标）。
        """
        payload = {"Scene": 0, "Synckey": str(synckey or "initial")}
        try:
            response = await self.request(
                "/message/HttpSyncMsg",
                method="POST",
                body=payload,
                raise_for_api_error=False,
            )
        except Exception as error:
            return {"ok": False, "error": str(error), "messages": []}

        if not isinstance(response, dict):
            return {"ok": False, "error": "响应非 JSON", "messages": []}

        data = response.get("Data")
        data = data if isinstance(data, dict) else {}

        raw_list = (
            data.get("MsgList")
            or data.get("msgList")
            or data.get("List")
            or data.get("list")
            or []
        )
        if not isinstance(raw_list, list):
            raw_list = []

        messages = [protocol875.normalize_875_message(item) for item in raw_list if isinstance(item, dict)]

        return {
            "ok": True,
            "synckey": str(data.get("Synckey") or data.get("synckey") or ""),
            "messages": messages,
            "raw": response,
        }

    # ==================== 875 媒体下载（P1-2） ====================
    # 官方接口：
    #   /Tools/DownloadImg     body: {msg_id, data_len, compress_type, to_wxid, section}
    #   /Tools/DownloadVoice   body: {msgId, bufid, length, fromUserName}
    #   /Tools/DownloadVideo   body: {msg_id, data_len, compress_type, to_wxid, section}
    #   /Tools/DownloadFile    body: {app_id, attach_id, data_len, user_name, section}
    #   /Tools/CdnDownloadImage body: {file_aes_key, file_no}

    async def download_image_875(self, msg_id: Union[str, int], data_len: int = 0,
                                 compress_type: int = 0, to_wxid: str = "") -> str:
        """875 协议：下载图片，返回 base64。"""
        payload = {
            "msg_id": int(msg_id),
            "data_len": int(data_len or 0),
            "compress_type": int(compress_type),
            "to_wxid": to_wxid or self.wxid,
        }
        try:
            data = await self.call_path("/message/GetMsgBigImg", body=payload)
            return self._extract_base64_from_payload(data)
        except Exception as e:
            logger.warning("875 下载图片失败: {}", e)
            return ""

    async def download_voice_875(self, msg_id: Union[str, int], bufid: str = "",
                                 length: int = 0, from_user_name: str = "") -> str:
        """875 协议：下载语音，返回 base64。"""
        payload = {
            "msgId": int(msg_id),
            "bufid": bufid or "",
            "length": int(length or 0),
            "fromUserName": from_user_name or self.wxid,
        }
        try:
            data = await self.call_path("/message/GetMsgVoice", body=payload)
            return self._extract_base64_from_payload(data)
        except Exception as e:
            logger.warning("875 下载语音失败: {}", e)
            return ""

    async def download_video_875(self, msg_id: Union[str, int], data_len: int = 0,
                                 compress_type: int = 0, to_wxid: str = "") -> str:
        """875 协议：下载视频，返回 base64。"""
        payload = {
            "msg_id": int(msg_id),
            "data_len": int(data_len or 0),
            "compress_type": int(compress_type),
            "to_wxid": to_wxid or self.wxid,
        }
        try:
            data = await self.call_path("/message/GetMsgVideo", body=payload)
            return self._extract_base64_from_payload(data)
        except Exception as e:
            logger.warning("875 下载视频失败: {}", e)
            return ""

    async def download_file_875(self, app_id: str = "", attach_id: str = "",
                                data_len: int = 0, user_name: str = "") -> str:
        """875 协议：下载文件，返回 base64。"""
        payload = {
            "app_id": app_id or "",
            "attach_id": attach_id or "",
            "data_len": int(data_len or 0),
            "user_name": user_name or self.wxid,
        }
        try:
            data = await self.call_path("/tools/DownloadFile", body=payload)
            return self._extract_base64_from_payload(data)
        except Exception as e:
            logger.warning("875 下载文件失败: {}", e)
            return ""

    async def cdn_download_image_875(self, file_aes_key: str = "", file_no: str = "") -> str:
        """875 协议：CDN 图片下载，返回 base64。"""
        payload = {"file_aes_key": file_aes_key or "", "file_no": file_no or ""}
        try:
            data = await self.call_path("/message/CdnDownloadImage", body=payload)
            return self._extract_base64_from_payload(data)
        except Exception as e:
            logger.warning("875 CDN 下载图片失败: {}", e)
            return ""

    async def verify_code_slide(
        self,
        slide_ticket: str,
        rand_str: str,
        *,
        data62: str = "",
        ticket: str = "",
        key: str = "",
    ) -> Dict[str, Any]:
        payload = {
            "slideticket": str(slide_ticket or "").strip(),
            "randstr": str(rand_str or "").strip(),
            "data62": str(data62 or self.data62 or "").strip(),
            "ticket": str(ticket or self.ticket or "").strip(),
        }
        active_key = key or self.token_key or self.poll_key or self.auth_key
        return await self.request("/login/VerifyCodeSlide", method="POST", body=payload, key=active_key)

    async def is_logged_in(self, wxid: Optional[str] = None) -> bool:
        # 875：用卡密查登录状态（/api/Login/GetLoginStatus）
        if self.protocol_version == "875":
            key = self._resolve_active_key()
            if not key:
                return False
            try:
                status = await self.get_login_status_875(wxid=wxid or self.wxid)
            except Exception:
                return False
            return bool(status.get("online"))

        key = self._resolve_active_key()
        if not key:
            return False

        summary = await self.probe_login_key(key, wxid=wxid)
        if summary.get("error"):
            return False
        return bool(summary.get("online"))

    def _apply_profile(self, profile: Dict[str, Any]):
        user_info = profile.get("userInfo", {}) if isinstance(profile.get("userInfo"), dict) else {}
        src = user_info if user_info else profile

        wxid = _pick_first(src, KEY_PROFILE_WXID_CANDIDATES, "")
        nickname = _extract_text(_pick_first(src, KEY_PROFILE_NICKNAME_CANDIDATES, ""))
        alias = _extract_text(_pick_first(src, KEY_PROFILE_ALIAS_CANDIDATES, ""))
        phone = _extract_text(_pick_first(src, KEY_PROFILE_PHONE_CANDIDATES, ""))

        if wxid:
            self.wxid = str(wxid)
        if nickname:
            self.nickname = nickname
        if alias:
            self.alias = alias
        if phone:
            self.phone = phone

    async def get_profile(self) -> Dict[str, Any]:
        data = await self.call_path("/user/GetProfile", method="GET")
        profile = data if isinstance(data, dict) else {}

        if "userInfo" not in profile:
            profile = {
                "userInfo": {
                    "UserName": profile.get("Wxid") or profile.get("wxid") or self.wxid,
                    "NickName": {"string": profile.get("NickName") or profile.get("nickname") or self.nickname},
                    "Alias": profile.get("Alias") or profile.get("alias") or self.alias,
                    "BindMobile": {"string": profile.get("BindMobile") or profile.get("phone") or self.phone},
                }
            }

        self._apply_profile(profile)
        return profile

    async def heartbeat(self) -> bool:
        # 875：走 /api/Login/HeartBeat 保活
        if self.protocol_version == "875":
            return await self.heartbeat_875()
        return await self.is_logged_in(self.wxid)

    async def start_auto_heartbeat(self) -> bool:
        # 875：调 /api/Login/AutoHeartBeat 开启服务端自动保活
        if self.protocol_version == "875":
            return await self.start_auto_heartbeat_875()
        return await self.is_logged_in(self.wxid)

    async def stop_auto_heartbeat(self) -> bool:
        return True

    async def get_cached_info(self, wxid: str = "") -> Dict[str, Any]:
        return {}

    async def twice_login(self, wxid: str = "") -> bool:
        return False

    async def awaken_login(self, wxid: str = "") -> str:
        """唤醒登录（尽量免扫码）并返回可能的 uuid/url。"""
        try:
            active_key = self._resolve_active_key() or self.admin_key
            if not active_key:
                return ""

            result = await self.wake_up_with_auth(
                active_key,
                device_name=str(getattr(self, "device_type", "") or "").strip().lower(),
                device_id=str(getattr(self, "device_id", "") or "").strip(),
            )
            candidate = result.get("uuid") or result.get("qrcode_url") or ""
            return str(candidate or "")
        except Exception as error:
            logger.debug("唤醒登录失败: {}", error)
            return ""

    async def try_wakeup_login(self, *, attempts: int = 6, interval_seconds: float = 2.0) -> bool:
        """在已存在 token_key/auth_key 的情况下尝试唤醒登录，避免触发扫码流程。"""
        active_key = self._resolve_active_key() or self.admin_key
        if not active_key:
            return False

        _ = await self.awaken_login(self.wxid)

        for _ in range(max(1, int(attempts))):
            try:
                if await self.is_logged_in(self.wxid or None):
                    await self.get_profile()
                    return True
            except Exception:
                pass
            await asyncio.sleep(interval_seconds)
        return False

    async def log_out(self) -> bool:
        key = self._resolve_active_key()
        if not key:
            return False
        try:
            await self.request("/login/LogOut", method="GET", key=key)
            self.wxid = ""
            return True
        except Exception:
            return False

    async def get_contact(self, wxid: Union[str, Iterable[str]]) -> Union[Dict[str, Any], list[Dict[str, Any]]]:
        details = await self.get_contract_detail(wxid)
        if isinstance(wxid, str):
            return details[0] if details else {}
        return details

    @staticmethod
    def _extract_contact_username(item: Dict[str, Any]) -> str:
        return _extract_text(
            _pick_first(
                item,
                (
                    "UserName",
                    "Username",
                    "userName",
                    "user_name",
                    "Wxid",
                    "wxid",
                    "FromUserName",
                ),
                "",
            )
        )

    @classmethod
    def _normalize_contract_detail_item(cls, item: Dict[str, Any]) -> Dict[str, Any]:
        """将联系人详情统一补齐为约定字段（尽量不破坏原始结构）。"""
        if not isinstance(item, dict):
            return item

        normalized: Dict[str, Any] = dict(item)

        username = cls._extract_contact_username(item).strip()
        if username:
            normalized.setdefault("UserName", {"string": username})
            normalized.setdefault("Username", {"string": username})
            normalized.setdefault("Wxid", username)
            normalized.setdefault("wxid", username)

        nickname = _extract_text(
            _pick_first(
                item,
                (
                    "NickName",
                    "nickName",
                    "nickname",
                    "DisplayName",
                    "displayName",
                    "display_name",
                ),
                "",
            ),
            "",
        ).strip()
        if nickname:
            normalized.setdefault("NickName", {"string": nickname})
            normalized.setdefault("nickname", nickname)

        remark = _extract_text(
            _pick_first(item, ("Remark", "remark"), ""),
            "",
        ).strip()
        if remark:
            normalized.setdefault("Remark", {"string": remark})
            normalized.setdefault("remark", remark)

        for key in ("NickName", "Remark", "DisplayName", "Signature"):
            value = normalized.get(key)
            if not isinstance(value, dict):
                continue
            if "string" in value and value.get("string") not in (None, ""):
                continue
            text = _extract_text(value, "")
            if text:
                value["string"] = text

        big_avatar = _extract_text(
            _pick_first(item, ("BigHeadImgUrl", "bigHeadImgUrl", "big_head_img_url"), ""),
            "",
        ).strip()
        small_avatar = _extract_text(
            _pick_first(item, ("SmallHeadImgUrl", "smallHeadImgUrl", "small_head_img_url"), ""),
            "",
        ).strip()
        if big_avatar:
            normalized.setdefault("BigHeadImgUrl", big_avatar)
        if small_avatar:
            normalized.setdefault("SmallHeadImgUrl", small_avatar)
        if not normalized.get("avatar"):
            normalized["avatar"] = big_avatar or small_avatar

        return normalized

    @classmethod
    def _normalize_contract_list_payload(cls, payload: Any) -> Dict[str, Any]:
        """将 /friend/GetContactList 的返回归一为旧 Client 约定字段。

        旧约定（部分调用方依赖）：
        - ContactUsernameList: list[str]
        - CurrentWxcontactSeq: int
        - CurrentChatroomContactSeq: int
        """
        if isinstance(payload, list):
            contact_list = [x for x in payload if isinstance(x, dict)]
            return {
                "ContactList": contact_list,
                "ContactUsernameList": [cls._extract_contact_username(x) for x in contact_list if cls._extract_contact_username(x)],
                "CurrentWxcontactSeq": 0,
                "CurrentChatroomContactSeq": 0,
            }

        if not isinstance(payload, dict):
            return {"ContactUsernameList": [], "CurrentWxcontactSeq": 0, "CurrentChatroomContactSeq": 0}

        result: Dict[str, Any] = dict(payload)

        # Swagger 常见返回：Data.ContactList 为 dict（内部字段为 lowerCamelCase）
        embedded = result.get("ContactList")
        if isinstance(embedded, dict):
            result = dict(embedded)

        # seq 字段：Swagger 使用 CurrentChatRoomContactSeq（R 大写），旧逻辑常用 CurrentChatroomContactSeq
        if "CurrentChatroomContactSeq" not in result and "CurrentChatRoomContactSeq" in result:
            result["CurrentChatroomContactSeq"] = result.get("CurrentChatRoomContactSeq")
        if "CurrentChatRoomContactSeq" not in result and "CurrentChatroomContactSeq" in result:
            result["CurrentChatRoomContactSeq"] = result.get("CurrentChatroomContactSeq")

        # lowerCamelCase -> 约定字段
        if "CurrentWxcontactSeq" not in result and "currentWxcontactSeq" in result:
            result["CurrentWxcontactSeq"] = result.get("currentWxcontactSeq")
        if "CurrentChatRoomContactSeq" not in result and "currentChatRoomContactSeq" in result:
            result["CurrentChatRoomContactSeq"] = result.get("currentChatRoomContactSeq")
        if "CurrentChatroomContactSeq" not in result and "CurrentChatRoomContactSeq" in result:
            result["CurrentChatroomContactSeq"] = result.get("CurrentChatRoomContactSeq")

        # 联系人列表：可能是 ContactUsernameList 或 ContactList
        usernames = result.get("ContactUsernameList")
        if not isinstance(usernames, list):
            # lowerCamelCase contactUsernameList
            camel_list = result.get("contactUsernameList")
            if isinstance(camel_list, list):
                result["ContactUsernameList"] = [str(x).strip() for x in camel_list if str(x).strip()]
            else:
                contact_list = result.get("ContactList")
                if isinstance(contact_list, list):
                    derived = []
                    for item in contact_list:
                        if not isinstance(item, dict):
                            continue
                        wxid = cls._extract_contact_username(item)
                        if wxid:
                            derived.append(wxid)
                    result["ContactUsernameList"] = derived
                else:
                    result["ContactUsernameList"] = []

        # 兜底 seq 字段
        if "CurrentWxcontactSeq" not in result:
            result["CurrentWxcontactSeq"] = 0
        if "CurrentChatroomContactSeq" not in result:
            result["CurrentChatroomContactSeq"] = 0

        return result

    async def get_contract_detail(self, wxid: Union[str, Iterable[str]], chatroom: str = "") -> list[Dict[str, Any]]:
        usernames = [wxid] if isinstance(wxid, str) else [item for item in wxid]
        payload = {
            "UserNames": usernames,
            "RoomWxIDList": [chatroom] if chatroom else [],
        }

        data = await self.call_path("/friend/GetContactDetailsList", body=payload)
        if isinstance(data, dict):
            for key in (
                "ContactList",
                "contactList",
                "List",
                "list",
                "Items",
                "items",
                "Data",
                "data",
            ):
                value = data.get(key)
                if isinstance(value, list):
                    return [self._normalize_contract_detail_item(item) for item in value if isinstance(item, dict)]
        if isinstance(data, list):
            return [self._normalize_contract_detail_item(item) for item in data if isinstance(item, dict)]
        return []

    async def get_contract_list(self, wx_seq: int = 0, chatroom_seq: int = 0) -> Dict[str, Any]:
        payload = {
            "CurrentWxcontactSeq": wx_seq,
            "CurrentChatRoomContactSeq": chatroom_seq,
        }
        data = await self.call_path("/friend/GetContactList", body=payload)
        return self._normalize_contract_list_payload(data)

    async def get_total_contract_list(
        self,
        wx_seq: int = 0,
        chatroom_seq: int = 0,
        offset: int = 0,
        limit: int = 0,
    ) -> Dict[str, Any]:
        """获取全部通讯录联系人。

        Swagger 仅暴露 `/friend/GetContactList`（基于 seq 分批拉取），因此这里做“自动翻页”合并，
        保证上层（管理后台/框架）拿到的是完整 `ContactUsernameList`。

        参数 offset/limit 为框架兼容保留：
        - 协议端不支持 Offset/Limit 入参，本实现会在本地对合并后的结果做切片；
        - 若 limit > 0，则最多返回 limit 条（从 offset 开始）。
        """

        merged: list[str] = []
        seen: set[str] = set()

        current_wx_seq = int(wx_seq or 0)
        current_chatroom_seq = int(chatroom_seq or 0)

        last_payload: Dict[str, Any] = {}
        max_iterations = 200

        for _ in range(max_iterations):
            batch_payload = await self.get_contract_list(
                wx_seq=current_wx_seq,
                chatroom_seq=current_chatroom_seq,
            )
            if isinstance(batch_payload, dict):
                last_payload = batch_payload

            batch_list = []
            if isinstance(batch_payload, dict):
                batch_list = batch_payload.get("ContactUsernameList") or []

            if isinstance(batch_list, list):
                for item in batch_list:
                    wxid = str(item).strip()
                    if not wxid or wxid in seen:
                        continue
                    seen.add(wxid)
                    merged.append(wxid)

            next_wx_seq = _safe_int(
                (batch_payload or {}).get("CurrentWxcontactSeq"),
                current_wx_seq,
            )
            next_chatroom_seq = _safe_int(
                (batch_payload or {}).get("CurrentChatroomContactSeq"),
                current_chatroom_seq,
            )

            if (next_wx_seq == current_wx_seq and next_chatroom_seq == current_chatroom_seq) or not batch_list:
                current_wx_seq = next_wx_seq
                current_chatroom_seq = next_chatroom_seq
                break

            current_wx_seq = next_wx_seq
            current_chatroom_seq = next_chatroom_seq

            if limit and offset >= 0 and len(merged) >= offset + limit:
                break

        # 兼容 offset/limit（网关服务端不支持，改为本地切片）
        start = max(int(offset or 0), 0)
        if limit and int(limit) > 0:
            sliced = merged[start : start + int(limit)]
        else:
            sliced = merged[start:]

        normalized: Dict[str, Any] = dict(last_payload or {})
        normalized["ContactUsernameList"] = sliced
        normalized["CurrentWxcontactSeq"] = current_wx_seq
        normalized["CurrentChatroomContactSeq"] = current_chatroom_seq
        normalized.setdefault("TotalCount", len(merged))
        return normalized

    async def get_nickname(self, wxid: Union[str, list[str]]) -> Union[str, list[str]]:
        details = await self.get_contract_detail(wxid)

        def _extract_nickname(item: Dict[str, Any]) -> str:
            return _extract_text(
                _pick_first(
                    item,
                    ("NickName", "nickname", "DisplayName", "display_name", "Remark", "remark"),
                    "",
                )
            )

        if isinstance(wxid, str):
            return _extract_nickname(details[0]) if details else ""

        detail_map: Dict[str, str] = {}
        for item in details:
            key = self._extract_contact_username(item)
            if key and key not in detail_map:
                detail_map[key] = _extract_nickname(item)

        result: list[str] = []
        for item in wxid:
            result.append(detail_map.get(str(item), ""))
        return result

    async def get_chatroom_member_list(self, group_wxid: str) -> list[Dict[str, Any]]:
        def _normalize_chatroom_member_item(item: Dict[str, Any]) -> Dict[str, Any]:
            wxid = _extract_text(
                _pick_first(
                    item,
                    (
                        "UserName",
                        "userName",
                        "user_name",
                        "Wxid",
                        "wxid",
                    ),
                    "",
                )
            ).strip()
            nickname = _extract_text(
                _pick_first(
                    item,
                    (
                        "NickName",
                        "nickName",
                        "nickname",
                        "nick_name",
                        "display_name",
                        "DisplayName",
                    ),
                    "",
                )
            ).strip()
            big_avatar = _extract_text(
                _pick_first(item, ("BigHeadImgUrl", "big_head_img_url", "bigHeadImgUrl"), ""),
                "",
            ).strip()
            small_avatar = _extract_text(
                _pick_first(item, ("SmallHeadImgUrl", "small_head_img_url", "smallHeadImgUrl"), ""),
                "",
            ).strip()

            normalized: Dict[str, Any] = dict(item)
            if wxid:
                normalized.setdefault("UserName", wxid)
                normalized.setdefault("Wxid", wxid)
                normalized.setdefault("wxid", wxid)
            if nickname:
                normalized.setdefault("NickName", nickname)
                normalized.setdefault("nickname", nickname)
            if big_avatar:
                normalized.setdefault("BigHeadImgUrl", big_avatar)
            if small_avatar:
                normalized.setdefault("SmallHeadImgUrl", small_avatar)
            if not normalized.get("avatar"):
                normalized["avatar"] = big_avatar or small_avatar
            return normalized

        def _extract_members(payload: Any) -> list[Dict[str, Any]]:
            if not isinstance(payload, dict):
                return []

            data_payload = payload.get("Data")
            if isinstance(data_payload, dict):
                payload = data_payload

            member_data = payload.get("member_data")
            if isinstance(member_data, dict):
                members = member_data.get("chatroom_member_list")
                if isinstance(members, list):
                    return [x for x in members if isinstance(x, dict)]

            new_data = payload.get("NewChatroomData")
            if isinstance(new_data, dict):
                members = new_data.get("ChatRoomMember")
                if isinstance(members, list):
                    return [x for x in members if isinstance(x, dict)]

            members = payload.get("ChatRoomMember") or payload.get("MemberList") or payload.get("ChatRoomMemberList")
            if isinstance(members, list):
                return [x for x in members if isinstance(x, dict)]
            return []

        # 网关 Swagger: /group/GetChatroomMemberDetail
        detail_data = await self.call_path("/group/GetChatroomMemberDetail", body={"ChatRoomName": group_wxid})
        members = _extract_members(detail_data)
        if members:
            return [_normalize_chatroom_member_item(item) for item in members]

        # 兼容兜底：部分实现仍从 GetChatRoomInfo 返回成员列表
        payload = {"ChatRoomWxIdList": [group_wxid]}
        data = await self.call_path("/group/GetChatRoomInfo", body=payload)
        if isinstance(data, dict):
            members = data.get("MemberList") or data.get("ChatRoomMemberList")
            if isinstance(members, list):
                return [_normalize_chatroom_member_item(x) for x in members if isinstance(x, dict)]
            if isinstance(data.get("ChatRoomInfo"), list):
                room_info = data.get("ChatRoomInfo")[0] if data.get("ChatRoomInfo") else {}
                room_members = room_info.get("MemberList")
                if isinstance(room_members, list):
                    return [_normalize_chatroom_member_item(x) for x in room_members if isinstance(x, dict)]
        return []

    async def get_chatroom_members(self, group_wxid: str) -> list[Dict[str, Any]]:
        return await self.get_chatroom_member_list(group_wxid)

    async def get_chatroom_info(self, chatroom: str) -> Dict[str, Any]:
        """兼容旧客户端：获取群聊信息。"""
        payload = {"ChatRoomWxIdList": [chatroom]}
        data = await self.call_path("/group/GetChatRoomInfo", body=payload)
        room_info: Dict[str, Any] = {}
        if isinstance(data, dict):
            if isinstance(data.get("ChatRoomInfo"), list) and data["ChatRoomInfo"]:
                first = data["ChatRoomInfo"][0]
                if isinstance(first, dict):
                    room_info = dict(first)
            elif isinstance(data, dict):
                room_info = dict(data)
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            room_info = dict(data[0])

        if not room_info:
            return {}

        members = (
            room_info.get("MemberList")
            or room_info.get("ChatRoomMemberList")
            or room_info.get("ChatRoomMember")
            or room_info.get("Members")
        )
        if not isinstance(members, list):
            members = []

        member_count = _safe_int(
            _pick_first(
                room_info,
                (
                    "MemberCount",
                    "memberCount",
                    "ChatRoomMemberCount",
                    "ChatroomMemberCount",
                    "TotalMemberCount",
                    "Count",
                ),
                0,
            ),
            0,
        )
        if member_count <= 0 and members:
            member_count = len(members)

        if member_count <= 0:
            try:
                fallback_members = await self.get_chatroom_member_list(chatroom)
                if isinstance(fallback_members, list):
                    if not members:
                        members = fallback_members
                    member_count = len(fallback_members)
            except Exception:
                pass

        room_info["MemberCount"] = int(member_count)
        if members:
            room_info["MemberList"] = members
        return room_info

    async def get_chatroom_announce(self, chatroom: str) -> Dict[str, Any]:
        """兼容旧客户端：获取群公告。"""
        data = await self.call_path("/group/SetGetChatRoomInfoDetail", body={"ChatRoomName": chatroom})
        return data if isinstance(data, dict) else {"Data": data}

    async def get_chatroom_qrcode(self, chatroom: str) -> Dict[str, Any]:
        """兼容旧客户端：获取群二维码（base64）。"""
        data = await self.call_path("/group/GetChatroomQrCode", body={"ChatRoomName": chatroom})
        if isinstance(data, dict):
            qr = data.get("qrcode")
            if isinstance(qr, dict):
                buffer = qr.get("buffer") or qr.get("Buffer")
                if isinstance(buffer, str) and buffer:
                    return {"base64": buffer, "description": data.get("revokeQrcodeWording") or data.get("description") or ""}
            buffer = data.get("base64") or data.get("Base64")
            if isinstance(buffer, str) and buffer:
                return {"base64": buffer, "description": ""}
        return {"Data": data}

    async def add_chatroom_member(self, chatroom: str, wxid: str) -> bool:
        """兼容旧客户端：添加群成员(群聊最多40人)。"""
        payload = {"ChatRoomName": chatroom, "UserList": [wxid]}
        data = await self.call_path("/group/AddChatRoomMembers", body=payload)
        return self._looks_like_send_ack(data)

    async def invite_chatroom_member(self, wxid: Union[str, list], chatroom: str) -> bool:
        """兼容旧客户端：邀请群聊成员(群聊大于40人)。"""
        user_list = [wxid] if isinstance(wxid, str) else [str(x) for x in wxid]
        payload = {"ChatRoomName": chatroom, "UserList": user_list}
        data = await self.call_path("/group/InviteChatroomMembers", body=payload)
        return self._looks_like_send_ack(data)

    async def add_friend(self, wxid: str, verify_msg: str = "你好") -> Dict[str, Any]:
        payload = {"UserName": wxid, "Tg": verify_msg, "FromScene": 0}
        data = await self.call_path("/friend/VerifyUser", body=payload)
        return data if isinstance(data, dict) else {}

    async def accept_friend(self, scene: int, v1: str, v2: str) -> bool:
        """兼容旧客户端：接受好友请求。"""
        payload = {
            "OpCode": 3,
            "Scene": int(scene),
            "V3": str(v1 or ""),
            "V4": str(v2 or ""),
            "VerifyContent": "",
            "ChatRoomUserName": "",
        }
        data = await self.call_path("/friend/AgreeAdd", body=payload)
        return self._looks_like_send_ack(data)

    async def delete_friend(self, wxid: str) -> bool:
        payload = {"Wxid": wxid}
        await self.call_path("/friend/DelContact", body=payload)
        return True

    async def get_friends(self) -> list[Dict[str, Any]]:
        data = await self.call_path(
            "/friend/GetContactList",
            body={"CurrentWxcontactSeq": 0, "CurrentChatRoomContactSeq": 0},
        )
        if isinstance(data, dict) and isinstance(data.get("ContactList"), list):
            return data["ContactList"]
        if isinstance(data, list):
            return data
        return []

    async def download_emoji(self, md5: str) -> Dict[str, Any]:
        """兼容旧客户端：下载表情（网关需要传 msg_type=47 的 xml_content）。"""
        if "<" not in str(md5):
            logger.warning("WechatAPIClient download_emoji 收到非 XML 参数，无法调用网关 DownloadEmojiGif")
            return {"Success": False, "Message": "download_emoji 需要表情消息 XML（msg_type=47）"}
        data = await self.call_path("/message/DownloadEmojiGif", body={"xml_content": str(md5)})
        return data if isinstance(data, dict) else {"Data": data}

    def _coerce_binary_to_base64(self, payload: Union[str, bytes, os.PathLike]) -> str:
        if isinstance(payload, bytes):
            return base64.b64encode(payload).decode()

        if isinstance(payload, os.PathLike):
            with open(payload, "rb") as file:
                return base64.b64encode(file.read()).decode()

        if isinstance(payload, str):
            if os.path.exists(payload):
                with open(payload, "rb") as file:
                    return base64.b64encode(file.read()).decode()
            if _looks_like_base64(payload):
                return payload
            return base64.b64encode(payload.encode("utf-8")).decode()

        raise ValueError("不支持的二进制数据类型")

    def _build_video_thumb_bytes(self, image: Union[str, bytes, os.PathLike]) -> bytes:
        thumb_payload = image
        if isinstance(thumb_payload, str):
            normalized = thumb_payload.strip().lower()
            if normalized in {"", "none", "null"}:
                thumb_payload = b""
            elif normalized.endswith("/fallback.png") or normalized.endswith("\\fallback.png") or normalized == "fallback.png":
                thumb_payload = b""

        thumb_bytes = b""
        if thumb_payload:
            try:
                thumb_bytes = base64.b64decode(self._coerce_binary_to_base64(thumb_payload))
            except Exception:
                thumb_bytes = b""

        if thumb_bytes:
            return thumb_bytes

        return base64.b64decode(DEFAULT_VIDEO_THUMB_BASE64)

    @staticmethod
    def _coerce_optional_bool(value: Any) -> Optional[bool]:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"1", "true", "yes", "ok", "success"}:
                return True
            if lowered in {"0", "false", "no", "fail", "failed"}:
                return False
        return None

    @classmethod
    def _extract_send_success_flag(cls, data: Any) -> Optional[bool]:
        candidates: list[Any] = []

        if isinstance(data, list) and data and isinstance(data[0], dict):
            first = data[0]
            candidates.append(first.get("isSendSuccess"))
            resp = first.get("resp")
            if isinstance(resp, dict):
                chat_list = resp.get("chat_send_ret_list")
                if isinstance(chat_list, list) and chat_list and isinstance(chat_list[0], dict):
                    candidates.append(chat_list[0].get("isSendSuccess"))
            list_data = first.get("List")
            if isinstance(list_data, list) and list_data and isinstance(list_data[0], dict):
                candidates.append(list_data[0].get("isSendSuccess"))

        if isinstance(data, dict):
            candidates.append(data.get("isSendSuccess"))
            # 网关协议响应 Data 为列表，元素含 isSendSuccess（Success 顶层为 false 的 quirk）
            payload_data = data.get("Data")
            if isinstance(payload_data, list) and payload_data and isinstance(payload_data[0], dict):
                candidates.append(payload_data[0].get("isSendSuccess"))
            list_data = data.get("List")
            if isinstance(list_data, list) and list_data and isinstance(list_data[0], dict):
                candidates.append(list_data[0].get("isSendSuccess"))
            resp = data.get("resp")
            if isinstance(resp, dict):
                chat_list = resp.get("chat_send_ret_list")
                if isinstance(chat_list, list) and chat_list and isinstance(chat_list[0], dict):
                    candidates.append(chat_list[0].get("isSendSuccess"))

        for candidate in candidates:
            converted = cls._coerce_optional_bool(candidate)
            if converted is not None:
                return converted
        return None

    @classmethod
    def _looks_like_send_ack(cls, data: Any) -> bool:
        success = cls._extract_send_success_flag(data)
        if success is True:
            return True
        # CDN 上传回执（CdnUploadVideo/CdnUploadImage）：Data 为 dict，RetCode=0 且含 FileID/FileKey
        if isinstance(data, dict):
            payload_data = data.get("Data")
            if isinstance(payload_data, dict):
                ret_code = _safe_int(payload_data.get("RetCode"), -1)
                has_file = bool(
                    payload_data.get("FileID")
                    or payload_data.get("FileKey")
                    or payload_data.get("FileMd5")
                )
                if ret_code == 0 and has_file:
                    return True
        client_msg_id, _create_time, new_msg_id = cls._extract_send_tuple(data)
        return bool(client_msg_id or new_msg_id)

    @staticmethod
    def _extract_send_tuple(data: Any) -> Tuple[int, int, int]:
        now = int(time.time())

        # 网关部分接口返回 Data 为 list，元素中包含 resp.chat_send_ret_list
        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, dict):
                resp = first.get("resp")
                if isinstance(resp, dict):
                    chat_list = resp.get("chat_send_ret_list")
                    if isinstance(chat_list, list) and chat_list:
                        data = chat_list[0]
                    else:
                        data = first
                else:
                    data = first

        if not isinstance(data, dict):
            return 0, now, 0

        candidate = data
        # 网关协议 Data 列表结构（Success=false 但 Data[0] 含实际回执）
        payload_data = data.get("Data")
        if isinstance(payload_data, list) and payload_data and isinstance(payload_data[0], dict):
            candidate = payload_data[0]
        elif isinstance(data.get("List"), list) and data.get("List"):
            candidate = data["List"][0]

        # 兼容 resp.chat_send_ret_list 结构
        if isinstance(candidate.get("resp"), dict):
            chat_list = candidate["resp"].get("chat_send_ret_list")
            if isinstance(chat_list, list) and chat_list:
                candidate = chat_list[0] if isinstance(chat_list[0], dict) else candidate

        client_msg_id = _safe_int(
            _pick_first(
                candidate,
                KEY_SEND_CLIENT_MSG_ID_CANDIDATES,
                _pick_first(data, KEY_SEND_CLIENT_MSG_ID_CANDIDATES, 0),
            ),
            0,
        )
        create_time = _safe_int(
            _pick_first(candidate, KEY_SEND_CREATE_TIME_CANDIDATES, now),
            now,
        )
        new_msg_id = _safe_int(
            _pick_first(
                candidate,
                KEY_SEND_NEW_MSG_ID_CANDIDATES,
                _pick_first(data, KEY_SEND_NEW_MSG_ID_CANDIDATES, 0),
            ),
            0,
        )
        return client_msg_id, create_time, new_msg_id

    async def send_text_message(self, wxid: str, content: str, at: Union[list[str], str] = "") -> Tuple[int, int, int]:
        if self._should_route_via_reply_router(wxid):
            return await self.reply_router.send_text(wxid, content, at)

        # 875 协议：request 层会自动把 MsgItem 嵌套结构转换为扁平 {ToWxid, Content, At, Type}，
        # 因此此处统一构造标准 payload 即可，协议差异由 _resolve_request_body 屏蔽。
        at_list: list[str] = []
        if isinstance(at, str) and at:
            at_list = [item for item in at.split(",") if item]
        elif isinstance(at, list):
            at_list = at

        payload = {
            "MsgItem": [
                {
                    "ToUserName": wxid,
                    "MsgType": 1,
                    "TextContent": content,
                    "AtWxIDList": at_list,
                }
            ]
        }
        data = await self.call_path("/message/SendTextMessage", body=payload)
        result = self._extract_send_tuple(data)
        await self._record_outbound(
            to_wxid=wxid,
            content=content,
            success=self._looks_like_send_ack(data),
            error="",
            client_msg_id=(result[0] or result[2]) if result else 0,
            route_type="direct",
        )
        return result

    async def send_text(self, wxid: str, content: str, at: Union[list[str], str] = "") -> Tuple[int, int, int]:
        """兼容旧插件：send_text -> send_text_message。"""
        return await self.send_text_message(wxid, content, at)

    async def send_at_message(self, wxid: str, content: str, at: list[str]) -> Tuple[int, int, int]:
        return await self.send_text_message(wxid, content, at)

    async def send_image_message(self, wxid: str, image: Union[str, bytes, os.PathLike]) -> Dict[str, Any]:
        if self._should_route_via_reply_router(wxid):
            return await self.reply_router.send_image(wxid, image)

        # 875：直接 base64 上传（/api/Msg/UploadImg），不走 CDN 两步流程
        if self.protocol_version == "875":
            image_base64 = self._coerce_binary_to_base64(image)
            payload = {"ToWxid": wxid, "Base64": image_base64}
            data = await self.call_path("/message/UploadImageToCDN", body=payload)
            return data if isinstance(data, dict) else {"Data": data}

        image_base64 = self._coerce_binary_to_base64(image)
        last_result: Any = None
        fallback_data: Any = None

        def _wrap_result(data: Any, upload: Any = None) -> Dict[str, Any]:
            if isinstance(data, dict):
                result = dict(data)
                if upload is not None and "upload" not in result:
                    result["upload"] = upload
                return result
            payload = {"Data": data}
            if upload is not None:
                payload["upload"] = upload
            return payload

        def _is_image_send_ok(data: Any) -> bool:
            # 优先看 isSendSuccess；没有明确失败标记时，再看是否带发送回执。
            flag = self._extract_send_success_flag(data)
            if flag is True:
                return True
            if flag is False:
                return False
            if isinstance(data, dict):
                success = self._coerce_optional_bool(
                    data.get("Success") if "Success" in data else data.get("success")
                )
                if success is False:
                    # 网关常见：Success=false 但 isSendSuccess=true / 有 msg id
                    if self._looks_like_send_ack(data):
                        return True
                    return False
            return self._looks_like_send_ack(data)

        try:
            upload_data = await self.call_path(
                "/message/UploadImageToCDN",
                body={"imageContent": image_base64},
            )
        except Exception as exc:
            logger.warning("WechatAPIClient UploadImageToCDN 调用异常，回退 SendImageMessage: {}", exc)
            upload_data = None

        if isinstance(upload_data, dict):
            aes_key = upload_data.get("aesKey") or upload_data.get("AesKey") or upload_data.get("aeskey") or ""
            cdn = upload_data.get("cdnResponse") if isinstance(upload_data.get("cdnResponse"), dict) else {}
            cdn_mid = ""
            if isinstance(cdn, dict):
                cdn_mid = (
                    cdn.get("cdnMidImgUrl")
                    or cdn.get("cdnBigImgUrl")
                    or cdn.get("cdnThumbImgUrl")
                    or cdn.get("fileID")
                    or ""
                )
            recv_len = _safe_int((cdn.get("recvLen") if isinstance(cdn, dict) else 0) or upload_data.get("totalLen") or 0, 0)
            if aes_key and cdn_mid:
                forward_payload = {
                    "ForwardImageList": [
                        {
                            "AesKey": str(aes_key),
                            "CdnMidImgUrl": str(cdn_mid),
                            "CdnMidImgSize": int(recv_len),
                            "CdnThumbImgSize": int(recv_len),
                            "ToUserName": wxid,
                        }
                    ]
                }
                try:
                    forward_data = await self.call_path("/message/ForwardImageMessage", body=forward_payload)
                except Exception as exc:
                    logger.warning("WechatAPIClient ForwardImageMessage 调用异常，回退直发: {}", exc)
                    forward_data = None
                if forward_data is not None:
                    wrapped = _wrap_result(forward_data, upload=upload_data)
                    if _is_image_send_ok(forward_data) or _is_image_send_ok(wrapped):
                        return wrapped
                    last_result = wrapped
                    logger.warning(
                        "WechatAPIClient ForwardImageMessage 未确认成功，回退 SendImageMessage: {}",
                        self._summarize_image_send_result(forward_data),
                    )

        payload = {
            "MsgItem": [
                {
                    "ToUserName": wxid,
                    "MsgType": 2,
                    "ImageContent": image_base64,
                }
            ]
        }
        try:
            fallback_data = await self.call_path("/message/SendImageMessage", body=payload)
            wrapped = _wrap_result(fallback_data)
            if _is_image_send_ok(fallback_data) or _is_image_send_ok(wrapped):
                return wrapped
            last_result = wrapped
            logger.warning(
                "WechatAPIClient SendImageMessage 未确认成功，回退 SendImageNewMessage: {}",
                self._summarize_image_send_result(fallback_data),
            )
        except Exception as exc:
            logger.warning("WechatAPIClient SendImageMessage 调用异常，回退 SendImageNewMessage: {}", exc)
            fallback_data = None

        try:
            new_data = await self.call_path("/message/SendImageNewMessage", body=payload)
            return _wrap_result(new_data)
        except Exception as exc:
            logger.warning("WechatAPIClient SendImageNewMessage 调用异常: {}", exc)
            if last_result is not None:
                return last_result if isinstance(last_result, dict) else {"Data": last_result}
            if fallback_data is not None:
                return _wrap_result(fallback_data)
            raise

    @classmethod
    def _summarize_image_send_result(cls, data: Any) -> str:
        if data is None:
            return "None"
        if not isinstance(data, (dict, list)):
            return str(data)[:160]
        flag = cls._extract_send_success_flag(data)
        client_msg_id, _create_time, new_msg_id = cls._extract_send_tuple(data)
        if isinstance(data, dict):
            text = data.get("Text") or data.get("Message") or data.get("message") or data.get("error") or ""
            success = data.get("Success") if "Success" in data else data.get("success")
            code = data.get("Code") if "Code" in data else data.get("code")
            return (
                f"success={success} isSendSuccess={flag} code={code} "
                f"client_msg_id={client_msg_id} new_msg_id={new_msg_id} text={str(text)[:80]}"
            )
        return f"isSendSuccess={flag} client_msg_id={client_msg_id} new_msg_id={new_msg_id}"

    async def send_voice_message(
        self,
        wxid: str,
        voice: Union[str, bytes, os.PathLike],
        format: str = "amr",
    ) -> Tuple[int, int, int]:
        if self._should_route_via_reply_router(wxid):
            return await self.reply_router.send_voice(wxid, voice, format)

        voice_base64 = self._coerce_binary_to_base64(voice)
        format_mapping = {"amr": 0, "wav": 4, "mp3": 4}
        payload = {
            "ToUserName": wxid,
            "VoiceData": voice_base64,
            "VoiceFormat": format_mapping.get(format.lower(), 0),
            "VoiceSecond": 2,
            "VoiceSecond,": 2,
        }

        data = await self.call_path("/message/SendVoice", body=payload)
        return self._extract_send_tuple(data if isinstance(data, dict) else {})

    async def send_video_message(
        self,
        wxid: str,
        video: Union[str, bytes, os.PathLike],
        image: Union[str, bytes, os.PathLike] = "",
    ) -> Dict[str, Any]:
        if self._should_route_via_reply_router(wxid):
            return await self.reply_router.send_video(wxid, video, image)

        video_bytes = base64.b64decode(self._coerce_binary_to_base64(video))
        thumb_bytes = self._build_video_thumb_bytes(image)

        # 对齐 MuseBridge：未传真实封面/落到默认占位图时，从视频首帧抽 JPEG
        try:
            _default_thumb = base64.b64decode(DEFAULT_VIDEO_THUMB_BASE64)
        except Exception:
            _default_thumb = b""
        if not thumb_bytes or thumb_bytes == _default_thumb:
            try:
                from utils.video_cover import extract_video_cover
                _cover = await extract_video_cover(video_bytes)
                if _cover:
                    thumb_bytes = _cover
            except Exception:
                pass

        payload = {
            "ToUserName": wxid,
            "VideoData": list(video_bytes),
            "ThumbData": list(thumb_bytes),
        }
        upload_data = await self.call_path("/message/CdnUploadVideo", body=payload)

        def pick_video_field(src: Any, *keys: str) -> str:
            if not isinstance(src, dict):
                return ""
            for key in keys:
                value = src.get(key)
                if isinstance(value, str) and value:
                    return value
            return ""

        candidates: list[dict] = []
        if isinstance(upload_data, dict):
            candidates.append(upload_data)
            inner = upload_data.get("resp") if isinstance(upload_data.get("resp"), dict) else None
            if isinstance(inner, dict):
                candidates.append(inner)
            nested = upload_data.get("Data") if isinstance(upload_data.get("Data"), dict) else None
            if isinstance(nested, dict):
                candidates.append(nested)
        elif isinstance(upload_data, list) and upload_data and isinstance(upload_data[0], dict):
            candidates.append(upload_data[0])
            inner = upload_data[0].get("resp") if isinstance(upload_data[0].get("resp"), dict) else None
            if isinstance(inner, dict):
                candidates.append(inner)

        aes_key = ""
        cdn_url = ""
        play_length = 0
        length = 0
        thumb_len = 0
        for item in candidates:
            aes_key = aes_key or pick_video_field(
                item,
                "aesKey",
                "AesKey",
                "aeskey",
                "FileAesKey",
                "fileAesKey",
                "file_aes_key",
            )
            cdn_url = cdn_url or pick_video_field(
                item,
                "cdnVideoUrl",
                "CdnVideoUrl",
                "cdnvideourl",
                "fileId",
                "fileID",
                "FileID",
                "FileId",
            )
            play_length = play_length or _safe_int(item.get("playLength") or item.get("PlayLength") or 0, 0)
            length = length or _safe_int(
                item.get("length")
                or item.get("Length")
                or item.get("totalLen")
                or item.get("TotalLen")
                or item.get("VideoDataSize")
                or item.get("videoDataSize")
                or 0,
                0,
            )
            thumb_len = thumb_len or _safe_int(
                item.get("cdnThumbLength")
                or item.get("CdnThumbLength")
                or item.get("ThumbDataSize")
                or item.get("thumbDataSize")
                or 0,
                0,
            )

        # 上传响应常不回缩略图/视频长度，传 0 会导致微信侧无封面，用本地字节数兜底
        if not length:
            length = len(video_bytes)
        if not thumb_len:
            thumb_len = len(thumb_bytes)

        if aes_key and cdn_url:
            forward_payload = {
                "ForwardVideoList": [
                    {
                        "AesKey": str(aes_key),
                        "CdnVideoUrl": str(cdn_url),
                        "CdnThumbLength": int(thumb_len),
                        "Length": int(length),
                        "PlayLength": int(play_length),
                        "ToUserName": wxid,
                    }
                ]
            }
            forward_data = await self.call_path("/message/ForwardVideoMessage", body=forward_payload)
            return forward_data if isinstance(forward_data, dict) else {"Data": forward_data, "upload": upload_data}

        return upload_data if isinstance(upload_data, dict) else {"Data": upload_data}

    async def send_file_message(
        self,
        wxid: str,
        file_data: Union[str, bytes, os.PathLike],
        file_name: str = "",
    ) -> Dict[str, Any]:
        if self._should_route_via_reply_router(wxid):
            # ReplyRouter 目前没有 file 类型，避免误发为图片：退化为文本提示交由上层处理
            client_msg_id, create_time, new_msg_id = await self.reply_router.send_text(
                wxid,
                f"[file] {file_name or 'file'}",
                None,
            )
            return {"client_msg_id": client_msg_id, "create_time": create_time, "new_msg_id": new_msg_id}

        file_info = await self.upload_file(file_data)
        media_id = (
            file_info.get("mediaId")
            or file_info.get("MediaId")
            or file_info.get("attachId")
            or file_info.get("AttachId")
            or ""
        )
        total_len = _safe_int(file_info.get("totalLen") or file_info.get("TotalLen") or 0, 0)

        resolved_name = (file_name or file_info.get("fileName") or file_info.get("FileName") or "file").strip()
        file_extension = ""
        if "." in resolved_name:
            file_extension = resolved_name.rsplit(".", 1)[-1].strip().lower()

        xml = (
            "<appmsg appid=\"\" sdkver=\"0\">"
            f"<title>{resolved_name}</title><des></des><action></action>"
            "<type>6</type><showtype>0</showtype><content></content><url></url>"
            "<appattach>"
            f"<totallen>{total_len}</totallen>"
            f"<attachid>{media_id}</attachid>"
            f"<fileext>{file_extension}</fileext>"
            "</appattach><md5></md5></appmsg>"
        )
        client_msg_id, create_time, new_msg_id = await self.send_app_message(wxid, xml, 6)
        return {
            "mediaId": media_id,
            "totalLen": total_len,
            "fileName": resolved_name,
            "clientMsgId": client_msg_id,
            "createTime": create_time,
            "newMsgId": new_msg_id,
        }

    async def send_link_message(
        self,
        wxid: str,
        url: str,
        title: str = "",
        description: str = "",
        thumb_url: str = "",
    ) -> Tuple[int, int, int]:
        if self._should_route_via_reply_router(wxid):
            return await self.reply_router.send_link(wxid, url, title, description, thumb_url)

        xml_payload = (
            "<appmsg appid='' sdkver='0'>"
            f"<title>{title}</title><des>{description}</des><url>{url}</url>"
            f"<thumburl>{thumb_url}</thumburl><type>5</type></appmsg>"
        )
        payload = {
            "AppList": [
                {
                    "ToUserName": wxid,
                    "ContentType": 5,
                    "ContentXML": xml_payload,
                }
            ]
        }
        data = await self.call_path("/message/SendAppMessage", body=payload)
        return self._extract_send_tuple(data if isinstance(data, dict) else {})

    async def send_app_message(self, wxid: str, xml: str, type: int) -> Tuple[int, int, int]:
        """兼容旧插件：发送 appmsg(xml)。"""
        if self._should_route_via_reply_router(wxid):
            return await self.reply_router.send_text(wxid, xml, None)

        payload = {
            "AppList": [
                {
                    "ToUserName": wxid,
                    "ContentType": int(type),
                    "ContentXML": xml,
                }
            ]
        }
        data = await self.call_path("/message/SendAppMessage", body=payload)
        return self._extract_send_tuple(data if isinstance(data, dict) else {})

    async def send_card_message(
        self,
        wxid: str,
        card_wxid: str,
        card_nickname: str,
        card_alias: str = "",
        card_flag: int = 0,
    ) -> Tuple[int, int, int]:
        """兼容旧插件：分享名片消息。"""
        if self._should_route_via_reply_router(wxid):
            return await self.reply_router.send_text(wxid, f"[card] {card_nickname}({card_wxid})", None)

        payload = {
            "ToUserName": wxid,
            "CardWxId": card_wxid,
            "CardNickName": card_nickname,
            "CardAlias": card_alias,
            "CardFlag": int(card_flag),
        }
        data = await self.call_path("/message/ShareCardMessage", body=payload)
        return self._extract_send_tuple(data if isinstance(data, dict) else {})

    async def send_emoji_message(self, wxid: str, md5: str, total_length: int) -> Dict[str, Any]:
        """兼容旧插件：发送表情（md5 + size）。"""
        if self._should_route_via_reply_router(wxid):
            client_msg_id, create_time, new_msg_id = await self.reply_router.send_text(
                wxid,
                f"[emoji] md5={md5} size={total_length}",
                None,
            )
            return {"client_msg_id": client_msg_id, "create_time": create_time, "new_msg_id": new_msg_id}

        payload = {"EmojiList": [{"ToUserName": wxid, "EmojiMd5": md5, "EmojiSize": int(total_length)}]}
        data = await self.call_path("/message/SendEmojiMessage", body=payload)
        return data if isinstance(data, dict) else {"Data": data}

    async def _send_cdn_file_msg(self, wxid: str, xml: str) -> Dict[str, Any]:
        """兼容旧插件：以 XML 发送文件（appmsg type=6）。"""
        _client_msg_id, _create_time, _new_msg_id = await self.send_app_message(wxid, xml, 6)
        return {"success": True, "client_msg_id": _client_msg_id, "create_time": _create_time, "new_msg_id": _new_msg_id}

    async def send_cdn_file_msg(self, wxid: str, xml: str) -> Dict[str, Any]:
        """兼容旧客户端：转发文件消息。"""
        if self._should_route_via_reply_router(wxid):
            client_msg_id, create_time, new_msg_id = await self.reply_router.send_text(wxid, xml, None)
            return {"success": True, "client_msg_id": client_msg_id, "create_time": create_time, "new_msg_id": new_msg_id}
        return await self._send_cdn_file_msg(wxid, xml)

    @staticmethod
    def _extract_attr_from_xml(xml: str, attr: str) -> str:
        if not xml:
            return ""
        match = re.search(rf'\\b{re.escape(attr)}="([^"]+)"', xml)
        return match.group(1).strip() if match else ""

    async def send_cdn_img_msg(self, wxid: str, xml: str) -> Tuple[int, int, int]:
        """兼容旧客户端：转发图片消息。"""
        aes_key = self._extract_attr_from_xml(xml, "aeskey")
        cdn_mid = self._extract_attr_from_xml(xml, "cdnbigimgurl") or self._extract_attr_from_xml(xml, "cdnmidimgurl")
        length = _safe_int(self._extract_attr_from_xml(xml, "length"), 0)
        if not aes_key or not cdn_mid:
            raise ValueError("图片转发缺少 aeskey/cdnmidimgurl")

        payload = {
            "ForwardImageList": [
                {
                    "ToUserName": wxid,
                    "AesKey": aes_key,
                    "CdnMidImgUrl": cdn_mid,
                    "CdnMidImgSize": int(length),
                    "CdnThumbImgSize": 0,
                }
            ]
        }
        data = await self.call_path("/message/ForwardImageMessage", body=payload)
        return self._extract_send_tuple(data if isinstance(data, dict) else {})

    async def send_cdn_video_msg(self, wxid: str, xml: str) -> Tuple[int, int, int]:
        """兼容旧客户端：转发视频消息。"""
        aes_key = self._extract_attr_from_xml(xml, "aeskey") or self._extract_attr_from_xml(xml, "cdnthumbaeskey")
        cdn_url = self._extract_attr_from_xml(xml, "cdnvideourl") or self._extract_attr_from_xml(xml, "cdnVideoUrl")
        length = _safe_int(self._extract_attr_from_xml(xml, "length"), 0)
        play_length = _safe_int(self._extract_attr_from_xml(xml, "playlength"), 0)
        thumb_len = _safe_int(self._extract_attr_from_xml(xml, "cdnthumblength"), 0)
        if not aes_key or not cdn_url:
            raise ValueError("视频转发缺少 aeskey/cdnvideourl")

        payload = {
            "ForwardVideoList": [
                {
                    "ToUserName": wxid,
                    "AesKey": aes_key,
                    "CdnVideoUrl": cdn_url,
                    "CdnThumbLength": int(thumb_len),
                    "Length": int(length),
                    "PlayLength": int(play_length),
                }
            ]
        }
        data = await self.call_path("/message/ForwardVideoMessage", body=payload)
        return self._extract_send_tuple(data if isinstance(data, dict) else {})

    async def revoke_message(
        self,
        wxid: str,
        client_msg_id: int,
        create_time: int,
        new_msg_id: int,
    ) -> bool:
        client_msg_id_raw = str(client_msg_id or "").strip()
        client_msg_id_int = _safe_int(client_msg_id_raw, 0)
        create_time_int = _safe_int(create_time, 0)
        new_msg_id_str = str(new_msg_id or "").strip()

        def _build_payload(*, is_image: bool, include_img_str: bool, include_client_id: bool, include_create_time: bool) -> Dict[str, Any]:
            payload: Dict[str, Any] = {
                "ToUserName": wxid,
                "NewMsgId": new_msg_id_str,
                "IsImage": bool(is_image),
            }
            if include_client_id and client_msg_id_int > 0:
                payload["ClientMsgId"] = client_msg_id_int
            if include_create_time and create_time_int > 0:
                payload["CreateTime"] = create_time_int
            if include_img_str and client_msg_id_raw:
                payload["ClientImgIdStr"] = client_msg_id_raw
            return payload

        payload_candidates = [
            _build_payload(is_image=False, include_img_str=True, include_client_id=True, include_create_time=True),
            _build_payload(is_image=True, include_img_str=True, include_client_id=True, include_create_time=True),
            _build_payload(is_image=False, include_img_str=False, include_client_id=True, include_create_time=True),
            _build_payload(is_image=True, include_img_str=False, include_client_id=True, include_create_time=True),
            _build_payload(is_image=False, include_img_str=True, include_client_id=True, include_create_time=False),
            _build_payload(is_image=True, include_img_str=True, include_client_id=True, include_create_time=False),
        ]

        # 去重，避免重复请求同一 payload
        dedup_payloads: list[Dict[str, Any]] = []
        seen = set()
        for item in payload_candidates:
            key = tuple(sorted(item.items()))
            if key in seen:
                continue
            seen.add(key)
            dedup_payloads.append(item)

        async def _try_revoke(path: str, payload: Dict[str, Any]) -> Optional[bool]:
            try:
                raw_payload = await self.request(path, body=payload)
            except Exception as exc:
                logger.warning("WechatAPIClient {} 调用异常 payload={}: {}", path, payload, exc)
                return None

            if isinstance(raw_payload, dict):
                data = raw_payload.get("Data")
                if self._looks_like_send_ack(data):
                    return True
                code = raw_payload.get("Code")
                text = raw_payload.get("Text") or raw_payload.get("Message") or raw_payload.get("message") or ""
                success = self._coerce_optional_bool(raw_payload.get("Success"))
                if success is True:
                    return True
                # 网关大量接口会返回 Success=false 但 Code=200/0 且实际成功（见 send 系列日志）。
                # 对撤回来说，只要 Code 正常且 Text 为空/非错误，视为成功，避免“已撤回但返回失败”。
                if code in (0, 200):
                    lowered = str(text).strip().lower()
                    if lowered and any(token in lowered for token in ("错误", "失败", "error", "fail", "提交数据")):
                        return False
                    return True
                if success is False:
                    return False
            return raw_payload is not None

        for payload in dedup_payloads:
            ok = await _try_revoke("/message/RevokeMsg", payload)
            if ok is True:
                return True
            ok_new = await _try_revoke("/message/RevokeMsgNew", payload)
            if ok_new is True:
                return True

        logger.error(
            "WechatAPIClient revoke_message 失败: wxid={}, client_msg_id={}, create_time={}, new_msg_id={}",
            wxid,
            client_msg_id_raw,
            create_time_int,
            new_msg_id_str,
        )
        return False

    async def send_pat(self, chatroom_wxid: str, to_wxid: str, scene: int = 0) -> Dict[str, Any]:
        """发送群拍一拍（仅群聊）。"""
        payload = {
            "ChatRoomName": chatroom_wxid,
            "ToUserName": to_wxid,
            "Scene": int(scene),
        }
        data = await self.call_path("/group/SendPat", body=payload)
        return data if isinstance(data, dict) else {"Data": data}

    async def get_my_qrcode(self, style: int = 0) -> str:
        """兼容旧客户端：获取个人二维码(base64)。"""
        data = await self.call_path("/user/GetMyQrCode", body={"Recover": False, "Style": int(style)})
        if isinstance(data, dict):
            qr = data.get("qrcode")
            if isinstance(qr, dict):
                buffer = qr.get("buffer") or qr.get("Buffer")
                if isinstance(buffer, str):
                    return buffer
            buffer = data.get("base64") or data.get("Base64")
            if isinstance(buffer, str):
                return buffer
        if isinstance(data, str):
            return data
        return ""

    async def get_label_list(self, wxid: str = None) -> Dict[str, Any]:
        """兼容旧客户端：获取标签列表。"""
        data = await self.call_path("/label/GetContactLabelList", body={})
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            return {"labelPairList": data}
        return {"Data": data}

    async def set_proxy(self, proxy: Any) -> bool:
        """兼容旧客户端：设置代理。"""
        proxy_value = ""
        if isinstance(proxy, str):
            proxy_value = proxy.strip()
        else:
            ip = str(getattr(proxy, "ip", "") or "")
            port = str(getattr(proxy, "port", "") or "")
            username = str(getattr(proxy, "username", "") or "")
            password = str(getattr(proxy, "password", "") or "")
            if ip and port:
                auth = f"{username}:{password}@" if (username or password) else ""
                proxy_value = f"socks5://{auth}{ip}:{port}"

        payload = {"IpadOrmac": "", "Check": False, "Proxy": proxy_value}
        data = await self.call_path("/user/SetProxy", body=payload)
        return self._looks_like_send_ack(data)

    async def set_step(self, count: int) -> bool:
        """兼容旧客户端：修改步数。"""
        data = await self.call_path("/other/UpdateStepNumber", body={"Number": int(count)})
        return self._looks_like_send_ack(data)

    async def check_database(self) -> bool:
        """兼容旧客户端：检查数据库状态（网关退化为登录态探测）。"""
        try:
            return bool(await self.is_logged_in(self.wxid or None))
        except Exception:
            return False

    async def get_auto_heartbeat_status(self) -> bool:
        """兼容旧客户端：自动心跳状态（网关退化为登录态探测）。"""
        try:
            return bool(await self.is_logged_in(self.wxid or None))
        except Exception:
            return False

    async def sync_message(self) -> Tuple[bool, Any]:
        """兼容旧客户端：HTTP 同步消息。"""
        try:
            data = await self.call_path("/message/HttpSyncMsg", body={"Count": 0})
            return True, data
        except Exception as exc:
            return False, str(exc)

    async def get_hongbao_detail(self, xml: str, encrypt_key: str, encrypt_userinfo: str) -> Dict[str, Any]:
        """兼容旧客户端：红包详情。"""
        payload = {"NativeURL": str(xml or ""), "IsGroup": 1}
        data = await self.call_path("/pay/GetRedEnvelopesDetail", body=payload)
        if isinstance(data, dict):
            data.setdefault("EncryptKey", encrypt_key)
            data.setdefault("EncryptUserinfo", encrypt_userinfo)
            return data
        return {"Data": data, "EncryptKey": encrypt_key, "EncryptUserinfo": encrypt_userinfo}

    @staticmethod
    async def silk_byte_to_byte_wav_byte(silk_byte: bytes) -> bytes:
        """兼容旧客户端：silk字节转wav字节。"""
        return await pysilk.async_decode(silk_byte, to_wav=True)

    @staticmethod
    def _coerce_base64_payload(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (bytes, bytearray)):
            try:
                return bytes(value).decode("utf-8", errors="ignore").strip()
            except Exception:
                return ""
        if isinstance(value, str):
            return value.strip()
        return str(value).strip()

    @classmethod
    def _extract_base64_from_payload(cls, payload: Any) -> str:
        if isinstance(payload, str):
            return cls._coerce_base64_payload(payload)
        if not isinstance(payload, dict):
            return ""

        direct_candidates = (
            "FileData",
            "fileData",
            "Data",
            "data",
            "Buffer",
            "buffer",
            "Image",
            "image",
            "VideoData",
            "video",
            "voice",
            "VoiceData",
        )
        for key in direct_candidates:
            if key in payload and payload.get(key) not in (None, ""):
                value = payload.get(key)
                if isinstance(value, dict):
                    nested = cls._extract_base64_from_payload(value)
                    if nested:
                        return nested
                else:
                    return cls._coerce_base64_payload(value)

        # 常见旧格式：{"data": {"buffer": "..."}}
        nested_data = payload.get("data")
        if isinstance(nested_data, dict):
            nested = cls._extract_base64_from_payload(nested_data)
            if nested:
                return nested

        return ""

    async def _send_cdn_download(self, aes_key: str, file_url: str, file_type: int) -> str:
        """调用网关 Swagger 的 /message/SendCdnDownload，返回 base64(FileData)。

        file_type:
          - 2: 图片高清
          - 3: 图片缩略
          - 5: 文件/附件（小文件）
          - 7: 文件/附件（大文件）

        当 FileType=5 返回 RetCode=0xFFB22257(4289864279) 时，自动回退到 FileType=7。
        """
        if not aes_key or not file_url:
            return ""
        payload = {"AesKey": aes_key, "FileURL": file_url, "FileType": int(file_type)}
        data = await self.call_path("/message/SendCdnDownload", body=payload)
        base64_result = self._extract_base64_from_payload(data)
        # 大文件用 FileType=5 会返回 0xFFB22257，自动回退到 FileType=7
        if (
            not base64_result
            and int(file_type) == 5
            and isinstance(data, dict)
            and str(data.get("RetCode", "")) == "4289864279"
        ):
            payload["FileType"] = 7
            data = await self.call_path("/message/SendCdnDownload", body=payload)
            base64_result = self._extract_base64_from_payload(data)
        return base64_result or ""

    async def get_msg_image(self, aeskey: str, cdnmidimgurl: str) -> bytes:
        try:
            base64_payload = await self._send_cdn_download(aeskey, cdnmidimgurl, 2)
            if base64_payload:
                return base64.b64decode(base64_payload)
        except Exception:
            pass

        try:
            base64_payload = await self._send_cdn_download(aeskey, cdnmidimgurl, 3)
            if base64_payload:
                return base64.b64decode(base64_payload)
        except Exception:
            pass

        return b""

    async def download_image(self, aeskey: str, cdnmidimgurl: str) -> str:
        try:
            base64_payload = await self._send_cdn_download(aeskey, cdnmidimgurl, 2)
            if base64_payload:
                return base64_payload
        except Exception:
            pass

        image_bytes = await self.get_msg_image(aeskey, cdnmidimgurl)
        return base64.b64encode(image_bytes).decode() if image_bytes else ""

    async def upload_file(self, file_data: Union[str, bytes, os.PathLike]) -> Dict[str, Any]:
        """上传文件并返回 mediaId 等信息（优先走网关 Swagger 接口）。"""
        file_base64 = self._coerce_binary_to_base64(file_data)
        response = await self.request("/other/UploadAppAttach", method="POST", body={"fileData": file_base64})
        if not isinstance(response, dict):
            return {"raw": response}
        data = response.get("Data") if isinstance(response.get("Data"), dict) else response
        if not isinstance(data, dict):
            return {"raw": data}
        # 归一化字段，便于旧插件使用
        normalized = dict(data)
        if "mediaId" not in normalized and "MediaId" in normalized:
            normalized["mediaId"] = normalized.get("MediaId")
        if "totalLen" not in normalized and "TotalLen" in normalized:
            normalized["totalLen"] = normalized.get("TotalLen")
        return normalized

    def _media_cache_filepath(self, key: str) -> str:
        return os.path.join(self.media_cache_dir, key)

    # ── msg_id 映射（new_msg_id/svrid -> 网关 msg_id） ─────────────

    def _load_msg_id_map(self) -> None:
        try:
            if os.path.isfile(self._msg_id_map_path):
                with open(self._msg_id_map_path, "r", encoding="utf-8") as file:
                    data = json.load(file)
                if isinstance(data, dict):
                    self._msg_id_map = {str(k): str(v) for k, v in data.items()}
        except Exception:
            self._msg_id_map = {}

    def _save_msg_id_map(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._msg_id_map_path), exist_ok=True)
            with open(self._msg_id_map_path, "w", encoding="utf-8") as file:
                json.dump(self._msg_id_map, file, ensure_ascii=False)
        except Exception:
            pass

    def register_msg_ids(self, msg_id, new_msg_id) -> None:
        """记录网关消息 msg_id 与 svrid(new_msg_id) 的映射，用于引用消息反查。"""
        if not msg_id or not new_msg_id:
            return
        svrid = str(new_msg_id).strip()
        mid = str(msg_id).strip()
        if not svrid or not mid or svrid == mid:
            return
        with self._msg_id_map_lock:
            if self._msg_id_map.get(svrid) != mid:
                self._msg_id_map[svrid] = mid
                self._save_msg_id_map()

    def resolve_gateway_msg_id(self, msg_id) -> str:
        """若传入的是 svrid(new_msg_id)，反查得到网关的 uint32 msg_id；原样返回 msg_id。"""
        raw = str(msg_id).strip()
        if not raw:
            return raw
        if raw.isdigit() and int(raw) <= 0xFFFFFFFF:
            return raw
        with self._msg_id_map_lock:
            resolved = self._msg_id_map.get(raw, "")
        return resolved or raw

    def _media_cache_get(self, key: str) -> str:
        with self._media_cache_lock:
            cached = self._media_cache_mem.get(key)
        if cached:
            return cached
        path = self._media_cache_filepath(key)
        if os.path.isfile(path):
            try:
                with open(path, "rb") as file:
                    return base64.b64encode(file.read()).decode("utf-8")
            except Exception:
                pass
        return ""

    def _media_cache_put(self, key: str, base64_payload: str) -> None:
        if not base64_payload:
            return
        try:
            raw = base64.b64decode(base64_payload)
        except Exception:
            return
        try:
            if len(raw) <= MEDIA_MEM_CACHE_MAX_BYTES:
                with self._media_cache_lock:
                    self._media_cache_mem[key] = base64_payload
            os.makedirs(self.media_cache_dir, exist_ok=True)
            with open(self._media_cache_filepath(key), "wb") as file:
                file.write(raw)
        except Exception:
            pass

    async def _download_by_context(self, msg_id: Any, kind: str) -> str:
        """框架层通用下载上下文：按 MsgId 取回网关自报的 endpoint+参数直连。

        适配器消息 → MessageNormalizer 注册 download_context → 本方法消费。
        不再重拼参数；新适配器只要透出 raw 即继承此能力，零代码改动。
        JSON 响应(视频)走 base64 提取，二进制响应(语音 SILK)直接编码。
        """
        try:
            from utils.message_normalizer import media_context_registry
        except Exception:
            return ""
        req = media_context_registry.get_request(msg_id, kind)
        if not req:
            return ""
        endpoint, body = req
        try:
            key = self._resolve_request_key(endpoint, None)
            params = {protocol875.AUTH_QUERY_KEY_875: key} if key else {}
            headers = {protocol875.AUTH_HEADER_KEY_875: key} if key else {}
            url = endpoint if endpoint.startswith(("http://", "https://")) else f"{self.base_url}{endpoint}"

            # 视频等大文件网关以 section 分片返回：body 自带 data_len(总长) 与
            # section{data_len,start_pos}。必须循环拉完所有分片再拼接，否则只拿到
            # 第一片（80KB）导致 mp4 损坏、无画面。无 section/data_len 时保持单次。
            total = 0
            section = body.get("section") if isinstance(body.get("section"), dict) else {}
            try:
                total = int(body.get("data_len") or 0)
            except (TypeError, ValueError):
                total = 0
            chunk = 0
            start = 0
            try:
                chunk = int(section.get("data_len") or 0)
                start = int(section.get("start_pos") or 0)
            except (TypeError, ValueError):
                chunk = 0
                start = 0

            chunks: list = []
            async with aiohttp.ClientSession() as session:
                while True:
                    part = dict(body)
                    if chunk:
                        part["section"] = {"data_len": chunk, "start_pos": start}
                    async with session.post(url, json=part, params=params,
                                            headers=headers or None, timeout=60) as resp:
                        ctype = resp.headers.get("Content-Type", "")
                        if "json" in ctype:
                            payload = await resp.json(content_type=None)
                            piece = self._extract_base64_from_payload(payload) or ""
                        else:
                            raw = await resp.read()
                            piece = base64.b64encode(raw).decode() if raw else ""
                    if not piece:
                        logger.info("[WechatAPIClient] ctx分片 end start={} pieces={}", start, len(chunks))
                        break
                    chunks.append(piece)
                    try:
                        _pb = len(base64.b64decode(piece))
                    except Exception:
                        _pb = len(piece) * 3 // 4
                    logger.info("[WechatAPIClient] ctx分片 start={} b64len={} bytes={} total={}", start, len(piece), _pb, total)
                    if not chunk or not total:
                        break
                    # 关键：按网关「实际返回字节数」递增 start_pos，而不是按请求的
                    # section.data_len（1MB）。875 网关单片实际只给 60KB，按 1MB
                    # 跳会在片间留下巨大空洞 → 拼出损坏视频。
                    try:
                        piece_bytes = len(base64.b64decode(piece))
                    except Exception:
                        piece_bytes = len(piece) * 3 // 4
                    if not piece_bytes:
                        break
                    start += piece_bytes
                    if start >= total:
                        break
            if not chunks:
                return ""
            return "".join(chunks)
        except Exception as exc:
            logger.debug("[WechatAPIClient] context 下载失败 kind={} err={}", kind, exc)
            return ""

    async def download_voice(self, msg_id: Union[str, int], voiceurl: str, length: int) -> str:
        cache_key = _sanitize_cache_key(f"voice_{msg_id}")
        cached = self._media_cache_get(cache_key)
        if cached:
            return cached
        # 网关自带 download_context 优先：框架归一已按 MsgId 注册，直连端点。
        ctx_result = await self._download_by_context(msg_id, "voice")
        if ctx_result:
            self._media_cache_put(cache_key, ctx_result)
            return ctx_result

        old_payload = {
            "Wxid": self.wxid,
            "MsgId": str(msg_id),
            "Voiceurl": voiceurl,
            "Length": length,
        }
        try:
            response = await self.request("/api/Tools/DownloadVoice", method="POST", body=old_payload)
            if isinstance(response, dict):
                data = response.get("Data", {})
                if isinstance(data, dict):
                    nested = data.get("data", {}) if isinstance(data.get("data"), dict) else data
                    voice_data = nested.get("buffer")
                    if isinstance(voice_data, str) and voice_data:
                        self._media_cache_put(cache_key, voice_data)
                        return voice_data
        except Exception:
            pass

        fallback_payload = {
            "ToUserName": self.wxid,
            "NewMsgId": str(msg_id),
            "Bufid": voiceurl,
            "Length": int(length),
        }
        data = await self.call_path("/message/GetMsgVoice", body=fallback_payload)
        base64_payload = self._extract_base64_from_payload(data)
        if base64_payload:
            self._media_cache_put(cache_key, base64_payload)
        return base64_payload or ""

    async def download_video(self, msg_id: Union[str, int], cdnvideourl: str = "", aeskey: str = "") -> str:
        cache_key = _sanitize_cache_key(f"video_{msg_id}")
        cached = self._media_cache_get(cache_key)
        if cached:
            logger.info("[WechatAPIClient] download_video 缓存命中 key={} len={}", cache_key, len(cached))
            return cached
        logger.info("[WechatAPIClient] download_video 未命中，开始下载 key={}", cache_key)

        # 网关自带 download_context 优先：框架归一已按 MsgId 注册，直连端点。
        ctx_result = await self._download_by_context(msg_id, "video")
        if ctx_result:
            self._media_cache_put(cache_key, ctx_result)
            return ctx_result

        # 优先使用 CDN 下载（FileType=4 为视频）
        if cdnvideourl and aeskey:
            try:
                result = await self._send_cdn_download(aeskey, cdnvideourl, 4)
                if result:
                    self._media_cache_put(cache_key, result)
                    logger.info("[WechatAPIClient] download_video CDN 下载成功 key={} len={}", cache_key, len(result))
                    return result
                logger.warning("[WechatAPIClient] download_video CDN 下载失败，回退 GetMsgVideo")
            except Exception as e:
                logger.warning("[WechatAPIClient] download_video CDN 下载异常: {}", e)

        # 回退到 GetMsgVideo 分段下载
        fallback_payload = {
            "MsgId": _safe_int(self.resolve_gateway_msg_id(msg_id)),
            "FromUserName": self.wxid,
            "ToUserName": self.wxid,
            "TotalLen": 0,
            "CompressType": 0,
            "Section": {"DataLen": 0, "StartPos": 0},
        }
        logger.info(
            "[WechatAPIClient] download_video fallback msg_id={} resolved={}",
            msg_id,
            fallback_payload["MsgId"],
        )
        try:
            data = await self.call_path("/message/GetMsgVideo", body=fallback_payload)
            base64_payload = self._extract_base64_from_payload(data)
            if base64_payload:
                self._media_cache_put(cache_key, base64_payload)
                logger.info("[WechatAPIClient] download_video fallback 成功 key={} len={}", cache_key, len(base64_payload))
                return base64_payload
            logger.warning("[WechatAPIClient] download_video fallback 无数据 key={} resp={}", cache_key, str(data)[:200])
        except Exception as e:
            logger.warning("[WechatAPIClient] download_video fallback 异常 key={} err={}", cache_key, e)
        return ""

    async def _download_file_by_context(self, msg_id: Any) -> str:
        """875 网关自报 download_context 直连下载文件（分片拼接）。

        网关在 49 文件消息的 download_context 里自带 endpoint + 完整参数
        （含 data_len 总长与 section 分片），框架归一已按 MsgId 注册到
        media_context_registry。这里按 section 循环拉取所有分片再拼成完整
        base64，避免重拼参数打到错误端点（/api/Tools/CdnDownloadImage）。
        返回 "" 表示无上下文或下载失败，调用方回退旧逻辑。
        """
        try:
            from utils.message_normalizer import media_context_registry
        except Exception:
            return ""
        req = None
        for kind in ("file", "media"):
            req = media_context_registry.get_request(msg_id, kind)
            if req:
                break
        if not req:
            return ""
        endpoint, body = req
        if not isinstance(body, dict) or not body:
            return ""
        try:
            key = self._resolve_request_key(endpoint, None)
            params = {protocol875.AUTH_QUERY_KEY_875: key} if key else {}
            headers = {protocol875.AUTH_HEADER_KEY_875: key} if key else {}
            url = endpoint if str(endpoint).startswith(("http://", "https://")) else f"{self.base_url}{endpoint}"

            total = int(body.get("data_len") or 0)
            section = body.get("section") if isinstance(body.get("section"), dict) else {}
            chunk = int(section.get("data_len") or 0) or (total or 1048576)
            start = int(section.get("start_pos") or 0)

            chunks = []
            async with aiohttp.ClientSession() as session:
                while True:
                    part = dict(body)
                    part["section"] = {"data_len": chunk, "start_pos": start}
                    async with session.post(url, json=part, params=params,
                                            headers=headers or None, timeout=60) as resp:
                        ctype = resp.headers.get("Content-Type", "")
                        if "json" in ctype:
                            payload = await resp.json(content_type=None)
                            piece = self._extract_base64_from_payload(payload) or ""
                        else:
                            raw = await resp.read()
                            piece = base64.b64encode(raw).decode() if raw else ""
                    if not piece:
                        break
                    chunks.append(piece)
                    start += chunk
                    if total and start >= total:
                        break
                    if not total and len(piece) < chunk * 4 // 3:
                        break
            if not chunks:
                return ""
            return "".join(chunks)
        except Exception as exc:
            logger.debug("[WechatAPIClient] context 文件下载失败 err={}", exc)
            return ""

    async def download_attach(self, attach_id: str, msg_id: Any = None) -> str:
        cache_key = _sanitize_cache_key(f"attach_{attach_id}")
        cached = self._media_cache_get(cache_key)
        if cached:
            return cached

        # 优先用网关自报 download_context（875 自己接收 id 的下载正道）
        if msg_id is not None:
            ctx_payload = await self._download_file_by_context(msg_id)
            if ctx_payload:
                self._media_cache_put(cache_key, ctx_payload)
                return ctx_payload

        file_url = ""
        aes_key = ""

        if isinstance(attach_id, str) and attach_id.startswith("@cdn_"):
            raw = attach_id[len("@cdn_") :]
            parts = [p for p in raw.split("_") if p]
            if len(parts) >= 3:
                aes_key = parts[-2]
                file_url = "_".join(parts[:-2])

        if aes_key and file_url:
            try:
                base64_payload = await self._send_cdn_download(aes_key, file_url, 5)
                if base64_payload:
                    self._media_cache_put(cache_key, base64_payload)
                    return base64_payload
            except Exception:
                pass
            # 大文件：直接显式尝试 FileType=7（作为兜底）
            try:
                base64_payload = await self._send_cdn_download(aes_key, file_url, 7)
                if base64_payload:
                    self._media_cache_put(cache_key, base64_payload)
                    return base64_payload
            except Exception:
                pass

        try:
            response = await self.request(
                "/api/Tools/DownloadFile",
                method="POST",
                body={"Wxid": self.wxid, "AttachId": attach_id},
                timeout=300,
            )
            if isinstance(response, dict):
                data = response.get("Data", {})
                if isinstance(data, dict):
                    nested = data.get("data", {}) if isinstance(data.get("data"), dict) else data
                    buffer_data = nested.get("buffer")
                    if isinstance(buffer_data, str) and buffer_data:
                        self._media_cache_put(cache_key, buffer_data)
                        return buffer_data
        except Exception:
            pass

        return ""

    @staticmethod
    async def silk_base64_to_wav_byte(silk_base64: str) -> bytes:
        return await pysilk.async_decode(base64.b64decode(silk_base64), to_wav=True)

    async def get_pyq_list(self, wxid: str = "", max_id: int = 0) -> Dict[str, Any]:
        payload = {"Towxid": wxid or self.wxid, "Maxid": max_id}
        data = await self.call_path("/sns/GetSnsSync", body=payload)
        return data if isinstance(data, dict) else {}

    async def get_pyq_detail(self, wxid: str = "", Towxid: str = "", max_id: int = 0) -> Dict[str, Any]:
        payload = {"Towxid": Towxid or wxid or self.wxid, "Maxid": max_id}
        data = await self.call_path("/sns/SendSnsUserPage", body=payload)
        return data if isinstance(data, dict) else {}

    async def put_pyq_comment(
        self,
        wxid: str = "",
        id: str = "",
        Content: str = "",
        type: int = 0,
        ReplyCommnetId: int = 0,
    ) -> Dict[str, Any]:
        payload = {
            "ID": id,
            "Towxid": wxid or self.wxid,
            "Content": Content,
            "Type": type,
            "ReplyCommnetId": ReplyCommnetId,
        }
        data = await self.call_path("/sns/SendSnsComment", body=payload)
        return data if isinstance(data, dict) else {}

    async def pyq_sync(self, wxid: str = "") -> Dict[str, Any]:
        data = await self.call_path("/sns/GetSnsSync", body={"Towxid": wxid or self.wxid})
        return data if isinstance(data, dict) else {}

    @staticmethod
    def byte_to_base64(data: bytes) -> str:
        return base64.b64encode(data).decode("utf-8")

    @staticmethod
    def base64_to_byte(base64_str: str) -> bytes:
        payload = base64_str.split(",", 1)[1] if "," in base64_str else base64_str
        return base64.b64decode(payload)

    @staticmethod
    def base64_to_file(base64_str: str, file_name: str, file_path: str) -> bool:
        try:
            os.makedirs(file_path, exist_ok=True)
            payload = base64_str.split(",", 1)[1] if "," in base64_str else base64_str
            full_path = os.path.join(file_path, file_name)
            with open(full_path, "wb") as file:
                file.write(base64.b64decode(payload))
            return True
        except Exception:
            return False

    @staticmethod
    def file_to_base64(file_path: str) -> str:
        with open(file_path, "rb") as file:
            return base64.b64encode(file.read()).decode()

    @staticmethod
    def wav_byte_to_amr_byte(wav_byte: bytes) -> bytes:
        audio = AudioSegment.from_wav(io.BytesIO(wav_byte))
        audio = audio.set_frame_rate(8000).set_channels(1)
        output = io.BytesIO()
        audio.export(output, format="amr")
        return output.getvalue()

    @staticmethod
    async def wav_byte_to_silk_byte(wav_byte: bytes) -> bytes:
        audio = AudioSegment.from_wav(io.BytesIO(wav_byte))
        return await pysilk.async_encode(audio.raw_data, data_rate=audio.frame_rate, sample_rate=audio.frame_rate)

    @staticmethod
    async def wav_byte_to_silk_base64(wav_byte: bytes) -> str:
        return base64.b64encode(await WechatAPIClient.wav_byte_to_silk_byte(wav_byte)).decode()
