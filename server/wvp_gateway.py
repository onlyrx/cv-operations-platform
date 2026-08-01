"""Production GB28181 adapter backed by WVP-Pro and ZLMediaKit."""

import hashlib
import hmac
import os
import re
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request


GB_CODE_RE = re.compile(r"^\d{20}$")


class WvpError(RuntimeError):
    pass


@dataclass(frozen=True)
class WvpSettings:
    base_url: str = "http://127.0.0.1:8080"
    username: str = "admin"
    password: str = ""
    api_key: str = ""
    adapter_token: str = ""
    allow_insecure_adapter: bool = False
    timeout_seconds: float = 30.0
    page_size: int = 200
    max_devices: int = 2000
    max_channels: int = 20000
    stream_host_override: str = ""

    @classmethod
    def from_env(cls) -> "WvpSettings":
        return cls(
            base_url=os.environ.get("WVP_BASE_URL", "http://127.0.0.1:8080").rstrip("/"),
            username=os.environ.get("WVP_USERNAME", "admin"),
            password=os.environ.get("WVP_PASSWORD", ""),
            api_key=os.environ.get("WVP_API_KEY", ""),
            adapter_token=os.environ.get("CVOPS_GB_ADAPTER_TOKEN", ""),
            allow_insecure_adapter=os.environ.get("CVOPS_GB_ADAPTER_ALLOW_INSECURE", "").lower() in {"1", "true", "yes"},
            timeout_seconds=float(os.environ.get("WVP_TIMEOUT_SECONDS", "30")),
            page_size=int(os.environ.get("WVP_PAGE_SIZE", "200")),
            max_devices=int(os.environ.get("WVP_MAX_DEVICES", "2000")),
            max_channels=int(os.environ.get("WVP_MAX_CHANNELS", "20000")),
            stream_host_override=os.environ.get("WVP_STREAM_HOST_OVERRIDE", "").strip(),
        )


class WvpClient:
    def __init__(self, settings: WvpSettings, http_client: Optional[httpx.Client] = None) -> None:
        self.settings = settings
        self.http = http_client or httpx.Client(timeout=settings.timeout_seconds)
        self._access_token = ""
        self._auth_lock = threading.Lock()

    def _login(self) -> str:
        if self.settings.api_key:
            return ""
        if not self.settings.username or not self.settings.password:
            raise WvpError("WVP未配置API Key，也未配置用户名和密码")
        with self._auth_lock:
            if self._access_token:
                return self._access_token
            password_md5 = hashlib.md5(self.settings.password.encode("utf-8")).hexdigest()
            payload = self._send(
                "GET",
                "/api/user/login",
                params={"username": self.settings.username, "password": password_md5},
                authenticated=False,
            )
            if not isinstance(payload, dict) or not payload.get("accessToken"):
                raise WvpError("WVP登录成功但未返回accessToken")
            self._access_token = str(payload["accessToken"])
            return self._access_token

    def _headers(self, authenticated: bool) -> Dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "cvops-wvp-adapter/1.0"}
        if not authenticated:
            return headers
        if self.settings.api_key:
            headers["api-key"] = self.settings.api_key
        else:
            headers["access-token"] = self._login()
        return headers

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        if isinstance(payload, dict) and "code" in payload and "data" in payload:
            try:
                code = int(payload.get("code", 0))
            except (TypeError, ValueError):
                code = -1
            if code != 0:
                raise WvpError(str(payload.get("msg") or "WVP调用失败"))
            return payload.get("data")
        return payload

    def _send(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        authenticated: bool = True,
        retry_auth: bool = True,
    ) -> Any:
        try:
            response = self.http.request(
                method,
                self.settings.base_url + path,
                params=params,
                json=json_body,
                headers=self._headers(authenticated),
            )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise WvpError("无法连接WVP：{}".format(str(exc))) from exc
        if response.status_code == 401 and authenticated and retry_auth and not self.settings.api_key:
            self._access_token = ""
            return self._send(method, path, params, json_body, authenticated, False)
        if not 200 <= response.status_code < 300:
            detail = response.text[:500]
            raise WvpError("WVP返回HTTP {}：{}".format(response.status_code, detail))
        try:
            return self._unwrap(response.json())
        except ValueError as exc:
            raise WvpError("WVP返回了非JSON响应") from exc

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self._send("GET", path, params=params)

    def post(self, path: str, json_body: Optional[Dict[str, Any]] = None) -> Any:
        return self._send("POST", path, json_body=json_body)

    def server_config(self) -> Dict[str, Any]:
        result = self.get("/api/platform/server_config")
        if not isinstance(result, dict):
            raise WvpError("WVP未返回SIP服务配置")
        return result

    def get_device(self, device_code: str) -> Dict[str, Any]:
        result = self.get("/api/device/query/devices/{}".format(quote(device_code, safe="")))
        if not isinstance(result, dict):
            raise WvpError("WVP中不存在设备{}".format(device_code))
        return result

    def get_upstream(self, server_gb_id: str) -> Dict[str, Any]:
        result = self.get("/api/platform/info/{}".format(quote(server_gb_id, safe="")))
        if not isinstance(result, dict):
            raise WvpError("WVP中不存在上级平台{}".format(server_gb_id))
        return result

    def _page(self, path: str, limit: int, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        collected: List[Dict[str, Any]] = []
        page = 1
        while len(collected) < limit:
            query = dict(params or {})
            query.update({"page": page, "count": min(self.settings.page_size, limit - len(collected))})
            result = self.get(path, query)
            if not isinstance(result, dict):
                raise WvpError("WVP分页接口返回格式无效：{}".format(path))
            items = result.get("list") or result.get("items") or []
            if not isinstance(items, list):
                raise WvpError("WVP分页接口缺少列表：{}".format(path))
            collected.extend(item for item in items if isinstance(item, dict))
            total = int(result.get("total") or len(collected))
            if not items or len(collected) >= total:
                break
            page += 1
        return collected[:limit]

    def devices(self) -> List[Dict[str, Any]]:
        return self._page("/api/device/query/devices", self.settings.max_devices, {"query": "", "status": True})

    def channels(self, device_code: str, remaining: int) -> List[Dict[str, Any]]:
        path = "/api/device/query/devices/{}/channels".format(quote(device_code, safe=""))
        return self._page(path, remaining, {"query": "", "online": True, "channelType": False})

    def sync_device(self, device_code: str) -> None:
        self.get("/api/device/query/devices/{}/sync".format(quote(device_code, safe="")))

    def device_status(self, device_code: str) -> Any:
        return self.get("/api/device/query/devices/{}/status".format(quote(device_code, safe="")))

    def ensure_upstream(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        remote_id = require_gb_code(payload, "remote_sip_id")
        local_id = require_gb_code(payload, "local_sip_id")
        desired = {
            "enable": True,
            "name": str(payload.get("name") or remote_id),
            "serverGBId": remote_id,
            "serverGBDomain": str(payload.get("remote_domain") or remote_id[:10]),
            "serverIp": str(payload.get("remote_host") or ""),
            "serverPort": int(payload.get("remote_port") or 5060),
            "deviceGBId": local_id,
            "deviceIp": str(payload.get("local_ip") or "0.0.0.0"),
            "devicePort": int(payload.get("local_port") or 5060),
            "username": str(payload.get("username") or local_id),
            "password": str(payload.get("password") or ""),
            "expires": int(payload.get("register_expires") or 3600),
            "keepTimeout": int(payload.get("heartbeat_interval") or 60),
            "transport": str(payload.get("transport") or "UDP").upper(),
            "characterSet": "GB2312",
            "ptz": True,
            "rtcp": False,
            "catalogGroup": 1,
            "catalogSubscribe": bool(payload.get("catalog_subscribe", True)),
            "alarmSubscribe": False,
            "mobilePositionSubscribe": False,
            "autoPushChannel": True,
            "catalogWithPlatform": 0,
            "catalogWithGroup": 0,
            "catalogWithRegion": 0,
            "registerWay": 1,
            "secrecy": 0,
        }
        exists = bool(self.get("/api/platform/exit/{}".format(quote(remote_id, safe=""))))
        if exists:
            current = self.get_upstream(remote_id)
            desired["id"] = current.get("id")
            self.post("/api/platform/update", desired)
        else:
            self.post("/api/platform/add", desired)
        return self.get_upstream(remote_id)

    def disable_upstream(self, remote_id: str) -> Dict[str, Any]:
        current = self.get_upstream(remote_id)
        current["enable"] = False
        self.post("/api/platform/update", current)
        return self.get_upstream(remote_id)

    def play(self, device_code: str, channel_code: str) -> Dict[str, Any]:
        path = "/api/play/start/{}/{}".format(quote(device_code, safe=""), quote(channel_code, safe=""))
        result = self.get(path)
        if not isinstance(result, dict):
            raise WvpError("WVP点播未返回流信息")
        return result

    def stop(self, device_code: str, channel_code: str) -> Any:
        path = "/api/play/stop/{}/{}".format(quote(device_code, safe=""), quote(channel_code, safe=""))
        return self.get(path)


def require_gb_code(payload: Dict[str, Any], key: str) -> str:
    value = str(payload.get(key) or "").strip()
    if not GB_CODE_RE.fullmatch(value):
        raise HTTPException(status_code=422, detail="{}必须是20位国标编码".format(key))
    return value


def online(device: Dict[str, Any]) -> bool:
    value = device.get("onLine", device.get("online", device.get("status")))
    if isinstance(value, bool):
        return value
    return str(value).lower() in {"true", "1", "on", "online", "ok", "在线"}


def stream_url(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(value.get("url") or "").strip()
    return ""


def override_stream_host(uri: str, host: str) -> str:
    if not uri or not host:
        return uri
    parsed = urlsplit(uri)
    if not parsed.hostname:
        return uri
    userinfo = ""
    if parsed.username:
        userinfo = parsed.username
        if parsed.password:
            userinfo += ":" + parsed.password
        userinfo += "@"
    port = ":{}".format(parsed.port) if parsed.port else ""
    return urlunsplit((parsed.scheme, userinfo + host + port, parsed.path, parsed.query, parsed.fragment))


def create_wvp_gateway_app(
    settings: Optional[WvpSettings] = None,
    wvp_client: Optional[WvpClient] = None,
) -> FastAPI:
    selected = settings or WvpSettings.from_env()
    client = wvp_client or WvpClient(selected)
    api = FastAPI(title="CVOPS WVP GB28181 Gateway", version="1.0.0")

    def authorize(request: Request) -> None:
        if not selected.adapter_token:
            if selected.allow_insecure_adapter:
                return
            raise HTTPException(status_code=503, detail="未配置CVOPS_GB_ADAPTER_TOKEN，适配器拒绝业务请求")
        actual = request.headers.get("Authorization", "")
        expected = "Bearer " + selected.adapter_token
        if not hmac.compare_digest(actual, expected):
            raise HTTPException(status_code=401, detail="国标适配器鉴权失败")

    def translate_error(exc: WvpError) -> HTTPException:
        return HTTPException(status_code=502, detail=str(exc)[:500])

    @api.get("/health")
    def health() -> Dict[str, Any]:
        try:
            config = client.server_config()
        except WvpError as exc:
            raise HTTPException(status_code=503, detail=str(exc)[:500])
        return {
            "status": "ok",
            "engine": "WVP-Pro + ZLMediaKit",
            "real_protocol_stack": True,
            "sip_id": config.get("username"),
            "sip_port": config.get("devicePort"),
            "adapter_auth": bool(selected.adapter_token),
        }

    @api.post("/adapter/platform/register")
    def register(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
        authorize(request)
        direction = str(payload.get("direction") or "downstream")
        try:
            if direction == "upstream":
                platform = client.ensure_upstream(payload)
                return {
                    "ok": True,
                    "registered": bool(platform.get("status")),
                    "pending": not bool(platform.get("status")),
                    "remote_sip_id": platform.get("serverGBId"),
                    "evidence": {"engine": "WVP-Pro", "platform": platform},
                }
            device_code = require_gb_code(payload, "remote_sip_id")
            config = client.server_config()
            device = client.get_device(device_code)
            if not online(device):
                raise HTTPException(status_code=409, detail="设备{}已登记但当前未完成SIP注册".format(device_code))
            return {
                "ok": True,
                "registered": True,
                "remote_sip_id": device_code,
                "evidence": {
                    "engine": "WVP-Pro",
                    "sip_server": {"id": config.get("username"), "port": config.get("devicePort")},
                    "register_time": device.get("registerTimeStamp"),
                    "transport": device.get("transport"),
                    "source": device.get("hostAddress"),
                },
            }
        except WvpError as exc:
            raise translate_error(exc)

    @api.post("/adapter/platform/unregister")
    def unregister(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
        authorize(request)
        direction = str(payload.get("direction") or "downstream")
        remote_id = require_gb_code(payload, "remote_sip_id")
        try:
            if direction == "upstream":
                platform = client.disable_upstream(remote_id)
                return {"ok": True, "unregistered": not bool(platform.get("enable")), "remote_sip_id": remote_id}
            device = client.get_device(remote_id)
            return {
                "ok": True,
                "unregistered": not online(device),
                "remote_sip_id": remote_id,
                "note": "下级设备必须由设备侧注销；服务端不会伪造注销状态",
            }
        except WvpError as exc:
            raise translate_error(exc)

    @api.post("/adapter/platform/heartbeat")
    def heartbeat(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
        authorize(request)
        direction = str(payload.get("direction") or "downstream")
        remote_id = require_gb_code(payload, "remote_sip_id")
        try:
            if direction == "upstream":
                platform = client.get_upstream(remote_id)
                return {
                    "ok": bool(platform.get("status")),
                    "registered": bool(platform.get("status")),
                    "remote_sip_id": remote_id,
                    "evidence": {"engine": "WVP-Pro", "platform": platform},
                }
            device = client.get_device(remote_id)
            status_result = client.device_status(remote_id)
            is_online = online(device)
            return {
                "ok": is_online,
                "registered": is_online,
                "remote_sip_id": remote_id,
                "evidence": {
                    "engine": "WVP-Pro",
                    "device_status_response": status_result,
                    "keepalive_time": device.get("keepaliveTimeStamp"),
                    "heartbeat_interval": device.get("heartBeatInterval"),
                    "heartbeat_failures": device.get("heartBeatCount"),
                },
            }
        except WvpError as exc:
            raise translate_error(exc)

    def build_catalog() -> Dict[str, Any]:
        devices = client.devices()
        result: List[Dict[str, Any]] = []
        channel_total = 0
        for device in devices:
            device_code = str(device.get("deviceId") or "")
            if not GB_CODE_RE.fullmatch(device_code):
                continue
            try:
                client.sync_device(device_code)
            except WvpError:
                pass
            remaining = selected.max_channels - channel_total
            if remaining <= 0:
                break
            channels = client.channels(device_code, remaining)
            normalized_channels = []
            for channel in channels:
                channel_code = str(channel.get("deviceId") or channel.get("channelId") or "")
                if not GB_CODE_RE.fullmatch(channel_code):
                    continue
                normalized_channels.append({
                    "channel_code": channel_code,
                    "channel_name": str(channel.get("name") or channel_code),
                    "location": str(channel.get("address") or ""),
                    "status": "在线" if online(channel) else "离线",
                    "manufacturer": str(channel.get("manufacturer") or ""),
                    "model": str(channel.get("model") or ""),
                    "ip_address": str(channel.get("ipAddress") or ""),
                    "port": int(channel.get("port") or 0),
                    "catalog": channel,
                })
            channel_total += len(normalized_channels)
            result.append({
                "device_code": device_code,
                "device_name": str(device.get("name") or device_code),
                "device_type": "GB28181设备",
                "manufacturer": str(device.get("manufacturer") or ""),
                "model": str(device.get("model") or ""),
                "firmware": str(device.get("firmware") or ""),
                "ip_address": str(device.get("ip") or ""),
                "port": int(device.get("port") or 0),
                "transport": str(device.get("transport") or "UDP"),
                "status": "在线" if online(device) else "离线",
                "registered_at": device.get("registerTimeStamp"),
                "last_heartbeat_at": device.get("keepaliveTimeStamp"),
                "channels": normalized_channels,
            })
        return {
            "devices": result,
            "total": channel_total,
            "device_total": len(result),
            "truncated": len(devices) >= selected.max_devices or channel_total >= selected.max_channels,
            "evidence": {"engine": "WVP-Pro", "real_protocol_stack": True},
        }

    @api.get("/adapter/platform/catalog")
    def catalog_get(request: Request) -> Dict[str, Any]:
        authorize(request)
        try:
            return build_catalog()
        except WvpError as exc:
            raise translate_error(exc)

    @api.post("/adapter/platform/catalog")
    def catalog_post(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
        del payload
        authorize(request)
        try:
            return build_catalog()
        except WvpError as exc:
            raise translate_error(exc)

    @api.post("/adapter/play/start")
    def play(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
        authorize(request)
        device_code = require_gb_code(payload, "device_code")
        channel_code = require_gb_code(payload, "channel_code")
        try:
            info = client.play(device_code, channel_code)
        except WvpError as exc:
            raise translate_error(exc)
        candidates = ["rtsp", "rtmp", "fmp4", "flv", "hls", "ts"]
        play_urls = {
            key: override_stream_host(stream_url(info.get(key)), selected.stream_host_override)
            for key in candidates
            if stream_url(info.get(key))
        }
        play_url = next((play_urls[key] for key in candidates if key in play_urls), "")
        if not play_url:
            raise HTTPException(status_code=502, detail="WVP已响应点播，但没有返回可解码的媒体地址")
        return {
            "ok": True,
            "session_id": str(payload.get("session_id") or ""),
            "stream_id": str(info.get("stream") or ""),
            "play_url": play_url,
            "play_urls": play_urls,
            "device_code": device_code,
            "channel_code": channel_code,
            "evidence": {
                "engine": "WVP-Pro + ZLMediaKit",
                "app": info.get("app"),
                "stream": info.get("stream"),
                "media_server_id": info.get("mediaServerId"),
                "media_info": info.get("mediaInfo"),
                "available_protocols": list(play_urls),
            },
        }

    @api.post("/adapter/play/stop")
    def stop(payload: Dict[str, Any], request: Request) -> Dict[str, Any]:
        authorize(request)
        device_code = require_gb_code(payload, "device_code")
        channel_code = require_gb_code(payload, "channel_code")
        try:
            result = client.stop(device_code, channel_code)
        except WvpError as exc:
            raise translate_error(exc)
        return {
            "ok": True,
            "stopped": str(payload.get("stream_id") or ""),
            "session_id": str(payload.get("session_id") or ""),
            "evidence": {"engine": "WVP-Pro", "gateway_result": result},
        }

    return api


app = create_wvp_gateway_app()


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("CVOPS_WVP_ADAPTER_PORT", "18082")))
