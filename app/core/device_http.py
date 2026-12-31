# -*- coding: utf-8 -*-
"""设备直连 HTTP 控制客户端（`device_control` 的第二传输）。

契约见 AO 数据面 Edge-Hub 的 `docs/HTTP-DIRECT-CONTRACT.md`：
  · `POST /api/control`，`Authorization: Bearer <token>`，JSON `{v,id,cmd[,arg][,direction]}`；
  · 200 ⇒ 终态回执（与 MQTT ack 同形）；202 ⇒ 异步已受理（再轮询
    `GET /api/control/result?id=<id>`）；400/401/413/503/504 ⇒ HTTP 层错误；
  · 判「成没成」看 `HTTP == 200 && body.ok == true`；
  · 仅受信局域网使用（明文 HTTP），token 与地址都由用户配置，绝不写进日志 / 报错。

本模块只做一件事：把一个命令信封发出去、拿回同一形状的回执，失败抛
`DeviceHttpError`（中文原因，供模型如实汇报）。设备白名单 / 参数校验在
`harness_edge.py` 里（与 MQTT 共用同一套）。
"""

import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

# 契约默认端口（80 留给设备自己的 Web 控制台）
DEFAULT_HTTP_PORT = 8080
DEFAULT_ACK_TIMEOUT = 10
_BODY_READ_MAX = 8192
_POLL_INTERVAL = 0.5


class DeviceHttpError(Exception):
    """直连 HTTP 传输层 / 鉴权 / 超时错误（与「设备回执 ok:false」区分）。"""


def http_control_enabled(env=None):
    """直连 HTTP 设备控制开关（默认关闭，只看 `CC_HTTP_CONTROL` 显式 1/0）。

    与 MQTT 的 `device_control_enabled()` 相互独立：哪个开关打开就走哪条传输，
    两个都打开时由 `EdgeRunner._device_transport()` 按 HTTP 优先路由。
    """
    env = env if isinstance(env, dict) else {}

    def val(key):
        v = os.environ.get(key)
        if v is None or str(v).strip() == "":
            v = env.get(key)
        return str(v or "").strip()

    return val("CC_HTTP_CONTROL").lower() in ("1", "true", "yes", "on")


def normalize_http_url(raw):
    """规范化直连 HTTP 基址；不合法抛 ValueError（消息可直接给用户看）。

    · 允许只填 `主机` / `主机:端口`（自动补 `http://`）；
    · http 未写端口时按契约默认补 `:8080`；https 不补；
    · 去掉末尾斜杠。
    """
    s = str(raw or "").strip()
    if not s:
        raise ValueError("地址为空")
    if "://" not in s:
        s = "http://" + s
    try:
        p = urllib.parse.urlsplit(s)
    except Exception:                              # noqa: BLE001
        raise ValueError("地址格式不正确")
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("需要是 http:// 或 https:// 开头的地址")
    host = p.hostname
    if ":" in host:                                # IPv6 字面量
        host = "[" + host + "]"
    port = p.port
    if port is None and p.scheme == "http":
        port = DEFAULT_HTTP_PORT
    netloc = host if port is None else f"{host}:{port}"
    path = (p.path or "").rstrip("/")
    return f"{p.scheme}://{netloc}{path}"


class HttpDeviceClient:
    """一个直连 HTTP 设备端点的同步客户端（幂等去重键由调用方放在 `id` 里）。"""

    def __init__(self, base_url, token, timeout=DEFAULT_ACK_TIMEOUT):
        raw_url = str(base_url or "").strip()
        tok = str(token or "").strip()
        if not raw_url:
            raise DeviceHttpError(
                "已开启直连 HTTP 设备控制，但未配置设备地址（CC_HTTP_URL）")
        if not tok:
            raise DeviceHttpError(
                "已开启直连 HTTP 设备控制，但未配置访问 Token（CC_HTTP_TOKEN）")
        try:
            self.base_url = normalize_http_url(raw_url)
        except ValueError as e:
            raise DeviceHttpError(f"直连 HTTP 设备地址不合法：{e}")
        self.token = tok
        try:
            self.timeout = max(1, int(timeout))
        except (TypeError, ValueError):
            self.timeout = DEFAULT_ACK_TIMEOUT
        # 直连局域网设备：绕过系统 / 环境变量代理，避免 HTTP_PROXY 把请求转走
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ---- 公开接口 ----

    def send_command(self, payload, timeout=None, stop_fn=None):
        """POST 一条命令；200 返回终态回执 dict，202 则轮询 result。失败抛 DeviceHttpError。"""
        total = self.timeout if timeout is None else max(1, int(timeout))
        deadline = time.time() + total
        status, obj, raw = self._request(
            "POST", "/api/control", payload, timeout=total)
        if status == 200:
            if not isinstance(obj, dict):
                raise DeviceHttpError("设备返回的响应不是 JSON 对象（HTTP 200）")
            return obj
        if status == 202:
            return self._poll_result(str(payload.get("id") or ""),
                                     deadline, total, stop_fn)
        raise DeviceHttpError(self._describe_error(status, obj, raw))

    # ---- 内部 ----

    def _request(self, method, path, payload, timeout):
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json",
                   "Authorization": "Bearer " + self.token}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                body = resp.read(_BODY_READ_MAX)
                return resp.status, _parse_json(body), body.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            try:
                body = e.read(_BODY_READ_MAX)
            except Exception:                      # noqa: BLE001
                body = b""
            finally:
                try:
                    e.close()
                except Exception:                  # noqa: BLE001
                    pass
            return e.code, _parse_json(body), body.decode("utf-8", "replace")
        except (socket.timeout, TimeoutError):
            raise DeviceHttpError(f"直连 HTTP 请求超时（{timeout} 秒内设备未响应）")
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise DeviceHttpError(f"直连 HTTP 请求超时（{timeout} 秒内设备未响应）")
            raise DeviceHttpError(
                f"直连 HTTP 连接失败（设备离线、地址不对或不在同一局域网？）：{reason}")
        except OSError as e:
            raise DeviceHttpError(f"直连 HTTP 连接失败：{e}")

    def _poll_result(self, cmd_id, deadline, total, stop_fn):
        if not cmd_id:
            raise DeviceHttpError("设备返回已受理但没有 id，无法查询结果")
        path = "/api/control/result?id=" + urllib.parse.quote(cmd_id, safe="")
        while time.time() < deadline:
            if stop_fn is not None and stop_fn():
                raise DeviceHttpError("已停止（/stop）")
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            status, obj, raw = self._request(
                "GET", path, None, timeout=max(1.0, min(remaining, float(total))))
            if status == 200:
                if not isinstance(obj, dict):
                    raise DeviceHttpError("设备返回的结果不是 JSON 对象（HTTP 200）")
                return obj
            if status == 202:
                time.sleep(min(_POLL_INTERVAL, max(0.0, deadline - time.time())))
                continue
            if status == 404:
                raise DeviceHttpError(
                    "设备查不到这条命令的结果（可能已过期，HTTP 404 unknown_id）")
            raise DeviceHttpError(self._describe_error(status, obj, raw))
        raise DeviceHttpError(
            f"直连 HTTP 等待设备执行结果超时（{total} 秒）；命令可能仍在执行")

    @staticmethod
    def _describe_error(status, obj, raw):
        code = obj.get("error") if isinstance(obj, dict) else ""
        code = str(code or "").strip()
        if status == 401:
            return ("直连 HTTP 鉴权失败（HTTP 401 unauthorized）："
                    "访问 Token 与设备上配置的不一致，或请求未带 Token")
        if status == 503 and code == "not_configured":
            return ("设备未开启直连 HTTP 控制（设备未设置 Token，"
                    "HTTP 503 not_configured）")
        if status == 503 and code == "no_mem":
            return "设备临时资源不足（HTTP 503 no_mem），请稍后重试"
        if status == 504:
            return ("设备等待执行器超时（HTTP 504 timeout）：命令可能仍在执行，"
                    "不要用新 id 重发")
        if status == 400:
            return f"请求被设备拒绝（HTTP 400 {code or 'bad_request'}）"
        if status == 413:
            return "请求体过大被设备拒绝（HTTP 413 body_too_large）"
        if status == 503:
            return "设备暂不可用（HTTP 503" + (f" {code}" if code else "") + "）"
        detail = code or (raw or "").strip()[:120] or "无响应体"
        return f"设备直连 HTTP 返回错误（HTTP {status}）：{detail}"


def _parse_json(body):
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:                              # noqa: BLE001
        return None
