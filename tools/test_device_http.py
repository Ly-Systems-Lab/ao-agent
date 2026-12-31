# -*- coding: utf-8 -*-
"""设备直连 HTTP 控制（device_control 的第二传输）离线测试。

覆盖：
  1. http_control_enabled：默认关闭 / 显式 1,0
  2. normalize_http_url：补 http:// 与默认端口 8080、去尾斜杠、非法地址拒绝
  3. build_edge_agent：HTTP 开关单独开 / MQTT 单独开 / 两个都开 / 都不开；参数透传 + clone
  4. 路由：只 MQTT → mqtt；只 HTTP → http；双开 → p4 走 http、car/balance 走 mqtt；
     HTTP 失败不回落 MQTT；缺地址 / Token 明确报错
  5. HttpDeviceClient：真实本地桩 HTTP 服务器 —— 200 回执（ok true/false）、202 轮询、
     401 / 503 not_configured / 503 no_mem / 504 / 400 / 413 / 轮询 404、超时、连接失败、/stop
     请求形状（Authorization: Bearer / JSON / id 前缀 bit- / ≤39 字节）
  6. Web 配置：新分区 Schema（不写具体设备名）、校验（URL / Token / 超时 / 缺失必填）

用法： python -X utf8 tools/test_device_http.py
"""

import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

import web_config  # noqa: E402
from core import device_http  # noqa: E402
from core.device_http import (  # noqa: E402
    DeviceHttpError, HttpDeviceClient, http_control_enabled,
    normalize_http_url)
from core.edge_app import build_edge_agent  # noqa: E402
from core.harness_edge import TOOLS  # noqa: E402
from core.harness_ollama import OllamaRunner  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def getters(env):
    def get(key, default=""):
        v = os.environ.get(key)
        if v:
            return v
        v = env.get(key)
        if v not in (None, ""):
            return v
        return default

    def get_int(key, default):
        try:
            return int(float(get(key, str(default))))
        except (TypeError, ValueError):
            return default

    def get_bool(key, default=True):
        v = str(get(key, "1" if default else "0")).strip().lower()
        return v not in ("0", "false", "no", "off", "")

    return get, get_int, get_bool


def make_agent(tmp, env):
    get, gi, gb = getters(env)
    return build_edge_agent(get, gi, gb, env=env, root=tmp)


BASE_ENV = {
    "CC_HARNESS": "openai",
    "CC_CLOUD_BASE_URL": "https://api.example.com/v1",
    "CC_CLOUD_MODEL": "mock-model",
    "CC_CLOUD_API_KEY": "sk-test-only",
    "CC_AGENT_MODELS_FILE": "",
    "CC_PERSONA_FILE": "",
    "CC_MEMORY_FILE": "",
}


# ---------------- 真实本地桩 HTTP 服务器 ----------------

class _StubState:
    def __init__(self):
        self.requests = []
        self.replies = []          # 依次弹出；空则回 200 ok:true 回执
        self.lock = threading.Lock()


class _StubServer:
    def __init__(self):
        self.state = _StubState()
        state = self.state

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):          # noqa: D401
                pass

            def _handle(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else None
                except Exception:                  # noqa: BLE001
                    body = None
                rec = {"method": method, "path": self.path,
                       "headers": {k.lower(): v for k, v in self.headers.items()},
                       "body": body}
                with state.lock:
                    state.requests.append(rec)
                    if state.replies:
                        reply = state.replies.pop(0)
                    else:
                        reply = {"status": 200, "body": {
                            "v": 1, "id": (body or {}).get("id", ""),
                            "cmd": (body or {}).get("cmd", ""), "ok": True}}
                delay = reply.get("delay")
                if delay:
                    time.sleep(delay)
                payload = json.dumps(reply.get("body", {}),
                                     ensure_ascii=False).encode("utf-8")
                self.send_response(reply["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except Exception:                  # noqa: BLE001
                    pass

            def do_POST(self):                     # noqa: N802
                self._handle("POST")

            def do_GET(self):                      # noqa: N802
                self._handle("GET")

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:                          # noqa: BLE001
            pass


# ---------------- 1. 开关 / URL 规范化 ----------------

def test_flag_and_url():
    print("\n== http_control_enabled / normalize_http_url ==")
    old = os.environ.pop("CC_HTTP_CONTROL", None)
    try:
        check("空配置默认关闭", http_control_enabled({}) is False)
        check("显式 1 开启", http_control_enabled({"CC_HTTP_CONTROL": "1"}) is True)
        check("显式 true 开启", http_control_enabled({"CC_HTTP_CONTROL": "true"}) is True)
        check("显式 0 关闭", http_control_enabled({"CC_HTTP_CONTROL": "0"}) is False)
        check("只填 URL/Token 不会自动开启",
              http_control_enabled({"CC_HTTP_URL": "http://x:8080",
                                    "CC_HTTP_TOKEN": "t"}) is False)
    finally:
        if old is not None:
            os.environ["CC_HTTP_CONTROL"] = old

    check("只填 IP ⇒ http:// + :8080",
          normalize_http_url("192.0.2.10") == "http://192.0.2.10:8080")
    check("只填 IP:端口",
          normalize_http_url("192.0.2.10:9000") == "http://192.0.2.10:9000")
    check("http 无端口 ⇒ 补 :8080",
          normalize_http_url("http://192.0.2.10") == "http://192.0.2.10:8080")
    check("https 无端口不补",
          normalize_http_url("https://example.com/") == "https://example.com")
    check("末尾斜杠去掉",
          normalize_http_url("http://192.0.2.10:8080/")
          == "http://192.0.2.10:8080")
    for bad in ("", "ftp://x", "http://"):
        try:
            normalize_http_url(bad)
            ok = False
        except ValueError:
            ok = True
        check(f"非法地址被拒 {bad!r}", ok)


# ---------------- 2. 装配 / 路由 ----------------

def test_agent_wiring():
    print("\n== build_edge_agent：两块开关 / 参数透传 / clone ==")
    tmp = tempfile.mkdtemp(prefix="bt_http_cfg_")
    try:
        off = make_agent(tmp, dict(BASE_ENV))
        check("都不开 ⇒ device_control 不暴露",
              off.runner.device_enabled is False
              and "device_control" not in off.runner.enabled_tool_names())
        check("都不开 ⇒ 两个传输开关都是关",
              off.runner.mqtt_device_enabled is False
              and off.runner.http_device_enabled is False)

        http_on = make_agent(tmp, dict(BASE_ENV, **{
            "CC_HTTP_CONTROL": "1",
            "CC_HTTP_URL": "192.0.2.10",
            "CC_HTTP_TOKEN": "tok-http-1",
            "CC_HTTP_ACK_TIMEOUT": "8",
        }))
        r = http_on.runner
        check("只开 HTTP ⇒ 暴露 device_control",
              r.device_enabled is True
              and "device_control" in r.enabled_tool_names())
        check("只开 HTTP ⇒ 传输开关 mqtt=False / http=True",
              r.mqtt_device_enabled is False and r.http_device_enabled is True)
        check("HTTP 配置透传（token / 超时）",
              r.http_url == "192.0.2.10" and r.http_token == "tok-http-1"
              and r.http_ack_timeout == 8)
        rc = r.clone()
        check("clone 保留 HTTP 开关与配置",
              rc.mqtt_device_enabled is False
              and rc.http_device_enabled is True
              and rc.http_url == "192.0.2.10"
              and rc.http_token == "tok-http-1"
              and rc.http_ack_timeout == 8)

        mqtt_on = make_agent(tmp, dict(BASE_ENV, **{
            "CC_DEVICE_CONTROL": "1"}))
        check("只开 MQTT ⇒ mqtt=True / http=False",
              mqtt_on.runner.device_enabled is True
              and mqtt_on.runner.mqtt_device_enabled is True
              and mqtt_on.runner.http_device_enabled is False)

        both = make_agent(tmp, dict(BASE_ENV, **{
            "CC_DEVICE_CONTROL": "1", "CC_HTTP_CONTROL": "1",
            "CC_HTTP_URL": "http://192.0.2.10:8080",
            "CC_HTTP_TOKEN": "tok-http-2"}))
        check("两个都开 ⇒ 两个开关都 True",
              both.runner.mqtt_device_enabled is True
              and both.runner.http_device_enabled is True)
        inner = both.runner._build_inner(both.runner.manager.current())
        check("内层 runner 拿到 HTTP 配置（Ollama/OpenAI 共用）",
              inner.http_device_enabled is True
              and inner.http_url == "http://192.0.2.10:8080"
              and inner.http_token == "tok-http-2"
              and inner.mqtt_device_enabled is True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_routing_with_fakes():
    print("\n== device_control 路由（HTTP 优先 / 失败不回落） ==")
    calls = {"mqtt": [], "http": []}

    def fake_mqtt(payload, timeout=None, device="p4"):
        calls["mqtt"].append((device, dict(payload)))
        return {"v": 1, "id": payload["id"], "cmd": payload["cmd"], "ok": True}

    def fake_http(payload, timeout=None):
        calls["http"].append(dict(payload))
        return {"v": 1, "id": payload["id"], "cmd": payload["cmd"], "ok": True}

    def fresh(**kw):
        calls["mqtt"].clear()
        calls["http"].clear()
        r = OllamaRunner(tools=TOOLS, **kw)
        r._mqtt_publish_ack = fake_mqtt
        r._http_publish_ack = fake_http
        r._current_user_text = "让 P4 播放音乐"
        return r

    r = fresh(mqtt_device_enabled=True, http_device_enabled=False)
    res = r._exec_tool("device_control", {"device": "p4", "cmd": "music"})
    check("只开 MQTT ⇒ p4 走 mqtt",
          res["ok"] and len(calls["mqtt"]) == 1 and not calls["http"])

    r = fresh(mqtt_device_enabled=False, http_device_enabled=True,
              http_url="http://127.0.0.1:8080", http_token="t")
    res = r._exec_tool("device_control", {"device": "p4", "cmd": "music"})
    check("只开 HTTP ⇒ p4 走 http（不碰 mqtt）",
          res["ok"] and len(calls["http"]) == 1 and not calls["mqtt"])
    check("HTTP 信封含 v/id(bit- 前缀)/cmd",
          calls["http"][0]["v"] == 1
          and str(calls["http"][0]["id"]).startswith("bit-")
          and len(calls["http"][0]["id"].encode()) <= 39
          and calls["http"][0]["cmd"] == "music")
    res = r._exec_tool("device_control",
                       {"device": "balance", "cmd": "forward"})
    check("只开 HTTP ⇒ 其他设备也发到 HTTP 端点",
          res["ok"] and len(calls["http"]) == 2 and not calls["mqtt"])

    r = fresh(mqtt_device_enabled=True, http_device_enabled=True,
              http_url="http://127.0.0.1:8080", http_token="t")
    res = r._exec_tool("device_control",
                       {"device": "p4", "cmd": "music", "arg": "close"})
    check("双开 ⇒ p4 走 http（带 arg=close）",
          res["ok"] and len(calls["http"]) == 1 and not calls["mqtt"]
          and calls["http"][0].get("arg") == "close")
    res = r._exec_tool("device_control", {"device": "car", "cmd": "stop"})
    check("双开 ⇒ car 走 mqtt",
          res["ok"] and len(calls["mqtt"]) == 1 and calls["mqtt"][0][0] == "car")

    # HTTP 失败不回落 MQTT
    def boom_http(payload, timeout=None):
        raise DeviceHttpError("直连 HTTP 鉴权失败（HTTP 401 unauthorized）")

    r = fresh(mqtt_device_enabled=True, http_device_enabled=True,
              http_url="http://127.0.0.1:8080", http_token="t")
    r._http_publish_ack = boom_http
    res = r._exec_tool("device_control", {"device": "p4", "cmd": "music"})
    check("HTTP 失败不回落 MQTT",
          not res["ok"] and "401" in res["error"] and not calls["mqtt"])

    # 缺地址 / Token
    r = fresh(mqtt_device_enabled=True, http_device_enabled=True,
              http_url="", http_token="")
    r._http_publish_ack = OllamaRunner._http_publish_ack.__get__(r)
    res = r._exec_tool("device_control", {"device": "p4", "cmd": "music"})
    check("开了 HTTP 但缺地址 ⇒ 明确报错、不回落 MQTT",
          not res["ok"] and "未配置" in res["error"] and not calls["mqtt"],
          res.get("error"))
    r = fresh(mqtt_device_enabled=True, http_device_enabled=True,
              http_url="http://127.0.0.1:8080", http_token="")
    r._http_publish_ack = OllamaRunner._http_publish_ack.__get__(r)
    res = r._exec_tool("device_control", {"device": "p4", "cmd": "music"})
    check("开了 HTTP 但缺 Token ⇒ 明确报错",
          not res["ok"] and "Token" in res["error"] and not calls["mqtt"],
          res.get("error"))


# ---------------- 3. HttpDeviceClient（真实本地桩） ----------------

def test_client_with_stub():
    print("\n== HttpDeviceClient：状态码 / 轮询 / 错误映射 / 超时 / 停止 ==")
    old_poll = device_http._POLL_INTERVAL
    device_http._POLL_INTERVAL = 0.05
    stub = _StubServer()
    try:
        # 200 ok:true + 请求形状
        c = HttpDeviceClient(stub.url, "tok-secret-1", timeout=5)
        ack = c.send_command({"v": 1, "id": "bit-abc123", "cmd": "music"})
        rec = stub.state.requests[-1]
        check("200 回执返回 dict 且 ok",
              ack.get("ok") is True and ack.get("cmd") == "music")
        check("POST 路径 /api/control + Bearer 头 + JSON body",
              rec["method"] == "POST" and rec["path"] == "/api/control"
              and rec["headers"].get("authorization") == "Bearer tok-secret-1"
              and "application/json" in rec["headers"].get("content-type", "")
              and rec["body"] == {"v": 1, "id": "bit-abc123", "cmd": "music"})

        # 200 ok:false（设备层错误原样回 ack）
        stub.state.replies.append({"status": 200, "body": {
            "v": 1, "id": "bit-x", "cmd": "aichat", "ok": False,
            "error": "not_installed"}})
        ack = c.send_command({"v": 1, "id": "bit-x", "cmd": "aichat"})
        check("200 ok:false 原样返回设备错误码",
              ack.get("ok") is False and ack.get("error") == "not_installed")

        # 202 受理 → 轮询 result（202 pending → 200 终态）
        stub.state.replies.extend([
            {"status": 202, "body": {"v": 1, "id": "bit-long", "cmd": "showoff",
                                     "ok": True, "accepted": True}},
            {"status": 202, "body": {"v": 1, "id": "bit-long", "cmd": "showoff",
                                     "ok": True, "pending": True}},
            {"status": 200, "body": {"v": 1, "id": "bit-long", "cmd": "showoff",
                                     "ok": True}},
        ])
        ack = c.send_command({"v": 1, "id": "bit-long", "cmd": "showoff"})
        gets = [x for x in stub.state.requests if x["method"] == "GET"]
        check("202 轮询 GET /api/control/result?id=… 带 Bearer",
              ack.get("ok") is True and len(gets) == 2
              and gets[0]["path"] == "/api/control/result?id=bit-long"
              and gets[0]["headers"].get("authorization") == "Bearer tok-secret-1")

        # 轮询 404
        stub.state.replies.extend([
            {"status": 202, "body": {"v": 1, "id": "bit-gone", "cmd": "x",
                                     "ok": True, "accepted": True}},
            {"status": 404, "body": {"ok": False, "error": "unknown_id"}},
        ])
        try:
            c.send_command({"v": 1, "id": "bit-gone", "cmd": "x"})
            err = ""
        except DeviceHttpError as e:
            err = str(e)
        check("轮询 404 ⇒ 报结果不存在 / 过期", "过期" in err, err)

        # HTTP 层错误映射
        cases = [
            (401, {"ok": False, "error": "unauthorized"}, "401"),
            (503, {"ok": False, "error": "not_configured"}, "未开启直连 HTTP"),
            (503, {"ok": False, "error": "no_mem"}, "稍后重试"),
            (504, {"v": 1, "id": "bit-t", "cmd": "music", "ok": False,
                   "error": "timeout"}, "可能仍在执行"),
            (400, {"ok": False, "error": "field_too_long"}, "field_too_long"),
            (413, {"ok": False, "error": "body_too_large"}, "413"),
        ]
        for status, body, needle in cases:
            stub.state.replies.append({"status": status, "body": body})
            try:
                c.send_command({"v": 1, "id": "bit-e", "cmd": "music"})
                err = ""
            except DeviceHttpError as e:
                err = str(e)
            check(f"HTTP {status}/{body.get('error')} ⇒ 中文错误含「{needle}」",
                  needle in err and "tok-secret-1" not in err, err[:80])

        # 超时
        stub.state.replies.append({"status": 200, "delay": 1.6, "body": {
            "v": 1, "id": "bit-slow", "cmd": "music", "ok": True}})
        c1 = HttpDeviceClient(stub.url, "tok-secret-1", timeout=1)
        t0 = time.time()
        try:
            c1.send_command({"v": 1, "id": "bit-slow", "cmd": "music"})
            err = ""
        except DeviceHttpError as e:
            err = str(e)
        check("请求超时 ⇒ 中文超时错误",
              "超时" in err and time.time() - t0 < 1.5, f"{err} {time.time()-t0:.2f}s")

        # /stop 中断轮询
        stub.state.replies.extend([
            {"status": 202, "body": {"v": 1, "id": "bit-stop", "cmd": "x",
                                     "ok": True, "accepted": True}},
        ])
        state = {"n": 0}

        def stop_after_first():
            state["n"] += 1
            if state["n"] >= 2:
                return True
            stub.state.replies.append({"status": 202, "body": {
                "v": 1, "id": "bit-stop", "cmd": "x", "ok": True,
                "pending": True}})
            return False

        try:
            c.send_command({"v": 1, "id": "bit-stop", "cmd": "x"},
                           timeout=10, stop_fn=stop_after_first)
            err = ""
        except DeviceHttpError as e:
            err = str(e)
        check("轮询中 /stop ⇒ 已停止（/stop）", "已停止" in err, err)

        # 连接失败（不可解析主机 ⇒ 立即失败，不依赖本机端口是否 RST）
        c2 = HttpDeviceClient("http://no-such-host.invalid:8080", "t-secret", timeout=3)
        try:
            c2.send_command({"v": 1, "id": "bit-dead", "cmd": "music"})
            err = ""
        except DeviceHttpError as e:
            err = str(e)
        check("连接失败 ⇒ 中文连接失败错误（不含 Token）",
              "连接失败" in err and "t-secret" not in err, err[:80])

        # 构造校验
        for args, needle in ((("", "t"), "设备地址"), (("http://x:8080", ""), "Token")):
            try:
                HttpDeviceClient(*args)
                err = ""
            except DeviceHttpError as e:
                err = str(e)
            check(f"构造缺参报错含「{needle}」", needle in err, err)
    finally:
        stub.close()
        device_http._POLL_INTERVAL = old_poll


# ---------------- 4. Web 配置 ----------------

def test_web_config():
    print("\n== Web 配置：直连 HTTP 分区 / 校验 ==")
    tmp = tempfile.mkdtemp(prefix="bt_http_web_")
    try:
        view = web_config.config_view(tmp, {})
        by_id = {s["id"]: s for s in view["sections"]}
        check("存在独立分区 http_control（折叠）",
              "http_control" in by_id and by_id["http_control"]["collapsed"] is True)
        sec = by_id["http_control"]
        dump = json.dumps(sec, ensure_ascii=False)
        check("分区文案不绑定具体设备（不写 P4 / ESP32 / 平板）",
              not any(w in dump for w in ("P4", "ESP32", "平板")))
        fields = {f["key"]: f for f in sec["fields"]}
        check("字段齐全：开关 / 地址 / Token(secret) / 超时",
              list(fields) == ["CC_HTTP_CONTROL", "CC_HTTP_URL",
                               "CC_HTTP_TOKEN", "CC_HTTP_ACK_TIMEOUT"]
              and fields["CC_HTTP_CONTROL"]["type"] == "bool"
              and fields["CC_HTTP_CONTROL"]["value"] == "0"
              and fields["CC_HTTP_CONTROL"]["default"] == "0"
              and fields["CC_HTTP_TOKEN"]["type"] == "secret"
              and fields["CC_HTTP_ACK_TIMEOUT"]["default"] == "10",
              str(list(fields)))
        check("Token 在 secret_keys 中（不会明文回显）",
              "CC_HTTP_TOKEN" in view["secret_keys"])
        fields2 = {f["key"]: f for f in sec["fields"]}
        check("地址占位用保留示例 IP（非真实内网 IP）",
              "192.0.2.10" in fields2["CC_HTTP_URL"].get("placeholder", ""))

        # 有效保存：URL 规范化
        env0 = {"PLATFORM": "wecom", "WECOM_BOT_ID": "id",
                "WECOM_BOT_SECRET": "sec", "CC_HARNESS": "ollama"}
        raw = {"CC_HTTP_CONTROL": "1", "CC_HTTP_URL": "192.0.2.10",
               "CC_HTTP_TOKEN": "tok-abc", "CC_HTTP_ACK_TIMEOUT": "10"}
        updates, errors = web_config.normalize_values(raw, env0, root=tmp)
        check("合法 HTTP 配置通过校验",
              not errors and updates.get("CC_HTTP_URL")
              == "http://192.0.2.10:8080"
              and updates.get("CC_HTTP_TOKEN") == "tok-abc", str(errors))

        # 开启但缺地址 / Token
        updates, errors = web_config.normalize_values(
            {"CC_HTTP_CONTROL": "1", "CC_HTTP_URL": "", "CC_HTTP_TOKEN": ""},
            env0, root=tmp)
        check("开启但缺地址/Token ⇒ 报错",
              any("设备地址" in e for e in errors)
              and any("访问 Token" in e for e in errors), str(errors))

        # 已保存的 Token 留空 = 保持旧值（不误报缺失）
        env1 = dict(env0, CC_HTTP_TOKEN="saved-token")
        updates, errors = web_config.normalize_values(
            {"CC_HTTP_CONTROL": "1", "CC_HTTP_URL": "http://192.0.2.10:8080",
             "CC_HTTP_TOKEN": ""}, env1, root=tmp)
        check("Token 留空沿用已保存值 ⇒ 不报错", not errors, str(errors))

        # 非法 URL
        updates, errors = web_config.normalize_values(
            {"CC_HTTP_CONTROL": "1", "CC_HTTP_URL": "ftp://bad",
             "CC_HTTP_TOKEN": "tok"}, env0, root=tmp)
        check("非法 URL 被拒", any("地址不合法" in e for e in errors), str(errors))

        # 非法 Token（空格 / 超长）
        for bad_tok, label in (("has space", "含空格"), ("x" * 64, "超长")):
            updates, errors = web_config.normalize_values(
                {"CC_HTTP_CONTROL": "1", "CC_HTTP_URL": "http://192.0.2.10:8080",
                 "CC_HTTP_TOKEN": bad_tok}, env0, root=tmp)
            check(f"非法 Token（{label}）被拒",
                  any("Token" in e and "ASCII" in e for e in errors), str(errors))

        # 超时范围
        for bad in ("0", "999"):
            updates, errors = web_config.normalize_values(
                {"CC_HTTP_CONTROL": "0", "CC_HTTP_ACK_TIMEOUT": bad},
                env0, root=tmp)
            check(f"回执超时 {bad} 被拒",
                  any(("超时" in e or "等待设备回执" in e) for e in errors),
                  str(errors))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_flag_and_url()
    test_agent_wiring()
    test_routing_with_fakes()
    test_client_with_stub()
    test_web_config()
    print()
    if FAIL:
        print(f"❌ 失败 {len(FAIL)} 项：")
        for x in FAIL:
            print("  -", x)
        return 1
    print("✅ 直连 HTTP 设备控制离线单测全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
