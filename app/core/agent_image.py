# -*- coding: utf-8 -*-
"""AO Agent 图像生成层：generate_image 工具 + 可切换的云端图像后端档案（v1）。

设计口径（2026-12-29 与用户对齐）：
  · 主 LLM 不换脑：画图是**工具**（输出器官）—— 主模型按需调用
    `generate_image(prompt, size?)`，图像模型生成图片并落盘，系统负责把图片
    展示/发送给用户；主模型只收到本地路径与元数据，不接触 base64 图片字节；
  · 后端独立于主模型与视觉模型：
      - 云端 OpenAI 兼容 `POST {base}/images/generations`（如阿里云百炼
        qwen-image-2.1-pro / 智谱 CogView 等）；
      - 单真源 `data/agent_image.json`；`/image` 命令查看 / 改模型 / 改默认尺寸；
  · 默认关闭（`CC_IMAGE_GEN=0`）：启用后才会向模型暴露 generate_image 工具；
    每轮最多 `CC_IMAGE_GEN_MAX_PER_TURN` 张（默认 2），单次超时默认 120s，
    生成图片落盘后保留最近 `CC_IMAGE_GEN_KEEP` 张（默认 100）；
  · 首版只做文字生成图片（不传 image 参数，不做改图/图生图）；
  · 安全约束：API Key 只来自环境变量（档案只存变量名，拒绝明文 api_key）；
    只在专用输出目录内写服务端生成的随机文件名；下载服务商返回的 URL 时校验
    公网地址（拒绝回环/内网/保留地址）并限制大小；日志不记录 prompt 全文或图片
    内容；错误信息对 Key 做脱敏。
"""

import base64
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from common import log
from core.agent_vision import detect_image_mime

DEFAULT_PROFILE_ID = "cloud"
DEFAULT_CLOUD_MODEL = "qwen-image-2.1-pro"
DEFAULT_CLOUD_LABEL = "云端图像生成 (OpenAI 兼容)"
DEFAULT_API_KEY_ENV = "CC_IMAGE_GEN_API_KEY"
DEFAULT_TIMEOUT = 120
MIN_TIMEOUT = 5
MAX_TIMEOUT = 600
DEFAULT_MAX_PER_TURN = 2
MIN_MAX_PER_TURN = 1
MAX_MAX_PER_TURN = 5
DEFAULT_KEEP = 100
DEFAULT_SIZE = ""
MAX_PROMPT_CHARS = 1500
MAX_MODEL_CHARS = 120
MAX_SIZE_CHARS = 32
MAX_PATH_CHARS = 500
IMAGE_MAX_BYTES = 20 * 1024 * 1024            # 单张生成图片落盘上限
MAX_API_RESPONSE_BYTES = 32 * 1024 * 1024     # JSON 响应上限（含 b64_json）
MAX_URL_BYTES = IMAGE_MAX_BYTES
URL_TIMEOUT_MAX = 60
_SIZE_RE = re.compile(r"^\d{2,4}x\d{2,4}$", re.IGNORECASE)
_TRUTHY = ("1", "true", "yes", "on")

GENERATE_IMAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "generate_image",
        "description": (
            "用独立的图像生成模型根据文字提示词画一张图片并发给用户。"
            "当用户要求画图、生成图片、出图或要一张…的图时调用。"
            "prompt 要写成清晰、具体、可直接生成的画面描述（主体、场景、风格、"
            "构图、光线、色彩等，可按需补充细节）；不要把「帮我画」「给我生成」"
            "之类的对话语气写进 prompt。可选 size 例如 1024x1024 或 auto；"
            "不同服务商支持的尺寸不同，不确定时就省略不传（使用默认尺寸）。"
            "一次调用生成 1 张，每轮最多生成 2 张；只支持文字生成图片，"
            "不支持修改已有图片或基于图片生成。"
            "生成成功后图片会由系统自动展示/发送给用户：回复里不要输出本地文件"
            "路径、不要伪造 Markdown 图片链接，也不要在没调用工具时假装已经生成；"
            "工具返回失败时如实告诉用户失败原因。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": (
                        "图像生成提示词（主体、场景、风格、构图、光线、色彩等；"
                        f"≤{MAX_PROMPT_CHARS} 字）"
                    ),
                },
                "size": {
                    "type": "string",
                    "description": (
                        "可选：图片尺寸，例如 1024x1024 或 auto（不同服务商支持不同；"
                        "不确定就不传）"
                    ),
                },
            },
            "required": ["prompt"],
        },
    },
}

IMAGE_TOOLS = [GENERATE_IMAGE_TOOL]


class ImageGenError(Exception):
    """图像生成错误（中文，直接回给模型/用户）。"""


def _clip(s, n):
    s = str(s or "")
    return s if len(s) <= n else s[:n] + "…"


def _clamp_int(val, lo, hi, default):
    try:
        v = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _as_pos_int(val, default):
    try:
        v = int(val)
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def _normalize_base_url(base_url):
    base = (base_url or "").strip().rstrip("/")
    if base and "://" not in base:
        host = base.split("/", 1)[0].split(":", 1)[0].lower()
        scheme = "http" if host in ("127.0.0.1", "localhost", "::1") else "https"
        base = f"{scheme}://{base}"
    return base


def _generations_url(base_url):
    base = _normalize_base_url(base_url)
    if not base:
        return ""
    if base.rstrip("/").endswith("/images/generations"):
        return base
    return base + "/images/generations"


def _redact(text, secret):
    if secret and text and len(secret) >= 4 and secret in text:
        return text.replace(secret, "***")
    return text


def _valid_size(value):
    """校验可选尺寸：'' / 'auto' / '宽x高'（纯语法校验，范围由服务商决定）。"""
    s = str(value or "").strip()
    if not s:
        return True, ""
    if len(s) > MAX_SIZE_CHARS:
        return False, f"图片尺寸太长（> {MAX_SIZE_CHARS} 字符）"
    if s.lower() == "auto":
        return True, "auto"
    if not _SIZE_RE.match(s):
        return False, "图片尺寸格式应为「宽x高」（如 1024x1024）或 auto；不确定请留空"
    w, h = s.lower().split("x", 1)
    # 只做显然不合理的范围拦截；具体上下限以服务商为准。
    if not (64 <= int(w) <= 8192 and 64 <= int(h) <= 8192):
        return False, "图片尺寸超出常见范围（宽/高应在 64~8192 之间；不确定请留空）"
    return True, f"{int(w)}x{int(h)}"


def _valid_model(value):
    m = str(value or "").strip()
    if not m:
        return False, "图像模型名不能为空"
    if len(m) > MAX_MODEL_CHARS:
        return False, f"图像模型名太长（> {MAX_MODEL_CHARS} 字符）"
    if any(c.isspace() or ord(c) < 32 for c in m):
        return False, "图像模型名不能含空白或控制字符"
    return True, m


def _check_public_url(url):
    """校验下载地址是 http(s) 且解析结果全部为公网地址（防 SSRF）。"""
    try:
        u = urllib.parse.urlsplit(str(url or "").strip())
    except Exception:                              # noqa: BLE001
        raise ImageGenError("图像模型返回的图片地址不合法")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ImageGenError("图像模型返回的图片地址不是 http(s)")
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(u.hostname, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise ImageGenError(f"无法解析图像模型返回的图片地址：{e}")
    if not infos:
        raise ImageGenError("无法解析图像模型返回的图片地址")
    for info in infos:
        try:
            host = str(info[4][0]).split("%", 1)[0]
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise ImageGenError("图像模型返回的图片地址解析结果异常")
        if (not ip.is_global) or ip.is_multicast:
            raise ImageGenError("图像模型返回的图片地址指向内网/本机，已拒绝下载")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_post(url, headers, payload, timeout):
    """POST 请求，返回 `(status, body_bytes)`；HTTP 错误也以状态码返回。"""
    req = urllib.request.Request(url, data=payload, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", None)
                         or resp.getcode() or 200)
            raw = resp.read(MAX_API_RESPONSE_BYTES + 1)
            if len(raw) > MAX_API_RESPONSE_BYTES:
                raise ImageGenError(
                    f"图像模型响应过大（超过 {MAX_API_RESPONSE_BYTES // (1024 * 1024)} MB）")
            return status, raw
    except urllib.error.HTTPError as e:
        try:
            body = e.read(4096)
        except Exception:                          # noqa: BLE001
            body = b""
        return int(e.code), body


def _default_fetch_url(url, timeout, max_bytes=MAX_URL_BYTES):
    """下载图像模型返回的临时图片 URL（校验公网地址 + 大小上限）。"""
    _check_public_url(url)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": "AO-Agent/1.0"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", None) or resp.getcode() or 200)
            if status != 200:
                raise ImageGenError(f"下载生成图片失败：HTTP {status}")
            data = resp.read(max_bytes + 1)
    except ImageGenError:
        raise
    except urllib.error.HTTPError as e:
        raise ImageGenError(f"下载生成图片失败：HTTP {e.code}")
    except (TimeoutError, socket.timeout):
        raise ImageGenError(f"下载生成图片超时（{timeout}s）")
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise ImageGenError(f"下载生成图片超时（{timeout}s）")
        raise ImageGenError(f"下载生成图片失败：{type(reason).__name__}: {reason}")
    except OSError as e:
        raise ImageGenError(f"下载生成图片失败：{type(e).__name__}: {e}")
    if len(data) > max_bytes:
        raise ImageGenError(
            f"生成图片太大（超过 {max_bytes // (1024 * 1024)} MB）")
    if not data:
        raise ImageGenError("下载生成图片失败：返回内容为空")
    return bytes(data)


def _describe_http(status, body, prefix="云端图像模型"):
    snippet = (body or "").strip().replace("\n", " ")[:300]
    if status in (401, 403):
        head = "鉴权失败（检查 API Key）"
    elif status == 429:
        head = "限流 / 配额用尽，稍后再试"
    elif status == 404:
        head = "接口或图像模型不存在（检查图像模型名与 API 地址）"
    elif status == 400:
        head = "请求被拒绝（模型可能不支持该尺寸/参数，或接口格式不兼容）"
    elif status >= 500:
        head = "服务端错误"
    else:
        head = "请求失败"
    text = f"{prefix} {head}：HTTP {status}"
    if snippet:
        text += " " + snippet
    return text


def _decode_b64_image(raw):
    s = str(raw or "").strip()
    if not s:
        return b""
    if s.startswith("data:") and "," in s:
        s = s.split(",", 1)[1]
    s = "".join(s.split())
    try:
        return base64.b64decode(s, validate=False)
    except Exception as e:                         # noqa: BLE001
        raise ImageGenError(f"图像模型返回的 base64 图片无法解码：{e}")


def _extract_image_refs(data):
    """从 OpenAI 兼容响应里取图片引用（b64_json / url）。

    返回 `[{"b64_json": str} | {"url": str}]`。兼容 `data[]` 与部分中转/厂商的
    `images[]`；其它未知形状一律返回空列表由调用方如实报错。
    """
    if not isinstance(data, dict):
        return []
    items = []
    for key in ("data", "images"):
        val = data.get(key)
        if isinstance(val, list):
            items.extend(val)
    refs = []
    for it in items:
        if isinstance(it, str):
            if it.startswith(("http://", "https://")):
                refs.append({"url": it})
            elif it.startswith("data:") or len(it) > 64:
                refs.append({"b64_json": it})
        elif isinstance(it, dict):
            b64 = it.get("b64_json") or it.get("b64") or it.get("base64")
            url = it.get("url") or it.get("image_url") or it.get("imageUrl")
            if isinstance(b64, str) and b64.strip():
                refs.append({"b64_json": b64})
            elif isinstance(url, str) and url.strip():
                refs.append({"url": url.strip()})
    return refs


@dataclass
class ImageProfile:
    """一个图像生成后端档案（首版只有云端 OpenAI 兼容）。"""

    id: str
    provider: str = "openai"
    model: str = ""
    label: str = ""
    base_url: str = ""
    api_key_env: str = DEFAULT_API_KEY_ENV
    size: str = ""
    timeout: int = DEFAULT_TIMEOUT

    @property
    def display_label(self):
        if self.label:
            return self.label
        return DEFAULT_CLOUD_LABEL

    def to_dict(self):
        return {
            "provider": self.provider,
            "label": self.label or self.display_label,
            "model": self.model,
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
            "size": self.size,
            "timeout": int(self.timeout),
        }


def _spec_to_profile(pid, spec, logf, defaults=None):
    defaults = defaults or {}
    if not isinstance(pid, str) or not pid.strip() or len(pid) > 64:
        logf.error("[image] 档案 id %r 不合法 ⇒ 忽略", pid)
        return None
    if not isinstance(spec, dict):
        logf.error("[image] 档案 %r 的配置不是对象 ⇒ 忽略", pid)
        return None
    provider = str(spec.get("provider") or "openai").strip().lower()
    if provider not in ("openai", "cloud"):
        logf.error("[image] 档案 %r 的 provider=%r 不认识（首版只支持 openai/cloud）⇒ 忽略",
                   pid, spec.get("provider"))
        return None
    if spec.get("api_key"):
        logf.error("[image] 档案 %r 里写了明文 `api_key` —— 已忽略。"
                   "请改用 `api_key_env` 指环境变量名，密钥放 `.env`", pid)
    model = str(spec.get("model") or "").strip()
    base_url = str(spec.get("base_url") or "").strip()
    api_key_env = (str(spec.get("api_key_env") or "").strip()
                   or DEFAULT_API_KEY_ENV)
    size_ok, size = _valid_size(spec.get("size", ""))
    if not size_ok:
        logf.error("[image] 档案 %r 的 size=%r 不合法（%s）⇒ 置空",
                   pid, spec.get("size"), size)
        size = ""
    label = str(spec.get("label") or "").strip()
    timeout = _clamp_int(spec.get("timeout"),
                         MIN_TIMEOUT, MAX_TIMEOUT,
                         defaults.get("timeout", DEFAULT_TIMEOUT))
    return ImageProfile(
        id=pid.strip(), provider="openai",
        model=model or defaults.get("model", ""),
        label=label, base_url=base_url, api_key_env=api_key_env,
        size=size, timeout=timeout)


class ImageManager:
    """图像后端档案 + `/image` 命令 + `generate_image` 执行。

    线程安全（写加锁）；每次生成现读当前档案，切换后下一张起生效。
    `post_fn(url, headers, payload, timeout) -> (status, bytes)` 与
    `fetch_fn(url, timeout, max_bytes) -> bytes` 可注入假传输（单测用）。
    """

    def __init__(self, path="", env_profiles=None, default_id=DEFAULT_PROFILE_ID,
                 env=None, log_fn=None, post_fn=None, fetch_fn=None,
                 output_dir="", keep=DEFAULT_KEEP,
                 max_per_turn=DEFAULT_MAX_PER_TURN):
        self.path = path or ""
        self._log = log_fn or log
        self._env = env if env is not None else {}
        self._post = post_fn
        self._fetch = fetch_fn
        self.output_dir = os.path.abspath(output_dir or os.path.join(
            os.getcwd(), "data", "generated"))
        self.keep = max(1, int(keep or DEFAULT_KEEP))
        self.max_per_turn = _clamp_int(max_per_turn, MIN_MAX_PER_TURN,
                                       MAX_MAX_PER_TURN, DEFAULT_MAX_PER_TURN)
        self._lock = threading.Lock()
        self._profiles = {}
        self._file_ok = False
        self._loaded_from_file = False
        self._active = ""
        self._default_id = ""

        loaded = self._load_file()
        active = ""
        if loaded is not None:
            self._profiles, active = loaded
            self._loaded_from_file = True
        else:
            for p in (env_profiles or []):
                if isinstance(p, ImageProfile):
                    self._profiles[p.id] = p
                else:
                    pp = _spec_to_profile(getattr(p, "id", ""), p, self._log)
                    if pp is not None:
                        self._profiles[pp.id] = pp
        if not self._profiles:
            self._log.error("[image] 没有任何可用的图像生成后端档案")
            return
        self._default_id = default_id if default_id in self._profiles \
            else next(iter(self._profiles))
        self._active = active if active in self._profiles else self._default_id
        if active and active not in self._profiles:
            self._log.warning("[image] 档案文件里的 active=%r 不存在 ⇒ 用默认后端 %r",
                              active, self._default_id)
        if (not self._loaded_from_file and self.path
                and not os.path.exists(self.path)):
            self._save(self._active)
            self._log.info("[image] 初始化图像生成档案 %s（默认 %s）",
                           self.path, self._default_id)
        elif self._loaded_from_file:
            self._log.info("[image] 载入 %d 个图像生成档案：%s（当前 %s）",
                           len(self._profiles), "、".join(self._profiles),
                           self._active)

    # —— 读 / 写文件 ——

    def _load_file(self):
        if not self.path or not os.path.exists(self.path):
            return None
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
        except Exception as e:                     # noqa: BLE001
            self._log.error("[image] 读 %s 失败（%s: %s）⇒ 改用 .env 种子档案",
                            self.path, type(e).__name__, e)
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), dict):
            self._log.error("[image] %s 顶层缺少 profiles 对象 ⇒ 改用 .env 种子档案",
                            self.path)
            return None
        profiles = {}
        for pid, spec in raw["profiles"].items():
            p = _spec_to_profile(pid, spec, self._log)
            if p is not None:
                profiles[p.id] = p
        if not profiles:
            self._log.error("[image] %s 里没有合法档案 ⇒ 改用 .env 种子档案",
                            self.path)
            return None
        self._file_ok = True
        return profiles, str(raw.get("active") or "").strip()

    def _save(self, active_id):
        if not self.path:
            return True
        payload = {
            "active": active_id,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "profiles": {pid: p.to_dict() for pid, p in self._profiles.items()},
        }
        tmp = self.path + ".tmp"
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            return True
        except Exception as e:                     # noqa: BLE001
            self._log.error("[image] 写 %s 失败：%s", self.path, e)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            return False

    # —— 查询 ——

    def profiles(self):
        return list(self._profiles.values())

    def get(self, pid):
        return self._profiles.get(pid)

    def current_id(self):
        return self._active

    def current(self):
        p = self._profiles.get(self._active)
        if p is None:
            if not self._profiles:
                return ImageProfile(id=DEFAULT_PROFILE_ID,
                                    model=DEFAULT_CLOUD_MODEL)
            p = next(iter(self._profiles.values()))
        return p

    @property
    def default_id(self):
        return self._default_id

    def _resolve_key(self, profile):
        name = (profile.api_key_env or "").strip() or DEFAULT_API_KEY_ENV
        v = (self._env or {}).get(name) if self._env else None
        if not v:
            v = os.environ.get(name, "")
        return v or ""

    # —— 改模型 / 改默认尺寸 ——

    def set(self, model=None, size=None, actor=""):
        with self._lock:
            p = self._profiles.get(self._active)
            if p is None:
                return False, "没有可用的图像生成档案"
            new_model = None
            new_size = None
            if model is not None and str(model).strip() != "":
                ok, m = _valid_model(model)
                if not ok:
                    return False, m
                new_model = m
            if size is not None:
                ok, sz = _valid_size(size)
                if not ok:
                    return False, sz
                new_size = sz
            changed_model = new_model is not None and new_model != p.model
            changed_size = new_size is not None and new_size != p.size
            if not changed_model and not changed_size:
                return True, (f"当前图像模型已经是 `{p.model or '（未配置）'}`"
                              + (f"，默认尺寸 `{p.size}`" if p.size else "，尺寸由服务商决定")
                              + "，没有改动")
            old_model, old_size = p.model, p.size
            if changed_model:
                p.model = new_model
            if changed_size:
                p.size = new_size
            if not self._save(self._active):
                p.model, p.size = old_model, old_size
                return False, "写不进图像档案文件（见日志）；这次修改**没有生效**"
            if changed_model:
                self._log.info("[image] 修改图像模型 %r → %r（by %s）",
                               old_model, p.model, actor or "?")
            if changed_size:
                self._log.info("[image] 修改图像默认尺寸 %r → %r（by %s）",
                               old_size, p.size, actor or "?")
            msg = "已更新图像生成设置："
            parts = []
            if changed_model:
                parts.append(f"模型 `{p.model}`")
            if changed_size:
                parts.append(f"默认尺寸 `{p.size or '由服务商决定'}`")
            return True, msg + "，".join(parts)

    # —— 原生 `/image` 命令 ——

    def _list_text(self):
        cur = self.current()
        lines = [
            f"🖼 **当前图像生成后端**：`{cur.id}` — {cur.display_label} · "
            f"`{cur.model or '（未配置）'}`",
            f"> 接口：{cur.base_url or '（未配置）'}"
            f" · 默认尺寸：{cur.size or '由服务商决定'}"
            f" · Key 环境变量 `{cur.api_key_env}`"
            f" · 超时 {cur.timeout}s · 每轮最多 {self.max_per_turn} 张",
            "",
            "**用法**：",
            "· `/image <模型名>`：切换图像模型（写入图像档案文件，下一张起生效）；",
            "· `/image size 1024x1024`（或 `auto`）：设置默认尺寸；",
            "· `/image size default`：清空默认尺寸（由服务商决定）。",
            "> 主模型（`/model`）与视觉识图（`/vision`）互不影响；"
            "图像生成默认关闭，启用开关 `CC_IMAGE_GEN` 在 Web 配置页 / `.env` 中设置。",
        ]
        return "\n".join(lines)

    def command(self, arg, actor=""):
        arg = (arg or "").strip()
        if not self._profiles:
            return "❌ 没有可用的图像生成档案（见日志）。"
        if not arg or arg.lower() in ("list", "ls"):
            return self._list_text()
        parts = arg.split()
        if parts[0].lower() == "size":
            if len(parts) < 2 or parts[1].lower() in ("default", "reset", "默认", "-"):
                ok, msg = self.set(size="", actor=actor)
            else:
                ok, msg = self.set(size=" ".join(parts[1:]), actor=actor)
            if not ok:
                return f"❌ {msg}"
            return f"✅ {msg}\n\n> **下一张图片起生效**；主模型与视觉识图不受影响。"
        if parts[0].lower() in ("cloud", "openai", "online"):
            model = " ".join(parts[1:]).strip()
        else:
            model = arg
        if not model:
            return "❌ 请提供图像模型名，例如 `/image qwen-image-2.1-pro`。"
        ok, msg = self.set(model=model, actor=actor)
        if not ok:
            return f"❌ {msg}"
        return f"✅ {msg}\n\n> **下一张图片起生效**；主模型（`/model`）与视觉（`/vision`）不受影响。"

    # —— 生成执行 ——

    def _post_json(self, url, headers, payload_obj, timeout, prefix):
        payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        fn = self._post if self._post is not None else _default_post
        try:
            status, raw = fn(url, headers, payload, timeout)
        except ImageGenError:
            raise
        except TimeoutError:
            raise ImageGenError(f"{prefix}响应超时（{timeout}s）")
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise ImageGenError(f"{prefix}响应超时（{timeout}s）")
            raise ImageGenError(f"连不上{prefix}：{type(reason).__name__}: {reason}")
        except (ConnectionError, OSError) as e:
            raise ImageGenError(f"连不上{prefix}：{type(e).__name__}: {e}")
        except Exception as e:                     # noqa: BLE001
            raise ImageGenError(f"{prefix}请求失败：{type(e).__name__}: {e}")
        return int(status or 0), (raw or b"")

    def _fetch_remote_image(self, url, timeout):
        fn = self._fetch if self._fetch is not None else _default_fetch_url
        try:
            data = fn(url, timeout, MAX_URL_BYTES)
        except ImageGenError:
            raise
        except Exception as e:                     # noqa: BLE001
            raise ImageGenError(f"下载生成图片失败：{type(e).__name__}: {e}")
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ImageGenError("下载生成图片失败：返回内容为空")
        if len(data) > MAX_URL_BYTES:
            raise ImageGenError(
                f"生成图片太大（超过 {MAX_URL_BYTES // (1024 * 1024)} MB）")
        return bytes(data)

    def _save_image_bytes(self, data):
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ImageGenError("图像模型返回了空图片")
        if len(data) > IMAGE_MAX_BYTES:
            raise ImageGenError(
                f"生成图片太大（{len(data)} 字节，上限 {IMAGE_MAX_BYTES} 字节）")
        mime, ext = detect_image_mime(bytes(data[:16]))
        if not mime or not ext:
            raise ImageGenError("图像模型返回的内容不是可识别的图片（支持 PNG/JPEG/GIF/WebP/BMP）")
        os.makedirs(self.output_dir, exist_ok=True)
        name = "img-" + time.strftime("%Y%m%d-%H%M%S") + "-" + \
            secrets.token_hex(4) + ext
        path = os.path.join(self.output_dir, name)
        tmp = path + ".part"
        try:
            with open(tmp, "wb") as f:
                f.write(bytes(data))
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        except OSError as e:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise ImageGenError(f"保存生成图片失败：{e}")
        self._prune_outputs()
        return path, mime, ext

    def _prune_outputs(self):
        """保留最近 keep 张 `img-*` 生成图片，其余删除（失败不影响本次）。"""
        try:
            names = []
            for n in os.listdir(self.output_dir):
                if not n.startswith("img-"):
                    continue
                p = os.path.join(self.output_dir, n)
                if os.path.isfile(p):
                    try:
                        names.append((os.path.getmtime(p), n))
                    except OSError:
                        pass
            names.sort(reverse=True)
            for _, n in names[self.keep:]:
                try:
                    os.remove(os.path.join(self.output_dir, n))
                except OSError:
                    pass
        except OSError:
            pass

    def _generate(self, prompt, size=None):
        profile = self.current()
        if not profile or not profile.model:
            raise ImageGenError("图像生成模型未配置（发 `/image` 查看，或 `/image <模型名>`）")
        if profile.provider not in ("openai", "cloud"):
            raise ImageGenError(f"不支持的图像生成后端 provider：{profile.provider!r}")
        key = self._resolve_key(profile)
        if not key:
            name = (profile.api_key_env or "").strip() or DEFAULT_API_KEY_ENV
            raise ImageGenError(
                "云端图像模型缺少 API Key：请在 Web 配置「图像生成 → 图像模型 API Key」"
                f"填写（或设置环境变量 `{name}`）")
        base = _normalize_base_url(profile.base_url)
        if not base:
            raise ImageGenError("图像模型缺少 API 地址：请配置 `CC_IMAGE_GEN_BASE_URL`"
                                "（留空会沿用主力大模型 API 地址）")
        url = _generations_url(base)
        size_ok, sz = _valid_size(size if size not in (None, "") else profile.size)
        if not size_ok:
            raise ImageGenError(sz)
        body = {"model": profile.model, "prompt": prompt, "n": 1}
        if sz:
            body["size"] = sz
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + key}
        t0 = time.time()
        status, raw = self._post_json(url, headers, body, profile.timeout,
                                      "云端图像模型")
        text = raw.decode("utf-8", "replace")
        if status != 200:
            raise ImageGenError(_redact(
                _describe_http(status, text, "云端图像模型"), key))
        try:
            data = json.loads(text)
        except Exception as e:                     # noqa: BLE001
            raise ImageGenError(_redact(f"云端图像模型返回无法解析：{e}", key))
        if not isinstance(data, dict):
            raise ImageGenError("云端图像模型返回格式异常（顶层不是对象）")
        if data.get("error"):
            err = data.get("error")
            if isinstance(err, dict):
                err = err.get("message") or json.dumps(err, ensure_ascii=False)
            raise ImageGenError(_redact(
                f"云端图像模型返回错误：{_clip(err, 300)}", key))
        refs = _extract_image_refs(data)
        if not refs:
            raise ImageGenError("云端图像模型返回里没有图片（缺少 data[].b64_json / url）")
        ref = refs[0]
        if ref.get("b64_json"):
            image_bytes = _decode_b64_image(ref["b64_json"])
        else:
            fetch_timeout = min(max(5, int(profile.timeout)), URL_TIMEOUT_MAX)
            image_bytes = self._fetch_remote_image(ref["url"], fetch_timeout)
        path, mime, ext = self._save_image_bytes(image_bytes)
        ms = int((time.time() - t0) * 1000)
        log.info("[image] generate_image ok backend=%s model=%s size=%s "
                 "bytes=%d mime=%s ms=%d prompt_chars=%d",
                 profile.id, profile.model, sz or "default", len(image_bytes),
                 mime, ms, len(prompt))
        return {
            "ok": True,
            "image_path": path,
            "mime": mime,
            "ext": ext,
            "bytes": len(image_bytes),
            "size": sz or "",
            "backend": profile.id,
            "provider": profile.provider,
            "model": profile.model,
            "ms": ms,
            "prompt_chars": len(prompt),
            "note": (
                "图片已生成并保存，系统会自动展示/发送给用户；"
                "请在回复里简短说明画了什么，不要输出本地文件路径或伪造图片链接。"
            ),
        }

    def generate_image(self, prompt=None, size=None):
        """调用当前图像后端生成一张图，返回结构化结果（不抛异常，失败 ok=False）。"""
        try:
            if not isinstance(prompt, str) or not prompt.strip():
                raise ImageGenError("prompt 不能为空")
            p = " ".join(prompt.split()) if "\n" not in prompt else prompt.strip()
            if not p:
                raise ImageGenError("prompt 不能为空")
            if len(p) > MAX_PROMPT_CHARS:
                raise ImageGenError(f"prompt 太长（> {MAX_PROMPT_CHARS} 字）")
            sz = size if isinstance(size, str) else ""
            return self._generate(p, size=sz)
        except ImageGenError as e:
            log.warning("[image] generate_image 失败：%s", e)
            return {"ok": False, "error": str(e)}

    # —— 工具入口（EdgeRunner `_exec_tool` 调用）——

    def run_tool(self, name, args):
        args = args if isinstance(args, dict) else {}
        if name != "generate_image":
            return {"ok": False, "error": f"未知工具 {name}"}
        return self.generate_image(args.get("prompt"), args.get("size"))


# —— 配置工厂（edge_app 装配时调用）——

def image_manager_from_env(get, get_int=None, get_bool=None, env=None,
                           root=None, fallback_cloud=None,
                           post_fn=None, fetch_fn=None, output_dir=None):
    """按 `.env` 构建 ImageManager；默认关闭，`CC_IMAGE_GEN=1` 才启用。

    配置项：
        CC_IMAGE_GEN=0               设 1 启用（默认关闭；不启用不暴露 generate_image）
        CC_IMAGE_GEN_BASE_URL=       OpenAI 兼容图像接口 base_url（留空沿用
                                     CC_CLOUD_BASE_URL / 主云端档案；阿里云百炼
                                     请填控制台给每人的专属地址）
        CC_IMAGE_GEN_API_KEY=        图像模型 API Key（独立 Key；同厂商可填同一个）
        CC_IMAGE_GEN_MODEL=          qwen-image-2.1-pro
        CC_IMAGE_GEN_SIZE=           默认尺寸（如 1024x1024 / auto；留空由服务商决定）
        CC_IMAGE_GEN_TIMEOUT=120     单次生成超时秒数
        CC_IMAGE_GEN_MAX_PER_TURN=2  每轮最多生成张数（1~5）
        CC_IMAGE_GEN_KEEP=100        本地生成图片保留最近张数
        CC_IMAGE_GEN_FILE=           档案文件（默认 data/agent_image.json）
        CC_IMAGE_GEN_OUTPUT_DIR=     输出目录（默认 data/generated）
    """
    enabled = False
    if get_bool is not None:
        try:
            enabled = bool(get_bool("CC_IMAGE_GEN", False))
        except Exception:                          # noqa: BLE001
            enabled = False
    else:
        raw = str((get("CC_IMAGE_GEN", "") if get else "") or "").strip().lower()
        enabled = raw in _TRUTHY
    if not enabled:
        log.info("[image] 图像生成未启用（CC_IMAGE_GEN=0）")
        return None

    def _gi(name, default):
        if get_int is not None:
            try:
                v = get_int(name, default)
                return int(v) if v is not None else default
            except (TypeError, ValueError):
                return default
        return _as_pos_int((get(name, default) if get else default), default)

    timeout = _clamp_int(_gi("CC_IMAGE_GEN_TIMEOUT", DEFAULT_TIMEOUT),
                         MIN_TIMEOUT, MAX_TIMEOUT, DEFAULT_TIMEOUT)
    max_per_turn = _clamp_int(
        _gi("CC_IMAGE_GEN_MAX_PER_TURN", DEFAULT_MAX_PER_TURN),
        MIN_MAX_PER_TURN, MAX_MAX_PER_TURN, DEFAULT_MAX_PER_TURN)
    keep = _clamp_int(_gi("CC_IMAGE_GEN_KEEP", DEFAULT_KEEP),
                      1, 1000, DEFAULT_KEEP)

    fb = fallback_cloud
    fb_base = str(getattr(fb, "base_url", "") or "").strip() if fb else ""
    base_url = (get("CC_IMAGE_GEN_BASE_URL", "") or "").strip() \
        or (get("CC_CLOUD_BASE_URL", "") or "").strip() or fb_base
    model = (get("CC_IMAGE_GEN_MODEL", "") or DEFAULT_CLOUD_MODEL).strip()
    size_ok, size = _valid_size(get("CC_IMAGE_GEN_SIZE", "") or "")
    if not size_ok:
        log.warning("[image] CC_IMAGE_GEN_SIZE 不合法（%s）⇒ 使用默认尺寸", size)
        size = ""
    api_key_env = ((get("CC_IMAGE_GEN_API_KEY_ENV", "") or "").strip()
                   or DEFAULT_API_KEY_ENV)
    label = (get("CC_IMAGE_GEN_LABEL", "") or "").strip() or DEFAULT_CLOUD_LABEL

    path = (get("CC_IMAGE_GEN_FILE", "") or "").strip()
    if not path:
        base_root = root or os.getcwd()
        path = os.path.join(base_root, "data", "agent_image.json")
    elif not os.path.isabs(path) and root:
        path = os.path.normpath(os.path.join(root, path))

    out_dir = output_dir
    if not out_dir:
        out_dir = (get("CC_IMAGE_GEN_OUTPUT_DIR", "") or "").strip()
        if not out_dir:
            base_root = root or os.getcwd()
            out_dir = os.path.join(base_root, "data", "generated")
        elif not os.path.isabs(out_dir) and root:
            out_dir = os.path.normpath(os.path.join(root, out_dir))

    env_profiles = [
        ImageProfile(id=DEFAULT_PROFILE_ID, provider="openai", model=model,
                     label=label, base_url=base_url,
                     api_key_env=api_key_env, size=size, timeout=timeout),
    ]
    mgr = ImageManager(
        path=path, env_profiles=env_profiles, default_id=DEFAULT_PROFILE_ID,
        env=env, post_fn=post_fn, fetch_fn=fetch_fn,
        output_dir=out_dir, keep=keep, max_per_turn=max_per_turn)
    log.info("[image] 图像生成已启用：默认档案 %s · 模型 %s · 每轮最多 %d 张",
             mgr.current_id(), mgr.current().model or "（未配置）",
             mgr.max_per_turn)
    return mgr
