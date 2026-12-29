# -*- coding: utf-8 -*-
"""图像生成层（generate_image + /image）离线单测：**不联网、不启动真实模型**。

覆盖：
  1. 工具 schema / 硬规则开关
  2. ImageManager：OpenAI 兼容请求形状、b64_json / url 响应解析、尺寸/模型校验、
     错误映射与 Key 脱敏、SSRF 地址拦截、落盘与保留张数
  3. 档案：.env 种子、`/image` 列表/改模型/改尺寸/落盘重载、非法参数
  4. EdgeRunner / EdgeAgentRunner / build_edge_agent 装配与每轮张数上限
  5. Web 配置 schema / 校验 / 同步、Web 生成图片登记与会话持久化、CLI 输出
  6. 平台：飞书 plat_prepare_images 内嵌 image_key、企微上传临时素材 + 发图片帧

用法： python -X utf8 tools/test_agent_image.py
"""

import base64
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "app"))

import cli  # noqa: E402
from core import agent_image as ai  # noqa: E402
from core.agent_image import (  # noqa: E402
    GENERATE_IMAGE_TOOL, IMAGE_TOOLS, ImageManager, ImageProfile,
    image_manager_from_env, _check_public_url,
)
from core.agent_models import AgentModelManager  # noqa: E402
from core.agent_runner import EdgeAgentRunner  # noqa: E402
from core.bridge_core import CoreMixin  # noqa: E402
from core.edge_app import build_edge_agent  # noqa: E402
from core.harness_edge import (  # noqa: E402
    HARD_RULES, TOOLS, _IMAGE_HARD_RULE, EdgeRunner,
)
from core.harness_ollama import OllamaRunner  # noqa: E402
from platforms.feishu.adapter import FeishuPlatformMixin  # noqa: E402
from platforms.feishu.outbound import FeishuOutboundMixin  # noqa: E402
from platforms.wecom.adapter import WeComPlatformMixin  # noqa: E402
from platforms.wecom.outbound import WeComOutboundMixin  # noqa: E402
from platforms.wecom.transport import WeComTransportMixin  # noqa: E402
import web_config  # noqa: E402
import web as webmod  # noqa: E402
from web_sessions import WebSessionStore  # noqa: E402

FAIL = []
PNG_HEAD = b"\x89PNG\r\n\x1a\n"
PNG = PNG_HEAD + b"fake-png-body-" * 40


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class FakePost:
    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler or self._ok_b64

    @staticmethod
    def _ok_b64(call):
        return 200, json.dumps({"data": [
            {"b64_json": base64.b64encode(PNG).decode()}
        ]}).encode("utf-8")

    def __call__(self, url, headers, payload, timeout):
        body = json.loads(payload.decode("utf-8"))
        call = {"url": url, "headers": dict(headers or {}), "body": body,
                "timeout": timeout}
        self.calls.append(call)
        return self.handler(call)


def make_manager(tmp, post=None, fetch=None, env=None, model="qwen-image-2.1-pro",
                 base="https://dashscope.aliyuncs.com/compatible-mode/v1",
                 size="", timeout=120, keep=100):
    return ImageManager(
        path=os.path.join(tmp, "data", "agent_image.json"),
        env_profiles=[ImageProfile(id="cloud", model=model, base_url=base,
                                   size=size, timeout=timeout)],
        env=(env if env is not None
             else {"CC_IMAGE_GEN_API_KEY": "sk-image-test-secret"}),
        post_fn=post if post is not None else FakePost(),
        fetch_fn=fetch,
        output_dir=os.path.join(tmp, "data", "generated"),
        keep=keep, max_per_turn=2)


def test_schema():
    print("\n== 工具 schema / 硬规则 ==")
    fn = GENERATE_IMAGE_TOOL["function"]
    check("工具名 generate_image", fn["name"] == "generate_image")
    check("必填 prompt，size 可选",
          fn["parameters"]["required"] == ["prompt"]
          and "size" in fn["parameters"]["properties"])
    check("工具描述含失败如实说明/不要伪造链接",
          "不要伪造 Markdown 图片链接" in fn["description"]
          and "失败时如实" in fn["description"])
    check("IMAGE_TOOLS 只含一个工具", IMAGE_TOOLS == [GENERATE_IMAGE_TOOL])
    check("画图硬规则就绪且 HARD_RULES 常量不含画图段",
          "【画图】" in _IMAGE_HARD_RULE
          and "generate_image" in _IMAGE_HARD_RULE
          and "【画图】" not in HARD_RULES)


def test_manager_generate():
    print("\n== ImageManager：b64_json 请求/落盘 ==")
    tmp = tempfile.mkdtemp(prefix="img-test-")
    try:
        post = FakePost()
        mgr = make_manager(tmp, post=post, size="1024x1024")
        res = mgr.generate_image("画一只在雨中的橘猫", "1024x1024")
        check("生成成功且返回图片路径",
              res.get("ok") is True and os.path.isfile(res.get("image_path", "")),
              str(res)[:200])
        check("落盘文件魔数正确且字节一致",
              open(res["image_path"], "rb").read() == PNG
              and res.get("mime") == "image/png")
        call = post.calls[0]
        check("请求端点 /images/generations",
              call["url"].endswith("/compatible-mode/v1/images/generations"))
        check("请求体最小集合 model/prompt/n/size",
              call["body"] == {"model": "qwen-image-2.1-pro",
                               "prompt": "画一只在雨中的橘猫",
                               "n": 1, "size": "1024x1024"}, str(call["body"]))
        check("Authorization Bearer 独立 Key",
              call["headers"].get("Authorization") == "Bearer sk-image-test-secret")
        check("返回元数据含 model/backend/size",
              res.get("model") == "qwen-image-2.1-pro"
              and res.get("backend") == "cloud" and res.get("size") == "1024x1024")
        check("工具结果不含 base64 或 prompt 回显",
              "b64" not in json.dumps(res, ensure_ascii=False)
              and "橘猫" not in json.dumps(res, ensure_ascii=False))

        # 省略 size：请求体不带 size（用独立临时目录，避免读到上面的档案）
        tmp_b = tempfile.mkdtemp(prefix="img-test-b-")
        try:
            post2 = FakePost()
            mgr2 = make_manager(tmp_b, post=post2)
            res2 = mgr2.generate_image("一只柴犬")
            check("未指定尺寸时不发送 size 字段",
                  res2.get("ok") and "size" not in post2.calls[0]["body"],
                  str(post2.calls[0]["body"]))
            # data URL 前缀 b64 兼容
            b64url = "data:image/png;base64," + base64.b64encode(PNG).decode()
            post3 = FakePost(lambda c: (200, json.dumps(
                {"data": [{"b64_json": b64url}]}).encode()))
            res3 = make_manager(tmp_b, post=post3).generate_image("data url")
            check("兼容 data:image/png;base64 前缀", res3.get("ok") is True, str(res3)[:160])
        finally:
            shutil.rmtree(tmp_b, ignore_errors=True)

        # 提示词/尺寸/模型校验
        check("空 prompt 被拒", mgr.generate_image("  ").get("ok") is False)
        check("超长 prompt 被拒",
              mgr.generate_image("猫" * (ai.MAX_PROMPT_CHARS + 1)).get("ok") is False)
        check("非法尺寸被拒",
              mgr.generate_image("猫", "16:9").get("ok") is False)
        check("auto 尺寸通过校验",
              make_manager(tmp, post=FakePost(lambda c: (200, json.dumps(
                  {"data": [{"b64_json": base64.b64encode(PNG).decode()}]}).encode()))
              ).generate_image("auto", "auto").get("ok") is True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_manager_url_errors_security():
    print("\n== ImageManager：url 响应 / 错误脱敏 / SSRF / 保留张数 ==")
    tmp = tempfile.mkdtemp(prefix="img-test-")
    try:
        fetched = []
        def fetch(url, timeout, max_bytes):
            fetched.append((url, timeout, max_bytes))
            return PNG
        post = FakePost(lambda c: (200, json.dumps(
            {"data": [{"url": "https://cdn.example.com/a.png?sig=1"}]}).encode()))
        mgr = make_manager(tmp, post=post, fetch=fetch)
        res = mgr.generate_image("url 图")
        check("url 响应下载并落盘",
              res.get("ok") is True and os.path.isfile(res.get("image_path", ""))
              and fetched and fetched[0][0].startswith("https://cdn.example.com/"))
        check("url 下载带了大小上限", fetched[0][2] == ai.IMAGE_MAX_BYTES)

        # HTTP 401 脱敏
        def err(call):
            echo = f"bad key {call['headers'].get('Authorization')}"
            return 401, echo.encode("utf-8")
        res = make_manager(tmp, post=FakePost(err)).generate_image("失败")
        check("401 映射为鉴权失败且 Key 被脱敏",
              res.get("ok") is False and "鉴权失败" in res["error"]
              and "sk-image-test-secret" not in res["error"], res.get("error"))
        res = make_manager(tmp, post=FakePost(lambda c: (429, b"quota"))).generate_image("限额")
        check("429 映射为限流/配额", "限流" in res.get("error", ""))
        res = make_manager(tmp, post=FakePost(lambda c: (400, b"bad size"))).generate_image("坏尺寸")
        check("400 映射为请求被拒绝", "请求被拒绝" in res.get("error", ""))
        res = make_manager(tmp, post=FakePost(lambda c: (500, b"err"))).generate_image("服务端")
        check("5xx 映射为服务端错误", "服务端错误" in res.get("error", ""))
        res = make_manager(tmp, post=FakePost(lambda c: (200, b'{"foo": 1}'))).generate_image("空响应")
        check("响应没有图片引用时如实报错",
              res.get("ok") is False and "没有图片" in res.get("error", ""))
        res = make_manager(tmp, post=FakePost(lambda c: (200, json.dumps(
            {"data": [{"b64_json": base64.b64encode(b"not-image").decode()}]}
        ).encode()))).generate_image("非图片")
        check("非图片魔数被拒", res.get("ok") is False and "不是可识别的图片" in res.get("error", ""))

        # 缺 Key
        mgr_nokey = ImageManager(
            path=os.path.join(tmp, "nokey.json"),
            env_profiles=[ImageProfile(id="cloud", model="m",
                                       base_url="https://example.com/v1")],
            env={}, post_fn=FakePost(),
            output_dir=os.path.join(tmp, "g"))
        r = mgr_nokey.generate_image("猫")
        check("缺少 API Key 如实报错", r.get("ok") is False and "缺少 API Key" in r["error"])

        # SSRF
        for bad in ("http://127.0.0.1/x.png", "http://10.0.0.1/x.png",
                    "http://localhost/x.png", "ftp://example.com/x.png"):
            try:
                _check_public_url(bad)
                ok = False
            except ai.ImageGenError:
                ok = True
            check(f"SSRF 拦截 {bad}", ok)
        try:
            _check_public_url("https://8.8.8.8/a.png")
            ok = True
        except Exception:
            ok = False
        check("公网 IP 地址放行", ok)

        # 保留张数
        tmp2 = tempfile.mkdtemp(prefix="img-keep-")
        try:
            mgr3 = make_manager(tmp2, post=FakePost(), keep=2)
            paths = []
            for i in range(4):
                r = mgr3.generate_image(f"第{i}张")
                if r.get("ok"):
                    paths.append(r["image_path"])
                time.sleep(0.01)
            remaining = [n for n in os.listdir(mgr3.output_dir)
                         if n.startswith("img-")]
            check("保留最近 keep 张", len(remaining) == 2 and len(paths) == 4,
                  f"{len(remaining)}/{len(paths)}")
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_profiles_command():
    print("\n== 图像档案 / /image 命令 ==")
    tmp = tempfile.mkdtemp(prefix="img-test-")
    try:
        mgr = make_manager(tmp, size="")
        check("默认档案 cloud", mgr.current_id() == "cloud"
              and mgr.current().model == "qwen-image-2.1-pro")
        txt = mgr.command("")
        check("/image 列表显示当前模型/Key 环境变量",
              "qwen-image-2.1-pro" in txt and "CC_IMAGE_GEN_API_KEY" in txt)
        ok, msg = mgr.set(model="cogview-3-flash", actor="t")
        check("切换模型成功", ok and mgr.current().model == "cogview-3-flash")
        ok, msg = mgr.set(size="768x1344", actor="t")
        check("修改默认尺寸成功", ok and mgr.current().size == "768x1344")
        # 落盘重载
        mgr_reload = ImageManager(
            path=os.path.join(tmp, "data", "agent_image.json"),
            env={}, output_dir=os.path.join(tmp, "g"))
        check("档案落盘并重载", mgr_reload.current().model == "cogview-3-flash"
              and mgr_reload.current().size == "768x1344")
        raw = open(os.path.join(tmp, "data", "agent_image.json"), encoding="utf-8").read()
        check("档案不保存明文 API Key",
              "sk-image-test-secret" not in raw and "api_key_env" in raw)
        check("size default 清空尺寸",
              mgr.command("size default").startswith("✅")
              and mgr.current().size == "")
        check("非法模型名被拒", mgr.command("bad model").startswith("❌"))
        check("非法尺寸被拒", mgr.command("size abc").startswith("❌"))
        # factory 默认关闭 / 启用 / fallback base
        def make_get(env):
            return lambda k, d="": env.get(k, d)
        def make_gi(env):
            return lambda k, d=0: int(env.get(k, d))
        def make_gb(env):
            return lambda k, d=False: str(env.get(k, "0")).lower() in ("1", "true", "on")
        env0 = {}
        check("默认关闭（未配置 CC_IMAGE_GEN）",
              image_manager_from_env(make_get(env0), make_gi(env0), make_gb(env0),
                                     env=env0, root=tmp) is None)
        env1 = {"CC_IMAGE_GEN": "0"}
        check("CC_IMAGE_GEN=0 关闭",
              image_manager_from_env(make_get(env1), make_gi(env1), make_gb(env1),
                                     env=env1, root=tmp) is None)
        tmp_f = tempfile.mkdtemp(prefix="img-test-f-")
        try:
            env2 = {"CC_IMAGE_GEN": "1", "CC_CLOUD_BASE_URL": "https://main.example/v1"}
            mgr2 = image_manager_from_env(make_get(env2), make_gi(env2), make_gb(env2),
                                          env=env2, root=tmp_f)
        finally:
            pass
        check("启用后构造服务并使用默认模型",
              mgr2 is not None and mgr2.current().model == "qwen-image-2.1-pro")
        check("base_url 留空沿用主云端地址",
              mgr2.current().base_url == "https://main.example/v1")
        check("max_per_turn / keep 从环境读取",
              mgr2.max_per_turn == 2 and mgr2.keep == 100)
        shutil.rmtree(tmp_f, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_runner_integration():
    print("\n== EdgeRunner / EdgeAgentRunner / build_edge_agent ==")
    tmp = tempfile.mkdtemp(prefix="img-test-")
    try:
        calls = []
        def fake_image_fn(name, args):
            calls.append((name, dict(args)))
            if len(calls) > 2:
                return {"ok": False, "error": "should not call"}
            return {"ok": True, "image_path": os.path.join(tmp, f"img{calls.__len__()}.png"),
                    "mime": "image/png", "ext": ".png", "bytes": 10,
                    "size": "1024x1024", "model": "qwen-image-2.1-pro"}
        r = OllamaRunner(model="qwen3:4b", tools=TOOLS + IMAGE_TOOLS,
                         image_fn=fake_image_fn, image_max_per_turn=2,
                         hard_rules="【聊天】\\n")
        prompt = r._system_prompt_for(False)
        check("启用图像生成后系统提示含画图段",
              "【画图】" in prompt and "generate_image" in prompt)
        r_none = OllamaRunner(model="qwen3:4b", tools=TOOLS, hard_rules="【聊天】\\n")
        check("未启用时系统提示不含画图段",
              "【画图】" not in r_none._system_prompt_for(False))
        res1 = r._exec_tool("generate_image", {"prompt": "猫"})
        res2 = r._exec_tool("generate_image", {"prompt": "狗"})
        res3 = r._exec_tool("generate_image", {"prompt": "鸟"})
        check("前两次生成成功且记录 images",
              res1.get("ok") and res2.get("ok")
              and len(r._generated_images) == 2)
        check("第三次超过每轮上限被拒",
              res3.get("ok") is False and "上限" in res3.get("error", ""))
        out = r._result(True, "画好了", "s1", time.time(), 2, 1)
        check("_result 携带 images 列表",
              len(out.get("images", [])) == 2
              and out["images"][0]["path"].endswith("img1.png"))

        # EdgeAgentRunner / build_edge_agent
        mgr_path = os.path.join(tmp, "models.json")
        model_mgr = AgentModelManager(
            path=mgr_path,
            env_profiles=[{"id": "cloud", "harness": "openai",
                           "model": "test-model", "base_url": "https://x/v1",
                           "api_key_env": "CC_CLOUD_API_KEY"}],
            default_id="cloud", env={})
        img_mgr = make_manager(tmp)
        base = EdgeAgentRunner(manager=model_mgr, image_service=img_mgr, env={})
        check("EdgeAgentRunner clone 共享 image_service",
              base.clone().image_service is img_mgr)
        check("enabled_tool_names 含 generate_image",
              "generate_image" in base.enabled_tool_names())
        inner = base._build_inner(model_mgr.current())
        check("_build_inner 暴露 generate_image 工具",
              any((t.get("function") or {}).get("name") == "generate_image"
                  for t in inner.tools))

        def env_get(k, d=""):
            return {"CC_IMAGE_GEN": "1", "CC_CLOUD_BASE_URL": "https://x/v1"}.get(k, d)
        def env_gi(k, d=0):
            v = {"CC_IMAGE_GEN_TIMEOUT": "120"}.get(k)
            return int(v) if v else d
        def env_gb(k, d=False):
            return str({"CC_IMAGE_GEN": "1"}.get(k, "0")).lower() in ("1", "true")
        edge = build_edge_agent(env_get, env_gi, env_gb,
                                env={"CC_IMAGE_GEN": "1",
                                     "CC_CLOUD_BASE_URL": "https://x/v1"},
                                root=tmp)
        check("build_edge_agent 启用图像生成",
              edge.image_service is not None
              and edge.runner.image_service is edge.image_service)
        edge_off = build_edge_agent(lambda k, d="": d, lambda k, d=0: d,
                                    lambda k, d=False: False, env={}, root=tmp)
        check("默认关闭时不暴露 generate_image",
              edge_off.image_service is None
              and "generate_image" not in edge_off.runner.enabled_tool_names())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_web_cli_integration():
    print("\n== Web 配置 / 图片登记 / CLI 输出 ==")
    tmp = tempfile.mkdtemp(prefix="img-test-")
    try:
        view = web_config.config_view(tmp, {})
        by_id = {s["id"]: s for s in view["sections"]}
        check("配置页有图像生成分组且默认折叠",
              "image_gen" in by_id and by_id["image_gen"]["collapsed"] is True
              and "图像生成" in by_id["image_gen"]["title"])
        keys = [f["key"] for f in by_id["image_gen"]["fields"]]
        check("图像生成分组字段齐全",
              keys == ["CC_IMAGE_GEN", "CC_IMAGE_GEN_BASE_URL",
                       "CC_IMAGE_GEN_API_KEY", "CC_IMAGE_GEN_MODEL",
                       "CC_IMAGE_GEN_SIZE", "CC_IMAGE_GEN_TIMEOUT",
                       "CC_IMAGE_GEN_MAX_PER_TURN", "CC_IMAGE_GEN_KEEP"],
              str(keys))
        check("API Key 字段为 secret（只写不读）",
              by_id["image_gen"]["fields"][2]["type"] == "secret")
        up, errs = web_config.normalize_values(
            {"CC_IMAGE_GEN": "1", "CC_IMAGE_GEN_BASE_URL": "not-url",
             "CC_IMAGE_GEN_SIZE": "16:9", "CC_IMAGE_GEN_TIMEOUT": "3",
             "CC_IMAGE_GEN_MAX_PER_TURN": "9"}, {}, root=tmp)
        check("非法图像配置被校验拒绝",
              any("API 地址" in e for e in errs)
              and any("尺寸" in e for e in errs)
              and any("5~600" in e for e in errs)
              and any("1~5" in e for e in errs), str(errs))
        base_main_env = {"CC_HARNESS": "openai",
                         "CC_CLOUD_BASE_URL": "https://x/v1",
                         "CC_CLOUD_MODEL": "m",
                         "CC_CLOUD_API_KEY": "sk-main"}
        up2, errs2 = web_config.normalize_values(
            {"CC_IMAGE_GEN": "1",
             "CC_IMAGE_GEN_BASE_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1",
             "CC_IMAGE_GEN_API_KEY": "sk-img-secret",
             "CC_IMAGE_GEN_MODEL": "qwen-image-2.1-pro",
             "CC_IMAGE_GEN_SIZE": "1024x1024",
             "CC_IMAGE_GEN_TIMEOUT": "120",
             "CC_IMAGE_GEN_MAX_PER_TURN": "2",
             "CC_IMAGE_GEN_KEEP": "100"}, base_main_env, root=tmp)
        check("合法图像配置通过", not errs2 and up2.get("CC_IMAGE_GEN") == "1",
              str(errs2))
        # 同步档案
        os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
        with open(os.path.join(tmp, "data", "agent_image.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"active": "cloud", "profiles": {"cloud": {
                "provider": "openai", "model": "old", "base_url": "",
                "api_key_env": "CC_IMAGE_GEN_API_KEY", "timeout": 120}}}, f)
        env_path = os.path.join(tmp, ".env")
        web_config.save_config(env_path, {
            "CC_HARNESS": "openai", "CC_CLOUD_BASE_URL": "https://x/v1",
            "CC_CLOUD_MODEL": "m", "CC_CLOUD_API_KEY": "sk-main",
            "CC_IMAGE_GEN": "1", "CC_IMAGE_GEN_MODEL": "qwen-image-2.1-pro",
            "CC_IMAGE_GEN_API_KEY": "sk-img-secret",
            "CC_IMAGE_GEN_BASE_URL": "", "CC_IMAGE_GEN_SIZE": "auto",
            "CC_IMAGE_GEN_TIMEOUT": "180", "CC_IMAGE_GEN_MAX_PER_TURN": "2",
        }, root=tmp)
        d = json.load(open(os.path.join(tmp, "data", "agent_image.json"),
                           encoding="utf-8"))
        check("保存配置同步图像档案",
              d["profiles"]["cloud"]["model"] == "qwen-image-2.1-pro"
              and d["profiles"]["cloud"]["base_url"] == "https://x/v1"
              and d["profiles"]["cloud"]["size"] == "auto"
              and d["profiles"]["cloud"]["timeout"] == 180)
        eff = web_config.read_effective(tmp, web_config.load_env_file(env_path))
        check("read_effective 读取图像档案",
              eff.get("CC_IMAGE_GEN_MODEL") == "qwen-image-2.1-pro"
              and eff.get("CC_IMAGE_GEN_SIZE") == "auto")

        # Web 生成图片登记为会话附件
        store = WebSessionStore(tmp)
        sid = "web-test-img"
        store.add_messages(sid, [{"role": "user", "text": "画图"}])
        gen_path = os.path.join(tmp, "generated.png")
        with open(gen_path, "wb") as f:
            f.write(PNG)
        rt = object.__new__(webmod.WebRuntime)
        rt._sessions = store
        rt._log = logging.getLogger("test")
        metas = rt._adopt_generated_images(sid, [{"path": gen_path}])
        check("生成图片登记为 Web 附件",
              len(metas) == 1 and metas[0]["id"]
              and metas[0]["mime"] == "image/png", str(metas))
        found = store.get_attachment(metas[0]["id"])
        check("附件文件真实落盘且可读",
              found is not None and open(found[1], "rb").read() == PNG)
        rt._persist_turn(sid, {"role": "user", "text": "画图"},
                         "画好了", save_context=False, assistant_images=metas)
        rec = store.get_session(sid)
        check("会话记录保留 assistant.images",
              any(m.get("role") == "assistant" and m.get("images") == metas
                  for m in rec["messages"]))

        # CLI 输出图片路径
        class FakeRunner:
            def clear_stop(self): pass
            def run(self, prompt, sid, cwd, on_progress=None):
                return {"ok": True, "text": "画好了", "images": [
                    {"path": gen_path, "mime": "image/png"}]}
        fake_edge = SimpleNamespace(runner=FakeRunner(), memory_manager=None)
        sess = cli.CliSession(fake_edge, show_usage=False, out=sys.stdout)
        out, code = sess._chat("画一张图")
        check("CLI 输出图片保存路径",
              code == 0 and "画好了" in out and gen_path in out, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_platform_delivery():
    print("\n== 平台送达：飞书 image_key / 企微分片上传 ==")
    tmp = tempfile.mkdtemp(prefix="img-test-")
    try:
        img_path = os.path.join(tmp, "gen.png")
        with open(img_path, "wb") as f:
            f.write(PNG)

        class FakeFeishu(FeishuPlatformMixin):
            def upload_image(self, path):
                if path == "bad":
                    raise RuntimeError("boom")
                return "img_v3_abc"
        prep = FakeFeishu().plat_prepare_images([img_path])
        check("飞书 plat_prepare_images 生成 image_key Markdown",
              prep["snippets"] == ["![生成的图片](img_v3_abc)"]
              and prep["errors"] == [])
        prep_bad = FakeFeishu().plat_prepare_images(["bad"])
        check("飞书上传失败记录 error 不抛异常",
              not prep_bad["snippets"] and "boom" in prep_bad["errors"][0])

        # 飞书 upload_image 用 SDK 上传并取 data.image_key
        class FakeLarkResp:
            code = 0
            msg = "ok"
            data = SimpleNamespace(image_key="img_v3_xyz")
        class FakeFeishuOut(FeishuOutboundMixin):
            def __init__(self):
                self.cli = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
                    image=SimpleNamespace(create=lambda req: FakeLarkResp()))))
            def _feishu_call(self, label, fn, tries=4):
                return {"sent": True, "errcode": 0, "errmsg": "", "raw": fn()}
        check("飞书 upload_image 返回 image_key",
              FakeFeishuOut().upload_image(img_path) == "img_v3_xyz")

        # 企微分片上传帧
        big = PNG_HEAD + b"x" * (512 * 1024 + 10)
        big_path = os.path.join(tmp, "big.png")
        with open(big_path, "wb") as f:
            f.write(big)
        class FakeWeCom(WeComPlatformMixin, WeComOutboundMixin):
            def __init__(self):
                self.frames = []
                self.sent = []
                self._n = 0
            def _new_req_id(self):
                self._n += 1
                return f"req-{self._n}"
            def _note_side(self, chatid=None, chat_type=None):
                pass
            def _send_wait_full(self, frame, label):
                self.frames.append(frame)
                cmd = frame["cmd"]
                if cmd == "aibot_upload_media_init":
                    return {"sent": True, "errcode": 0, "errmsg": "",
                            "payload": {"errcode": 0, "body": {"upload_id": "up-1"}}}
                if cmd == "aibot_upload_media_chunk":
                    return {"sent": True, "errcode": 0, "errmsg": "", "payload": {"errcode": 0}}
                if cmd == "aibot_upload_media_finish":
                    return {"sent": True, "errcode": 0, "errmsg": "",
                            "payload": {"errcode": 0, "body": {"media_id": "med-1"}}}
                return {"sent": True, "errcode": 0, "errmsg": "", "payload": {}}
            def _send_wait(self, frame, label):
                self.frames.append(frame)
                return {"sent": True, "errcode": 0, "errmsg": ""}
        fw = FakeWeCom()
        mid = fw.upload_media(big_path, "image")
        check("企微 upload_media 返回 media_id", mid == "med-1")
        cmds = [f["cmd"] for f in fw.frames]
        check("企微分片上传顺序 init → chunk×2 → finish",
              cmds == ["aibot_upload_media_init", "aibot_upload_media_chunk",
                       "aibot_upload_media_chunk", "aibot_upload_media_finish"],
              str(cmds))
        init_body = fw.frames[0]["body"]
        check("init 帧字段完整",
              init_body["type"] == "image" and init_body["filename"] == "big.png"
              and init_body["total_size"] == len(big)
              and init_body["total_chunks"] == 2 and len(init_body["md5"]) == 32)
        check("chunk 帧带 base64_data 与 index",
              fw.frames[1]["body"]["chunk_index"] == 0
              and len(base64.b64decode(fw.frames[1]["body"]["base64_data"])) == 512 * 1024
              and fw.frames[2]["body"]["chunk_index"] == 1)
        res = fw.send_image("chat1", 1, img_path)
        check("企微 send_image 发 msgtype=image + media_id",
              res.get("sent") is True
              and fw.frames[-1]["body"]["msgtype"] == "image"
              and fw.frames[-1]["body"]["image"] == {"media_id": "med-1"})
        # 超过 2MB 拒绝
        huge = os.path.join(tmp, "huge.png")
        with open(huge, "wb") as f:
            f.write(PNG_HEAD + b"x" * (2 * 1024 * 1024))
        r_huge = fw.send_image("chat1", 1, huge)
        check("企微图片超过 2MB 拒绝并说明",
              r_huge.get("sent") is False and "2MB" in r_huge.get("errmsg", ""))

        # transport: 回执带上完整 payload
        class FakeTransport(WeComTransportMixin):
            def __init__(self):
                self._receipt_lock = threading.Lock()
                self._receipt_cv = threading.Condition()
                self._receipt = None
                self._receipt_payload = None
                self._receipt_pending = False
                self._receipt_want = ""
                self.frames = []
            def _send(self, obj):
                self.frames.append(obj)
                rid = obj["headers"]["req_id"]
                self._deliver_receipt(0, "ok", rid,
                                      payload={"errcode": 0,
                                               "body": {"upload_id": "u-9"}})
                return True
        ft = FakeTransport()
        r = ft._send_wait_full({"cmd": "aibot_upload_media_init",
                                "headers": {"req_id": "r1"}, "body": {}}, "test")
        check("_send_wait_full 返回平台完整 payload",
              r["sent"] and r["payload"]["body"]["upload_id"] == "u-9")
        r2 = ft._send_wait({"cmd": "aibot_send_msg",
                            "headers": {"req_id": "r2"}, "body": {}}, "test2")
        check("_send_wait 仍返回三元组语义",
              r2.get("sent") is True and "payload" not in r2)

        # 内核：飞书内嵌 / 企微后发 / 不支持平台降级说明
        job = {"chatid": "c1", "chat_type": 1}
        res = {"ok": True, "text": "画好了", "images": [{"path": img_path}]}
        # 用不同类分别测试，避免方法存在性干扰
        class CoreBase(CoreMixin):
            def __init__(self):
                self.reported = None
                self.sent_texts = []
            def _report(self, job, res, cwd, session_id, note="", st=None):
                self.reported = dict(res)
            def plat_send_text(self, chatid, chat_type, text, wait=True):
                self.sent_texts.append(text)
                return {"sent": True, "errcode": 0, "errmsg": ""}
        class CoreFeishu(CoreBase):
            def plat_prepare_images(self, paths):
                return {"snippets": ["![生成的图片](img_v3_abc)"], "errors": []}
        class CoreWeCom(CoreBase):
            def plat_send_images(self, chatid, chat_type, paths):
                self.sent_imgs = list(paths)
                return [{"sent": True, "errcode": 0, "errmsg": ""}]
        class CorePlain(CoreBase):
            pass
        cf = CoreFeishu()
        cf._report_with_images(job, res, ".", "s", "", None)
        check("飞书内核把 image_key Markdown 追加到最终答复",
              "![生成的图片](img_v3_abc)" in cf.reported["text"], cf.reported["text"])
        cw = CoreWeCom()
        cw._report_with_images(job, res, ".", "s", "", None)
        check("企微内核先发文字再发图片",
              cw.reported["text"] == "画好了" and cw.sent_imgs == [img_path])
        cp = CorePlain()
        cp._report_with_images(job, res, ".", "s", "", None)
        check("不支持图片的平台明确提示而不是静默丢",
              "暂不支持直接发送图片" in cp.reported["text"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_web_chat_images():
    print("\n== Web chat_events 图片事件 / 会话持久化 ==")
    tmp = tempfile.mkdtemp(prefix="img-test-")
    try:
        img_path = os.path.join(tmp, "gen.png")
        with open(img_path, "wb") as f:
            f.write(PNG)
        class FakeRunner:
            def clone(self):
                return self
            def clear_stop(self):
                return None
            def run(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
                if on_progress:
                    on_progress("调用工具 generate_image", 1)
                return {"ok": True, "text": "画好了", "images": [{"path": img_path}],
                        "is_error": False, "stopped": False, "timed_out": False,
                        "context_usage": None, "usage_footer": "", "tools": 1,
                        "duration": 0.1, "session_id": session_id}
            def session_snapshot(self, sid):
                return [], ""
            def session_restore(self, sid, history=None, summary=""):
                return None
        fake_edge = SimpleNamespace(runner=FakeRunner())
        env_path = os.path.join(tmp, ".env")
        with open(env_path, "w", encoding="utf-8") as f:
            f.write("CC_HARNESS=openai\n")
        rt = webmod.WebRuntime(root=tmp, env_path=env_path, environ={},
                               sync_common_env=False,
                               edge_factory=lambda env, get, gi, gb: fake_edge)
        try:
            evs = list(rt.chat_events("画一张猫"))
            done = evs[-1]
            check("chat_events done 带 images 元数据",
                  done.get("type") == "done" and done.get("ok")
                  and len(done.get("images") or []) == 1
                  and done["images"][0].get("mime") == "image/png",
                  str(done)[:200])
            meta = done["images"][0]
            found = rt.get_attachment(meta["id"])
            check("生成图片已登记为附件且可读取",
                  found is not None and open(found[1], "rb").read() == PNG)
            rec = rt._sessions.get_session(rt.session_id)
            check("会话持久化保留 assistant.images",
                  any(m.get("role") == "assistant"
                      and m.get("images") == done["images"]
                      for m in (rec or {}).get("messages", [])),
                  str((rec or {}).get("messages"))[:200])
        finally:
            rt.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_schema()
    test_manager_generate()
    test_manager_url_errors_security()
    test_profiles_command()
    test_runner_integration()
    test_web_cli_integration()
    test_web_chat_images()
    test_platform_delivery()
    print()
    if FAIL:
        print(f"失败 {len(FAIL)} 项：{FAIL}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
