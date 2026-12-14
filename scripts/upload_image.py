#!/usr/bin/env python3
"""把本地图片传到图床并返回公网 URL，供公众号文章引用。

公众号编辑器无法访问本地图片路径，所以本地图必须先换成公网 URL。
本脚本支持以下后端：

  picgo（未配置其他图床时的默认）
      把路径交给用户自己的 PicGo Server，由用户在 PicGo 里选择实际图床。
      脚本不接触任何图床凭据。
  r2（可选）
      直接用 S3 兼容接口传到用户自己的 Cloudflare R2 存储桶。适合不想常驻
      PicGo GUI、或需要在无桌面环境里跑的用户。凭据只保存在本地配置中。
  superbed / imgbb（可选，新手推荐 superbed）
      用用户自己账号的 API 密钥直传聚合图床或 ImgBB，不用装任何软件。
      第一次配置用 setup_image_host.py，它会给出申请链接并校验密钥。
  cloudinary（可选）
      用用户自己账号的 Cloud name + API Key + API Secret 签名直传 Cloudinary。
      免费每月 25 个额度；海外服务，国内部分网络可能打不开，配好后先在公众号里试一张。

用法:
    upload_image.py <图1> [图2 ...]       # 输出「本地路径<TAB>公网URL」
    upload_image.py --json <图...>         # 输出 JSON: {"本地路径": "URL", ...}
    upload_image.py --check                # 检查当前后端是否可用
    upload_image.py --check --json         # 同上，输出 JSON 状态供 Agent 判断
    upload_image.py --backend r2 <图...>   # 本次强制使用指定后端

后端选择顺序:
  1. 命令行 --backend picgo|r2
  2. 环境变量 WEIWUMING_IMAGE_BACKEND
  3. 配置文件里的 "backend" 字段
  4. 自动：R2 五项配置齐全则用 r2，其次是已保存密钥的 superbed、imgbb，
     再次是三项齐全的 cloudinary，都没有则用 picgo

配置来源（环境变量优先于配置文件）:
  A. 环境变量:
       PICGO_API_URL=http://127.0.0.1:36677/upload
       PICGO_SERVER_SECRET=可选的服务密钥
       PICGO_TIMEOUT=90
       R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY
       R2_BUCKET / R2_DOMAIN
       SUPERBED_TOKEN / IMGBB_TOKEN
       CLOUDINARY_URL=cloudinary://<API Key>:<API Secret>@<Cloud name>
       （或 CLOUDINARY_CLOUD_NAME / CLOUDINARY_API_KEY / CLOUDINARY_API_SECRET）
  B. 本地配置文件 ~/.weiwuming/image-host.json:
       {"backend": "picgo",
        "picgo": {"api_url": "http://127.0.0.1:36677/upload",
                   "server_secret": "", "timeout": 90},
        "r2": {"account_id": "", "access_key_id": "", "secret_access_key": "",
                "bucket": "", "domain": "https://img.example.com"},
        "superbed": {"token": ""},
        "imgbb": {"token": ""},
        "cloudinary": {"cloud_name": "", "api_key": "", "api_secret": ""}}

PicGo GUI 默认接口是 http://127.0.0.1:36677/upload。用户必须先在 PicGo
中配置并选中自己的图床，同时保持 PicGo Server 正在运行。若服务启用了
鉴权，脚本使用 Authorization: Bearer <server_secret>。

R2 走 AWS SigV4 签名的 S3 兼容接口（region 固定为 auto），对象键为
weiwuming/<内容hash>.<后缀>，返回 <domain>/<对象键>。domain 应是绑定到
该存储桶的公开访问域名。

Cloudinary 走 Upload API 的签名上传（参数按名排序拼接后加 API Secret 取 SHA-1），
public_id 为 weiwuming/<内容hash>，返回响应里的 secure_url（res.cloudinary.com）。
检测用 Admin API 的 /ping（Basic 认证），不消耗上传额度。

行为:
  - http/https 远程 URL 原样返回，不重复上传
  - 本地缓存 ~/.weiwuming/upload-cache.json，按后端与内容 hash 隔离；
    找不到时回落读取旧文件名 picgo-upload-cache.json，避免升级后缓存失效
  - 单张失败不影响其余图片

检测:
  --check 的状态分三种，--json 时写在 "state" 字段：
    ready           图床可用
    not_configured  用户从未配置过图床，应引导其运行 setup_image_host.py
    unavailable     配置过但现在用不了（PicGo 没开、密钥失效、网络不通）

退出码: 0 成功 / 2 未配置、配置无效或服务不可用 / 1 有图片上传失败。
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any


for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


HOME_CFG = Path.home() / ".weiwuming"
CONFIG_FILE = HOME_CFG / "image-host.json"
CACHE_FILE = HOME_CFG / "upload-cache.json"
LEGACY_CACHE_FILE = HOME_CFG / "picgo-upload-cache.json"
DEFAULT_API_URL = "http://127.0.0.1:36677/upload"
DEFAULT_TIMEOUT = 90.0

BACKENDS = ("picgo", "r2", "superbed", "imgbb", "cloudinary")
R2_KEY_PREFIX = "weiwuming"
R2_REQUIRED_KEYS = ("account_id", "access_key_id", "secret_access_key", "bucket", "domain")
R2_TIMEOUT = 120.0
# 仅为测试留的接缝：真实环境永远是 https，测试里指向本地 http 服务
R2_SCHEME = "https"

TOKEN_TIMEOUT = 120.0
# 默认的 Python-urllib UA 会被部分 CDN 直接拦截
TOKEN_USER_AGENT = "Mozilla/5.0 (compatible; weiwuming-formatter)"
# 自动选择时按此顺序取第一个有密钥的。
TOKEN_PROVIDERS: dict[str, dict[str, str]] = {
    "superbed": {
        "label": "聚合图床",
        "env": "SUPERBED_TOKEN",
        "upload_url": "https://api.superbed.cn/upload",
    },
    "imgbb": {
        "label": "ImgBB",
        "env": "IMGBB_TOKEN",
        "upload_url": "https://api.imgbb.com/1/upload",
    },
}
SETUP_SCRIPT = Path(__file__).resolve().with_name("setup_image_host.py")

CLOUDINARY_KEYS = ("cloud_name", "api_key", "api_secret")
CLOUDINARY_LABELS = {"cloud_name": "Cloud name", "api_key": "API Key", "api_secret": "API Secret"}
CLOUDINARY_FOLDER = "weiwuming"
CLOUDINARY_TIMEOUT = 120.0
# 仅为测试留的接缝：真实环境永远是这个地址，测试里指向本地 http 服务
CLOUDINARY_API_BASE = "https://api.cloudinary.com"


class PicGoError(RuntimeError):
    """PicGo 配置、连接或响应错误。"""


class R2Error(RuntimeError):
    """R2 配置、连接或响应错误。"""


class TokenHostError(RuntimeError):
    """聚合图床 / ImgBB 的配置、连接或响应错误。"""


class TokenAuthError(TokenHostError):
    """密钥无效。与网络错误分开，配置引导要据此给出不同提示。"""


class CloudinaryError(RuntimeError):
    """Cloudinary 配置、连接或响应错误。"""


class CloudinaryAuthError(CloudinaryError):
    """Cloud name / API Key / API Secret 不对。与网络错误分开，配置引导据此给出不同提示。"""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _positive_timeout(value: Any) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return timeout if timeout > 0 else DEFAULT_TIMEOUT


def _section(name: str) -> dict[str, Any]:
    section = _read_json(CONFIG_FILE).get(name, {})
    return section if isinstance(section, dict) else {}


def load_config() -> dict[str, Any]:
    """PicGo 后端配置。保持原有返回结构，调用方与测试都依赖它。"""
    picgo = _section("picgo")
    return {
        "api_url": (
            os.environ.get("PICGO_API_URL")
            or picgo.get("api_url")
            or DEFAULT_API_URL
        ).strip(),
        "server_secret": (
            os.environ.get("PICGO_SERVER_SECRET")
            or picgo.get("server_secret")
            or ""
        ).strip(),
        "timeout": _positive_timeout(
            os.environ.get("PICGO_TIMEOUT") or picgo.get("timeout")
        ),
    }


def load_r2_config() -> dict[str, Any]:
    r2 = _section("r2")
    return {
        key: (os.environ.get(f"R2_{key.upper()}") or r2.get(key) or "").strip()
        for key in R2_REQUIRED_KEYS
    }


def r2_missing_keys(config: dict[str, Any]) -> list[str]:
    return [key for key in R2_REQUIRED_KEYS if not config.get(key)]


def load_token_config(provider: str) -> dict[str, Any]:
    token = os.environ.get(TOKEN_PROVIDERS[provider]["env"]) or _section(provider).get("token") or ""
    return {"provider": provider, "token": str(token).strip()}


def parse_cloudinary_url(value: str) -> dict[str, str]:
    """解析 cloudinary://<API Key>:<API Secret>@<Cloud name>（允许带 CLOUDINARY_URL= 前缀）。

    控制台 API Keys 页给的是带 <your_api_key> 占位符的模板，没替换就直接报错。"""
    text = value.strip()
    if text.upper().startswith("CLOUDINARY_URL="):
        text = text.split("=", 1)[1].strip()
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme != "cloudinary" or not parsed.hostname or parsed.username is None or parsed.password is None:
        raise CloudinaryError("CLOUDINARY_URL 的格式应为 cloudinary://<API Key>:<API Secret>@<Cloud name>。")
    config = {
        "cloud_name": parsed.hostname,
        "api_key": urllib.parse.unquote(parsed.username),
        "api_secret": urllib.parse.unquote(parsed.password),
    }
    if any("<" in item or ">" in item for item in config.values()):
        raise CloudinaryError("CLOUDINARY_URL 里还留着 <your_api_key> 这样的占位符，请换成真实的 API Key 和 API Secret。")
    return config


def load_cloudinary_config() -> dict[str, Any]:
    """环境变量 CLOUDINARY_URL 优先，其次单独的三个环境变量，最后是配置文件。"""
    env_url = os.environ.get("CLOUDINARY_URL", "").strip()
    if env_url:
        try:
            return parse_cloudinary_url(env_url)
        except CloudinaryError:
            pass  # 格式不对时按没设置处理，交给后面的校验报缺项
    section = _section("cloudinary")
    return {
        key: str(os.environ.get(f"CLOUDINARY_{key.upper()}") or section.get(key) or "").strip()
        for key in CLOUDINARY_KEYS
    }


def cloudinary_missing_keys(config: dict[str, Any]) -> list[str]:
    return [CLOUDINARY_LABELS[key] for key in CLOUDINARY_KEYS if not config.get(key)]


def _pinned_backend(explicit: str | None = None) -> str | None:
    """用户明确指定的后端；没指定返回 None。"""
    for candidate in (explicit, os.environ.get("WEIWUMING_IMAGE_BACKEND"), _read_json(CONFIG_FILE).get("backend")):
        if isinstance(candidate, str) and candidate.strip():
            name = candidate.strip().lower()
            if name not in BACKENDS:
                raise ValueError(f"未知的图床后端 {name!r}，可选：{', '.join(BACKENDS)}")
            return name
    return None


def select_backend(explicit: str | None = None) -> str:
    """决定用哪个后端。带凭据的后端都是可选项，只有配全了才会被自动选中。"""
    pinned = _pinned_backend(explicit)
    if pinned:
        return pinned
    if not r2_missing_keys(load_r2_config()):
        return "r2"
    for provider in TOKEN_PROVIDERS:
        if load_token_config(provider)["token"]:
            return provider
    if not cloudinary_missing_keys(load_cloudinary_config()):
        return "cloudinary"
    return "picgo"


def validate_config(config: dict[str, Any]) -> None:
    parsed = urllib.parse.urlsplit(str(config.get("api_url", "")))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise PicGoError("PICGO_API_URL 必须是有效的 http(s) URL。")
    if not parsed.path.rstrip("/").endswith("/upload"):
        raise PicGoError("PICGO_API_URL 必须指向 PicGo 的 /upload 接口。")


def heartbeat_url(api_url: str) -> str:
    parsed = urllib.parse.urlsplit(api_url)
    path = parsed.path.rstrip("/")
    path = path[: -len("/upload")] + "/heartbeat"
    return urllib.parse.urlunsplit(parsed._replace(path=path, query="", fragment=""))


def request_headers(config: dict[str, Any], *, json_body: bool = False) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if json_body:
        headers["Content-Type"] = "application/json"
    if config.get("server_secret"):
        headers["Authorization"] = f"Bearer {config['server_secret']}"
    return headers


def _request_json(url: str, config: dict[str, Any], payload: dict[str, Any] | None) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers=request_headers(config, json_body=payload is not None),
    )
    try:
        with urllib.request.urlopen(request, timeout=config["timeout"]) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise PicGoError(f"PicGo 返回 HTTP {exc.code}{suffix}") from exc
    except urllib.error.URLError as exc:
        raise PicGoError(f"无法连接 PicGo：{exc.reason}") from exc
    except TimeoutError as exc:
        raise PicGoError("连接 PicGo 超时。") from exc

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PicGoError("PicGo 返回的内容不是有效 JSON。") from exc
    if not isinstance(result, dict):
        raise PicGoError("PicGo 返回的 JSON 结构无效。")
    return result


def check_picgo(config: dict[str, Any]) -> None:
    validate_config(config)
    response = _request_json(heartbeat_url(config["api_url"]), config, None)
    if response.get("success") is not True:
        raise PicGoError(str(response.get("message") or "PicGo heartbeat 失败。"))


def _extract_url(response: dict[str, Any]) -> str:
    if response.get("success") is not True:
        raise PicGoError(str(response.get("message") or "PicGo 上传失败。"))
    result = response.get("result")
    if not isinstance(result, list) or not result:
        raise PicGoError("PicGo 上传成功响应中没有 result URL。")
    value = result[0]
    if isinstance(value, dict):
        value = value.get("imgUrl") or value.get("url")
    if not isinstance(value, str) or not value.startswith(("http://", "https://")):
        raise PicGoError("PicGo 返回的图片地址不是有效的 http(s) URL。")
    return value


def picgo_upload(config: dict[str, Any], filepath: str) -> str:
    validate_config(config)
    absolute_path = str(Path(filepath).resolve())
    response = _request_json(config["api_url"], config, {"list": [absolute_path]})
    return _extract_url(response)


# ---------- R2（S3 兼容接口，AWS SigV4） ----------

def r2_validate(config: dict[str, Any]) -> None:
    missing = r2_missing_keys(config)
    if missing:
        raise R2Error("R2 配置缺少：" + "、".join(missing))


def r2_endpoint(config: dict[str, Any]) -> str:
    return f"{config['account_id']}.r2.cloudflarestorage.com"


def r2_public_url(config: dict[str, Any], key: str) -> str:
    domain = str(config["domain"]).rstrip("/")
    if not domain.startswith(("http://", "https://")):
        domain = "https://" + domain
    return f"{domain}/{key}"


def _hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def _r2_signing_key(secret: str, date_stamp: str, region: str, service: str) -> bytes:
    key = _hmac_sha256(("AWS4" + secret).encode(), date_stamp)
    key = _hmac_sha256(key, region)
    key = _hmac_sha256(key, service)
    return _hmac_sha256(key, "aws4_request")


def _r2_request(
    config: dict[str, Any],
    method: str,
    path: str,
    body: bytes = b"",
    content_type: str | None = None,
) -> int:
    """对 R2 发一个 SigV4 签名请求，返回 HTTP 状态码。"""
    r2_validate(config)
    host = r2_endpoint(config)
    canonical_uri = "/" + urllib.parse.quote(path.lstrip("/"), safe="/")
    region, service = "auto", "s3"
    payload_hash = hashlib.sha256(body).hexdigest()

    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    headers = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    if content_type:
        headers["content-type"] = content_type
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
    canonical_request = (
        f"{method}\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    )

    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
        f"{hashlib.sha256(canonical_request.encode()).hexdigest()}"
    )
    signing_key = _r2_signing_key(config["secret_access_key"], date_stamp, region, service)
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    send_headers = {name: value for name, value in headers.items() if name != "host"}
    send_headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={config['access_key_id']}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    request = urllib.request.Request(
        f"{R2_SCHEME}://{host}{canonical_uri}",
        data=body if method in {"PUT", "POST"} else None,
        method=method,
        headers=send_headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=R2_TIMEOUT) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        # R2 的报错正文是 XML，直接抛太长，取前 200 字够定位问题
        suffix = f": {detail[:200]}" if detail else ""
        raise R2Error(f"R2 返回 HTTP {exc.code}{suffix}") from exc
    except urllib.error.URLError as exc:
        raise R2Error(f"无法连接 R2：{exc.reason}") from exc
    except TimeoutError as exc:
        raise R2Error("连接 R2 超时。") from exc


def check_r2(config: dict[str, Any]) -> None:
    """对存储桶发一个签名 HEAD，同时验证凭据有效和桶存在。"""
    _r2_request(config, "HEAD", config["bucket"])


def r2_object_key(filepath: str) -> str:
    digest = file_hash(filepath)[:16]
    extension = os.path.splitext(filepath)[1].lower() or ".jpg"
    return f"{R2_KEY_PREFIX}/{digest}{extension}"


def r2_upload(config: dict[str, Any], filepath: str) -> str:
    r2_validate(config)
    key = r2_object_key(filepath)
    content_type = mimetypes.guess_type(filepath)[0] or "application/octet-stream"
    body = Path(filepath).read_bytes()
    _r2_request(config, "PUT", f"{config['bucket']}/{key}", body, content_type)
    return r2_public_url(config, key)


# ---------- 聚合图床 / ImgBB（用户自己账号的 API 密钥） ----------

def _token_request(request: urllib.request.Request) -> dict[str, Any]:
    """发请求并返回 JSON。HTTP 错误也可能带 JSON 正文，一并交给调用方判断。"""
    request.add_header("User-Agent", TOKEN_USER_AGENT)
    request.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=TOKEN_TIMEOUT) as response:
            status, raw = int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise TokenHostError(f"连不上图床：{exc.reason}") from exc
    except TimeoutError as exc:
        raise TokenHostError("连接图床超时。") from exc
    try:
        body = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    body["_status"] = status
    return body


def _token_error_text(body: dict[str, Any]) -> str:
    error = body.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    text = body.get("msg") or body.get("detail") or message or ""
    return str(text)[:200]


def _token_is_rejected(body: dict[str, Any]) -> bool:
    # 聚合图床：Invalid API key；ImgBB：Invalid API v1 key.（HTTP 400）
    return body["_status"] in (401, 403) or "invalid api" in _token_error_text(body).lower()


def _token_raise_for(body: dict[str, Any], label: str) -> None:
    detail = _token_error_text(body)
    if _token_is_rejected(body):
        raise TokenAuthError(f"{label} 不接受这个密钥（{detail or body['_status']}）。")
    if body["_status"] == 429:
        raise TokenHostError(f"{label} 上传太频繁，免费额度有每小时上限，稍后再试。")
    raise TokenHostError(f"{label} 返回 HTTP {body['_status']}：{detail or '没有错误说明'}")


def _token_validate(config: dict[str, Any]) -> dict[str, str]:
    provider = TOKEN_PROVIDERS[config["provider"]]
    if not config.get("token"):
        raise TokenHostError(f"还没有保存 {provider['label']} 的密钥。")
    return provider


def _token_post(config: dict[str, Any], file_part: tuple[str, str, str, bytes] | None) -> dict[str, Any]:
    """向上传接口发表单。聚合图床的密钥放 token 字段（放请求头时 /upload 不认）；
    ImgBB 的文档只给了 key 查询参数。"""
    url = TOKEN_PROVIDERS[config["provider"]]["upload_url"]
    boundary = uuid.uuid4().hex
    payload = b""
    if config["provider"] == "imgbb":
        url = f"{url}?{urllib.parse.urlencode({'key': config['token']})}"
    else:
        payload += (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="token"\r\n\r\n'
            f"{config['token']}\r\n"
        ).encode()
    if file_part:
        field, filename, content_type, data = file_part
        payload += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode() + data + b"\r\n"
    payload += f"--{boundary}--\r\n".encode()
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    return _token_request(urllib.request.Request(url, data=payload, method="POST", headers=headers))


def check_token(config: dict[str, Any]) -> None:
    """只校验密钥和网络，不上传文件。

    两家都没有和上传共用鉴权的只读接口，所以发一个不带图片的上传请求：
    密钥无效会被明确拒绝，密钥有效则报「缺少图片」，后者是预期结果。"""
    provider = _token_validate(config)
    body = _token_post(config, None)
    if _token_is_rejected(body) or body["_status"] >= 500 or body["_status"] == 429:
        _token_raise_for(body, provider["label"])


def _token_extract_url(body: dict[str, Any]) -> Any:
    data = body.get("data")
    return data.get("url") if isinstance(data, dict) else body.get("url")


def token_upload(config: dict[str, Any], filepath: str) -> str:
    provider = _token_validate(config)
    # 文件名用内容 hash：公开的是图片，不必把本地文件名一起传上去
    extension = os.path.splitext(filepath)[1].lower() or ".jpg"
    filename = f"{file_hash(filepath)[:16]}{extension}"
    content_type = mimetypes.guess_type(filepath)[0] or "application/octet-stream"
    field = "image" if config["provider"] == "imgbb" else "file"
    body = _token_post(config, (field, filename, content_type, Path(filepath).read_bytes()))
    if body["_status"] >= 400 or body.get("err") not in (None, 0):
        _token_raise_for(body, provider["label"])
    public_url = _token_extract_url(body)
    if not isinstance(public_url, str) or not public_url.startswith(("http://", "https://")):
        raise TokenHostError(f"{provider['label']} 的响应里没有有效的图片地址。")
    return public_url


# ---------- Cloudinary（用户自己账号的 Cloud name + API Key + API Secret） ----------

def cloudinary_validate(config: dict[str, Any]) -> None:
    missing = cloudinary_missing_keys(config)
    if missing:
        raise CloudinaryError("Cloudinary 配置缺少：" + "、".join(missing))
    name = str(config["cloud_name"])
    if not name.isascii() or not all(char.isalnum() or char in "-_" for char in name):
        raise CloudinaryError("Cloud name 只能有字母、数字、短横线和下划线，请从控制台原样复制。")


def cloudinary_signature(params: dict[str, str], api_secret: str) -> str:
    """Upload API 的签名：参数（不含 file、api_key 等）按名排序拼成 a=1&b=2，接上 API Secret 取 SHA-1。"""
    to_sign = "&".join(f"{name}={params[name]}" for name in sorted(params))
    return hashlib.sha1((to_sign + api_secret).encode("utf-8")).hexdigest()


def _cloudinary_url(config: dict[str, Any], path: str) -> str:
    return f"{CLOUDINARY_API_BASE}/v1_1/{config['cloud_name']}/{path}"


def _cloudinary_request(request: urllib.request.Request) -> tuple[int, dict[str, Any]]:
    """发请求，返回状态码和 JSON 正文。出错时正文里也有 {"error": {"message": ...}}，一并交给调用方。"""
    request.add_header("User-Agent", TOKEN_USER_AGENT)
    request.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=CLOUDINARY_TIMEOUT) as response:
            status, raw = int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise CloudinaryError(f"连不上 Cloudinary：{exc.reason}") from exc
    except TimeoutError as exc:
        raise CloudinaryError("连接 Cloudinary 超时。") from exc
    try:
        body = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        body = {}
    return status, body if isinstance(body, dict) else {}


def _cloudinary_raise_for(status: int, body: dict[str, Any]) -> None:
    error = body.get("error")
    detail = str((error.get("message") if isinstance(error, dict) else error) or "")[:200]
    # 401：API Key / Secret 不对；404：没有这个 Cloud name
    if status in (401, 403, 404):
        raise CloudinaryAuthError(f"Cloudinary 不接受这组 Cloud name / API Key / API Secret（{detail or status}）。")
    if status in (420, 429):
        raise CloudinaryError("Cloudinary 请求太频繁，或本月免费额度已用完，稍后再试。")
    raise CloudinaryError(f"Cloudinary 返回 HTTP {status}：{detail or '没有错误说明'}")


def check_cloudinary(config: dict[str, Any]) -> None:
    """用 Admin API 的 /ping 校验三项凭据，不上传、不耗额度。"""
    cloudinary_validate(config)
    credentials = base64.b64encode(f"{config['api_key']}:{config['api_secret']}".encode()).decode()
    request = urllib.request.Request(
        _cloudinary_url(config, "ping"), method="GET", headers={"Authorization": f"Basic {credentials}"}
    )
    status, body = _cloudinary_request(request)
    if status != 200 or body.get("status") != "ok":
        _cloudinary_raise_for(status, body)


def cloudinary_public_id(filepath: str) -> str:
    # 用内容 hash 当 public_id：同一张图重复上传落在同一个地址，也不把本地文件名传上去
    return f"{CLOUDINARY_FOLDER}/{file_hash(filepath)[:16]}"


def cloudinary_upload(config: dict[str, Any], filepath: str) -> str:
    cloudinary_validate(config)
    params = {"public_id": cloudinary_public_id(filepath), "timestamp": str(int(time.time()))}
    fields = {**params, "api_key": config["api_key"], "signature": cloudinary_signature(params, config["api_secret"])}
    extension = os.path.splitext(filepath)[1].lower() or ".jpg"
    content_type = mimetypes.guess_type(filepath)[0] or "application/octet-stream"
    boundary = uuid.uuid4().hex
    payload = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    )
    payload += (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{file_hash(filepath)[:16]}{extension}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode() + Path(filepath).read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        _cloudinary_url(config, "image/upload"),
        data=payload,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    status, body = _cloudinary_request(request)
    if status >= 400 or "error" in body:
        _cloudinary_raise_for(status, body)
    public_url = body.get("secure_url") or body.get("url")
    if not isinstance(public_url, str) or not public_url.startswith(("http://", "https://")):
        raise CloudinaryError("Cloudinary 的响应里没有有效的图片地址。")
    return public_url


# ---------- 检测 ----------

def _picgo_was_set_up() -> bool:
    """能看出用户用过 PicGo 吗？用过的人只是没开软件，不该被引导去注册别的图床。"""
    if os.environ.get("PICGO_API_URL") or _section("picgo"):
        return True
    home = Path.home()
    appdata = os.environ.get("APPDATA")
    candidates = [
        home / ".picgo" / "config.json",
        home / ".config" / "picgo" / "data.json",
        home / "Library" / "Application Support" / "picgo" / "data.json",
    ]
    if appdata:
        candidates.append(Path(appdata) / "picgo" / "data.json")
    return any(path.is_file() for path in candidates)


def _not_configured(backend: str | None, message: str) -> dict[str, Any]:
    return {
        "state": "not_configured",
        "backend": backend,
        "message": message,
        "setup_command": f'python "{SETUP_SCRIPT}"',
    }


def detect_status(explicit: str | None = None) -> dict[str, Any]:
    """判断图床处于 ready / not_configured / unavailable 中的哪一种。"""
    backend = select_backend(explicit)
    if backend in TOKEN_PROVIDERS and not load_token_config(backend)["token"]:
        return _not_configured(backend, f"还没有保存 {TOKEN_PROVIDERS[backend]['label']} 的密钥。")
    missing_cloudinary = cloudinary_missing_keys(load_cloudinary_config())
    if backend == "cloudinary" and len(missing_cloudinary) == len(CLOUDINARY_KEYS):
        return _not_configured(backend, "还没有保存 Cloudinary 的 Cloud name、API Key 和 API Secret。")
    try:
        if backend == "r2":
            check_r2(load_r2_config())
        elif backend in TOKEN_PROVIDERS:
            check_token(load_token_config(backend))
        elif backend == "cloudinary":
            check_cloudinary(load_cloudinary_config())
        else:
            check_picgo(load_config())
    except (PicGoError, R2Error, TokenHostError, CloudinaryError) as exc:
        missing_r2 = r2_missing_keys(load_r2_config())
        half_done_r2 = 0 < len(missing_r2) < len(R2_REQUIRED_KEYS)
        half_done_cloudinary = 0 < len(missing_cloudinary) < len(CLOUDINARY_KEYS)
        if backend == "picgo" and not _pinned_backend(explicit):
            if half_done_r2:
                message = "R2 配置没填全，缺少：" + "、".join(missing_r2)
                return {"state": "unavailable", "backend": "r2", "message": message}
            if half_done_cloudinary:
                message = "Cloudinary 配置没填全，缺少：" + "、".join(missing_cloudinary)
                return {"state": "unavailable", "backend": "cloudinary", "message": message}
            if not _picgo_was_set_up():
                return _not_configured(None, "还没有配置图床。")
            message = f"检测到用过 PicGo，但现在连不上，请先打开 PicGo。（{exc}）"
            return {"state": "unavailable", "backend": backend, "message": message}
        return {"state": "unavailable", "backend": backend, "message": str(exc)}
    return {"state": "ready", "backend": backend, "message": "图床可用。"}


def print_not_configured(status: dict[str, Any]) -> None:
    print(f"✗ {status['message']}", file=sys.stderr)
    print("  图床就是把图片放到网上、换来一个网址的地方。公众号只认网址，认不出你电脑里的图片。", file=sys.stderr)
    print("  运行下面这条命令，查看 3 分钟配置步骤和免费申请链接：", file=sys.stderr)
    print(f"    {status['setup_command']}", file=sys.stderr)


def run_check(explicit: str | None, as_json: bool) -> int:
    status = detect_status(explicit)
    if as_json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    elif status["state"] == "not_configured":
        print_not_configured(status)
    elif status["state"] == "unavailable":
        print(f"✗ {status['backend']} 检查失败：{status['message']}", file=sys.stderr)
        print(f"  配置文件：{CONFIG_FILE}", file=sys.stderr)
    else:
        backend = status["backend"]
        if backend == "r2":
            config = load_r2_config()
            print(f"✓ R2 可用 | bucket={config['bucket']} | 域名={config['domain']}")
        elif backend in TOKEN_PROVIDERS:
            print(f"✓ {TOKEN_PROVIDERS[backend]['label']} 可用 | 密钥已保存")
        elif backend == "cloudinary":
            print(f"✓ Cloudinary 可用 | cloud={load_cloudinary_config()['cloud_name']} | 密钥已保存")
        else:
            config = load_config()
            auth = "已启用" if config["server_secret"] else "未启用"
            print(f"✓ PicGo Server 可用 | api={config['api_url']} | 鉴权={auth}")
        print(f"缓存文件: {CACHE_FILE}")
    return 0 if status["state"] == "ready" else 2


# ---------- 缓存 ----------

def file_hash(filepath: str) -> str:
    digest = hashlib.sha256()
    with open(filepath, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_r2_config(config: dict[str, Any]) -> bool:
    return "account_id" in config


def _is_token_config(config: dict[str, Any]) -> bool:
    return "provider" in config


def _is_cloudinary_config(config: dict[str, Any]) -> bool:
    return "cloud_name" in config


def cache_key(config: dict[str, Any], filepath: str) -> str:
    """按后端实例隔离缓存，换了图床不会命中旧 URL。"""
    if _is_r2_config(config):
        endpoint = f"r2:{config.get('bucket', '')}@{config.get('domain', '')}"
    elif _is_token_config(config):
        endpoint = f"token:{config['provider']}"
    elif _is_cloudinary_config(config):
        endpoint = f"cloudinary:{config['cloud_name']}"
    else:
        endpoint = config["api_url"].rstrip("/")
    return hashlib.sha256(f"{endpoint}\0{file_hash(filepath)}".encode()).hexdigest()


def load_cache() -> dict[str, str]:
    raw = _read_json(CACHE_FILE) or _read_json(LEGACY_CACHE_FILE)
    return {str(key): value for key, value in raw.items() if isinstance(value, str)}


def save_cache(cache: dict[str, str]) -> bool:
    """Persist cache when possible without discarding successful upload results.

    Sandboxed runners may allow the upload request but deny writes under the user's home
    directory. Cache failure must not turn an already-successful upload into a failed run,
    otherwise a retry uploads the same files again.
    """
    try:
        HOME_CFG.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"⚠ 上传已完成，但缓存写入失败：{CACHE_FILE} ({exc})", file=sys.stderr)
        return False
    return True


def upload_one(path: str, config: dict[str, Any], cache: dict[str, str]) -> str:
    if path.startswith(("http://", "https://")):
        return path
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    key = cache_key(config, path)
    if key in cache:
        return cache[key]
    if _is_r2_config(config):
        url = r2_upload(config, path)
    elif _is_token_config(config):
        url = token_upload(config, path)
    elif _is_cloudinary_config(config):
        url = cloudinary_upload(config, path)
    else:
        url = picgo_upload(config, path)
    cache[key] = url
    return url


def _pop_option(args: list[str], name: str) -> str | None:
    """取出 --name value 或 --name=value，并从 args 中移除。"""
    for index, arg in enumerate(args):
        if arg == name and index + 1 < len(args):
            value = args[index + 1]
            del args[index : index + 2]
            return value
        if arg.startswith(name + "="):
            value = arg.split("=", 1)[1]
            del args[index]
            return value
    return None


def main() -> int:
    args = sys.argv[1:]
    backend_option = _pop_option(args, "--backend")
    as_json = "--json" in args
    check = "--check" in args
    files = [arg for arg in args if not arg.startswith("--")]

    try:
        backend = select_backend(backend_option)
    except ValueError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2

    if check:
        return run_check(backend_option, as_json)

    if not files:
        print(
            f"用法: upload_image.py <图片...> | --check | --json <图片...> | --backend {'|'.join(BACKENDS)}",
            file=sys.stderr,
        )
        return 2

    # 从没配过图床的人，给配置引导，而不是每张图都报一遍「连不上 PicGo」
    needs_host = any(not path.startswith(("http://", "https://")) for path in files)
    if needs_host and backend == "picgo" and not _pinned_backend(backend_option):
        status = detect_status(backend_option)
        if status["state"] == "not_configured":
            print_not_configured(status)
            return 2

    if backend == "r2":
        config = load_r2_config()
    elif backend in TOKEN_PROVIDERS:
        config = load_token_config(backend)
    elif backend == "cloudinary":
        config = load_cloudinary_config()
    else:
        config = load_config()

    try:
        if backend == "r2":
            r2_validate(config)
        elif backend in TOKEN_PROVIDERS:
            _token_validate(config)
        elif backend == "cloudinary":
            cloudinary_validate(config)
        else:
            validate_config(config)
    except (PicGoError, R2Error, TokenHostError, CloudinaryError) as exc:
        print(f"✗ {backend} 配置无效：{exc}", file=sys.stderr)
        print(f"  请检查环境变量或修改 {CONFIG_FILE}", file=sys.stderr)
        return 2

    cache = load_cache()
    result: dict[str, str] = {}
    failed: list[tuple[str, str]] = []
    for path in files:
        try:
            result[path] = upload_one(path, config, cache)
        except Exception as exc:  # 单张失败不影响其余
            failed.append((path, str(exc)))
    save_cache(cache)

    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for path, url in result.items():
            print(f"{path}\t{url}")
    for path, error in failed:
        print(f"✗ 上传失败 {path}: {error}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
