# -*- coding: utf-8 -*-
"""语音气泡层（TTS 懒合成 + 语气标签 + 播放队列后端）离线单测：**不联网**。

覆盖：
  1. 文本清洗 / 「闲聊」判定 / 代码块与表格跳过 / 上下文 footer 剥离
  2. 语气标签：提示词注入、服务端剥离、结果随 `voice_tone` 返回、不进历史
  3. 音频识别 / 时长估算 / 长文本分段
  4. VoiceService：OpenAI 兼容 `/audio/speech` 请求形状、语气 instructions 传递
     与 400 自动回退、错误映射与 Key 脱敏、缓存签名、配置开关
  5. 装配：build_edge_agent 按 CC_VOICE 构造语音服务、语气标签二级开关约束
  6. WebRuntime：懒合成（回复不自动调 TTS）、按消息 id 合成并回写缓存、重复点击
     复用、闲聊/长回复/代码/错误标记、HTTP 路由 `/api/voice/config` /
     `/api/voice/synth`
  7. Web 配置 Schema / 校验 / 密钥不回显

用法： python -X utf8 tools/test_agent_voice.py
"""

import base64
import http.client
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import agent_voice as av  # noqa: E402
from core.agent_voice import (  # noqa: E402
    DOUBAO_V3_DEFAULT_BASE_URL, VoiceError, VoiceService, analyze_text,
    detect_audio_mime, estimate_duration, normalize_tone, resolve_doubao_voice,
    split_for_tts, split_tone_tag, voice_service_from_env,
)
from core.edge_app import build_edge_agent  # noqa: E402
from core.harness_edge import build_hard_rules  # noqa: E402
from core.harness_ollama import OllamaRunner  # noqa: E402
from core.harness_openai import OpenAiRunner  # noqa: E402
import web  # noqa: E402
import web_config  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def make_wav(seconds=1.6, rate=16000, channels=1, bits=16):
    """生成一段合法 WAV（16bit PCM 静音样本），用于时长/格式测试。"""
    frames = int(rate * seconds)
    block = channels * bits // 8
    data = b"\x00" * (frames * block)
    byte_rate = rate * block
    hdr = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    hdr += b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, rate,
                                 byte_rate, block, bits)
    hdr += b"data" + struct.pack("<I", len(data))
    return hdr + data


WAV = make_wav(1.6)


class FakePost:
    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler or self._ok

    @staticmethod
    def _ok(call):
        return 200, WAV, {"Content-Type": "audio/wav"}

    def __call__(self, url, headers, payload, timeout):
        body = json.loads(payload.decode("utf-8"))
        call = {"url": url, "headers": dict(headers or {}), "body": body,
                "timeout": timeout}
        self.calls.append(call)
        return self.handler(call)


def make_service(post=None, **kw):
    params = dict(
        mode="single", max_chars=80, tone_enabled=True,
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key="sk-tts-secret", model="glm-tts", voice="chuichui",
        fmt="wav", timeout=30, post_fn=post or FakePost())
    params.update(kw)
    return VoiceService(**params)


def base_env():
    return {
        "CC_HARNESS": "openai",
        "CC_CLOUD_BASE_URL": "https://api.example.com/v1",
        "CC_CLOUD_MODEL": "model-a",
        "CC_CLOUD_API_KEY": "sk-main-secret",
        "CC_CLOUD_NUM_CTX": "32768",
        "CC_CLOUD_NUM_PREDICT": "1024",
    }


def getters(env):
    get = lambda k, d="": env.get(k, d)  # noqa: E731
    gi = lambda k, d=0: int(env.get(k, d) or d)  # noqa: E731
    gb = lambda k, d=False: (  # noqa: E731
        str(env.get(k, "")).strip().lower() in ("1", "true", "yes", "on")
        if k in env else d)
    return get, gi, gb


# ---------------- 1. 文本清洗 / 判定 ----------------

def test_text_helpers():
    print("\n== 1. 文本清洗 / 闲聊判定 / 语气标签 ==")
    clean, tone = split_tone_tag("你好呀\n[tone:happy]")
    check("合法语气标签被剥离并识别", clean == "你好呀" and tone == "happy",
          repr((clean, tone)))
    clean, tone = split_tone_tag("好吧 [tone:unknown]")
    check("未知语气标签被剥离但不采用", clean == "好吧" and tone == "",
          repr((clean, tone)))
    clean, tone = split_tone_tag("a [tone:calm] b [tone:cheer]")
    check("多个标签取最后一个合法值", tone == "cheer" and "[tone:" not in clean,
          repr((clean, tone)))
    check("normalize_tone 大小写/非法值",
          normalize_tone("HAPPY") == "happy" and normalize_tone("x") == "")

    info = analyze_text("**你好**，[看看这里](https://example.com/x) 呀 https://a.b/c\n\n"
                        "> 📊 上下文 12.3% (4.0k/32k)")
    check("清洗 Markdown / 链接 / URL / footer",
          info["clean"] == "你好，看看这里呀" and info["chars"] == len(info["clean"]),
          repr(info["clean"]))
    check("短文本算闲聊", info["readable"] and info["chitchat"])

    # 颜文字 / emoji 不进 TTS 输入（否则 GLM-TTS 会读怪声并影响后续文字）；
    # 正常括注、时间、数值、单位保留。
    kaomoji_text = ("好的，我来帮你查一下杭州今天的天气。请稍等片刻。"
                    "(•̀ᴗ•́)و ̑̑经过查询，今天杭州的天气是晴天，"
                    "温度在6℃到-1℃之间。出门记得保暖哦！🌞🧤")
    k_expected = ("好的，我来帮你查一下杭州今天的天气。请稍等片刻。"
                  "经过查询，今天杭州的天气是晴天，"
                  "温度在6摄氏度到零下1摄氏度之间。出门记得保暖哦！")
    k_info = analyze_text(kaomoji_text)
    check("颜文字与 emoji 被剥离、后续正常文字完整",
          k_info["clean"] == k_expected, repr(k_info["clean"]))
    check("颜文字剥离后按实际可读字数判定闲聊",
          k_info["clean"].find("颜文字") < 0
          and k_info["chars"] == len(k_expected)
          and k_info["readable"] and k_info["chitchat"],
          f"chars={k_info['chars']}")
    e_info = analyze_text("知道呀～(≧▽≦)「冰山理论」😊 你好👋，今天😄很好！")
    check("多种颜文字/emoji 剥离并清理标点空格",
          e_info["clean"] == "知道呀～「冰山理论」你好，今天很好！",
          repr(e_info["clean"]))
    keep = analyze_text("这是正常的（家庭治疗）说明，(4.4k/1.0M) 和 "
                        "(UTC+08:00) 保留；温度 6℃到-1℃。")
    check("正常括注/时间/数值保留，温度读作中文单位与零下",
          "（家庭治疗）" in keep["clean"]
          and "(4.4k/1.0M)" in keep["clean"]
          and "(UTC+08:00)" in keep["clean"]
          and "6摄氏度到零下1摄氏度" in keep["clean"], repr(keep["clean"]))
    check("ASCII 颜文字去除、纯表情不可读",
          analyze_text("^_^ =w= (T_T) T_T")["clean"] == ""
          and analyze_text("😊🎉")["readable"] is False
          and analyze_text("😊🎉")["chitchat"] is False)

    # 负号与温度单位：TTS 会吞掉 "-"，朗读前显式读成「零下/负」
    neg = analyze_text("温度在1℃到-11℃之间，最低-5度，结果约-3.5，"
                       "年份2027-01-01与范围1-2保持不变，-2℉转-11°C")
    check("负温度读作零下、负号读作负、单位转中文",
          neg["clean"] == ("温度在1摄氏度到零下11摄氏度之间，最低零下5度，"
                           "结果约负3.5，年份2027-01-01与范围1-2保持不变，"
                           "零下2华氏度转零下11摄氏度"),
          repr(neg["clean"]))
    check("正温度与已有零下写法不重复转换",
          analyze_text("6℃到零下1℃")["clean"] == "6摄氏度到零下1摄氏度",
          repr(analyze_text("6℃到零下1℃")["clean"]))

    long_text = "字" * 81
    check("超过默认 80 字不算闲聊",
          analyze_text(long_text)["chitchat"] is False
          and analyze_text(long_text)["readable"] is True)
    check("自定义阈值生效", analyze_text(long_text, 100)["chitchat"] is True)
    check("阈值非法回退默认",
          analyze_text("字" * 50, 0)["chitchat"] is True)

    code_info = analyze_text("做法：\n```python\nprint(1)\n```")
    check("代码块：可读文字保留、不算闲聊",
          code_info["readable"] and not code_info["chitchat"]
          and code_info["has_code"] and "print" not in code_info["clean"]
          and "做法" in code_info["clean"], repr(code_info))
    pure_code = analyze_text("```python\nprint(1)\n```")
    check("纯代码：不可朗读", not pure_code["readable"]
          and not pure_code["chitchat"] and pure_code["has_code"])
    table_info = analyze_text("| a | b |\n| - | - |\n| 1 | 2 |")
    check("表格：不算闲聊且内容不进清洗文本",
          table_info["has_table"] and not table_info["chitchat"]
          and not table_info["readable"], repr(table_info))
    check("表格旁的说明文字仍可读",
          analyze_text("总结如下：\n| a | b |\n| - | - |\n| 1 | 2 |")["readable"]
          and analyze_text("总结如下：\n| a | b |\n| - | - |\n| 1 | 2 |")["clean"] == "总结如下。")

    # 换行/标题/列表无标点会连读：给 TTS 的清洗文本补停顿标点（展示原文不变）
    resident = analyze_text("住民：\n画风：\n特长：")
    check("分点标题的换行冒号转句号（避免连读）",
          resident["clean"] == "住民。画风。特长。", repr(resident["clean"]))
    md_lines = analyze_text(
        "### 说明\n- 第一项\n- 第二项\n1. 细项一\n2. 细项二\n\n这是结尾")
    check("标题 / 无序列表 / 有序列表逐行补间隔标点",
          md_lines["clean"] == "说明。第一项。第二项。细项一。细项二。这是结尾",
          repr(md_lines["clean"]))
    check("已有句末/停顿标点的行不重复加标点",
          analyze_text("第一句。\n第二句！\n第三句，\n第四句")["clean"]
          == "第一句。第二句！第三句，第四句",
          repr(analyze_text("第一句。\n第二句！\n第三句，\n第四句")["clean"]))
    check("代码块两侧文字也有停顿分隔",
          analyze_text("做法：\n```python\nprint(1)\n```\n然后说明")["clean"]
          == "做法。然后说明",
          repr(analyze_text("做法：\n```python\nprint(1)\n```\n然后说明")["clean"]))

    # 长文本按句切段
    text = "。".join(["这是第%d句话，用来测试切段功能" % i for i in range(80)]) + "。"
    chunks = split_for_tts(text, 800)
    check("长文本切成多段且每段 ≤ 上限",
          len(chunks) > 1 and all(0 < len(c) <= 800 for c in chunks),
          f"段数 {len(chunks)} 最大 {max(len(c) for c in chunks)}")
    check("切段后内容基本完整",
          "".join(chunks).replace(" ", "") == " ".join(text.split()).replace(" ", ""))


# ---------------- 2. 音频识别 / 时长 ----------------

def test_audio_helpers():
    print("\n== 2. 音频格式 / 时长估算 ==")
    mime, ext = detect_audio_mime(WAV, "application/octet-stream", "wav")
    check("WAV 魔数识别", mime == "audio/wav" and ext == ".wav")
    mime, ext = detect_audio_mime(b"ID3fake", "audio/mpeg", "")
    check("Content-Type audio/mpeg 识别", mime == "audio/mpeg" and ext == ".mp3")
    mime, ext = detect_audio_mime(b"unknown-bytes", "text/plain", "")
    check("未知内容不误判", mime == "" and ext == "")
    dur = estimate_duration(WAV, "audio/wav")
    check("WAV 时长估算约 1.6s", dur is not None and abs(dur - 1.6) < 0.05,
          str(dur))
    # 豆包 Seed-TTS 3.0 输出 24000Hz / 64kbps MPEG-2 Layer III
    mp3_v2 = b"\xff\xf3\x80\x00" + b"\x00" * 53225
    dur2 = estimate_duration(mp3_v2, "audio/mpeg")
    check("MPEG-2 Layer III 64kbps 时长估算正确",
          dur2 is not None and abs(dur2 - 6.65) < 0.05, str(dur2))
    mp3_v1 = b"\xff\xfb\x90\x00" + b"\x00" * 15996
    dur1 = estimate_duration(mp3_v1, "audio/mpeg")
    check("MPEG-1 Layer III 128kbps 时长估算正确",
          dur1 is not None and abs(dur1 - 1.0) < 0.05, str(dur1))


# ---------------- 3. VoiceService ----------------

def test_voice_service():
    print("\n== 3. VoiceService 请求形状 / 语气提示 / 错误处理 ==")
    post = FakePost()
    svc = make_service(post=post)
    res = svc.synthesize("你好呀", "happy")
    call = post.calls[0]
    check("请求路径为 {base}/audio/speech",
          call["url"] == "https://open.bigmodel.cn/api/paas/v4/audio/speech",
          call["url"])
    check("请求带 Bearer 鉴权",
          call["headers"].get("Authorization") == "Bearer sk-tts-secret")
    check("请求体 model/input/voice/response_format",
          call["body"].get("model") == "glm-tts"
          and call["body"].get("input") == "你好呀"
          and call["body"].get("voice") == "chuichui"
          and call["body"].get("response_format") == "wav", str(call["body"]))
    check("开启语气标签时客观传递 instructions 提示",
          "开心" in call["body"].get("instructions", ""), str(call["body"]))
    check("返回单段音频与元数据",
          res["ok"] and len(res["segments"]) == 1
          and res["segments"][0]["mime"] == "audio/wav"
          and res["segments"][0]["ext"] == ".wav"
          and res["chars"] == 3 and res["tone"] == "happy")
    check("时长估算写入结果",
          res["duration"] is not None and abs(res["duration"] - 1.6) < 0.05,
          str(res["duration"]))

    # 关闭语气标签：不带 instructions
    post2 = FakePost()
    svc2 = make_service(post=post2, tone_enabled=False)
    svc2.synthesize("你好", "happy")
    check("语气标签关闭时不发送 instructions",
          "instructions" not in post2.calls[0]["body"])
    check("关闭时签名忽略 tone",
          svc2.cache_signature("你好", "happy")
          == svc2.cache_signature("你好", "gentle"))
    check("开启时签名包含 tone",
          svc.cache_signature("你好", "happy") != svc.cache_signature("你好", "calm"))

    # 400 自动回退（服务商不认 instructions）
    calls = []

    def handler(call):
        calls.append(call)
        if "instructions" in call["body"]:
            return 400, json.dumps({"error": {"message": "unknown parameter instructions"}}).encode(), {"Content-Type": "application/json"}
        return 200, WAV, {"Content-Type": "audio/wav"}

    post3 = FakePost(handler=handler)
    svc3 = make_service(post=post3)
    res = svc3.synthesize("第一句", "happy")
    check("400 时去掉 instructions 自动重试成功",
          res["ok"] and len(post3.calls) == 2
          and "instructions" in post3.calls[0]["body"]
          and "instructions" not in post3.calls[1]["body"])
    post3.calls.clear()
    svc3.synthesize("第二句", "calm")
    check("回退后记住不支持的字段（后续不再带）",
          len(post3.calls) == 1 and "instructions" not in post3.calls[0]["body"])

    # 错误映射 + Key 脱敏
    post4 = FakePost(handler=lambda c: (401, b'{"error":"bad key sk-tts-secret"}',
                                        {"Content-Type": "application/json"}))
    svc4 = make_service(post=post4)
    try:
        svc4.synthesize("你好", "")
        check("401 抛出 VoiceError", False)
    except VoiceError as e:
        msg = str(e)
        check("401 映射为鉴权失败且不泄漏 Key",
              "鉴权失败" in msg and "sk-tts-secret" not in msg, msg)

    post5 = FakePost(handler=lambda c: (200,
                                        b'{"error":{"message":"bad sk-tts-secret"}}',
                                        {"Content-Type": "application/json"}))
    svc5 = make_service(post=post5)
    try:
        svc5.synthesize("你好", "")
        check("200 JSON 错误体被识别", False)
    except VoiceError as e:
        check("200 JSON 错误体报错且不泄漏 Key",
              "TTS 返回错误" in str(e) and "sk-tts-secret" not in str(e), str(e))

    # 缺 Key / 缺地址 / 空内容 / 纯代码 / 超长
    svc_nokey = make_service(post=FakePost(), api_key="", env={})
    try:
        svc_nokey.synthesize("你好", "")
        check("缺 Key 报错", False)
    except VoiceError as e:
        check("缺 Key 中文报错", "API Key" in str(e), str(e))
    svc_noaddr = make_service(post=FakePost(), base_url="")
    try:
        svc_noaddr.synthesize("你好", "")
        check("缺地址报错", False)
    except VoiceError as e:
        check("缺地址中文报错", "API 地址" in str(e), str(e))
    for text, name in (("   ", "空文本"), ("```py\nx=1\n```", "纯代码")):
        try:
            make_service(post=FakePost()).synthesize(text, "")
            check(name + "被拒", False)
        except VoiceError as e:
            check(name + "被拒（中文原因）", bool(str(e)), str(e))
    try:
        make_service(post=FakePost()).synthesize("字" * 5001, "")
        check("超长文本被拒", False)
    except VoiceError as e:
        check("超长文本被拒（含上限）", "5000" in str(e), str(e))

    # 长文本按段合成
    post6 = FakePost()
    svc6 = make_service(post=post6)
    long_text = "。".join(["第%d段内容测试切分" % i for i in range(160)]) + "。"
    res6 = svc6.synthesize(long_text, "")
    check("长文本分段合成多段音频",
          len(res6["segments"]) == len(post6.calls) and len(post6.calls) > 1
          and all(len(c["body"]["input"]) <= 800 for c in post6.calls),
          f"段数 {len(post6.calls)}")

    # 返回格式 mp3（Content-Type 优先）
    post7 = FakePost(handler=lambda c: (200, b"ID3fake-mp3-body",
                                        {"Content-Type": "audio/mpeg"}))
    svc7 = make_service(post=post7, fmt="mp3")
    res7 = svc7.synthesize("你好", "")
    check("按响应 Content-Type 识别 mp3",
          res7["segments"][0]["mime"] == "audio/mpeg"
          and res7["segments"][0]["ext"] == ".mp3", str(res7["segments"][0]["ext"]))

    print("\n== 4. 配置工厂默认值 / 二级开关约束 ==")
    env_base = dict(base_env())
    get, gi, gb = getters(env_base)
    check("CC_VOICE 未开时返回 None",
          voice_service_from_env(get, gi, gb, env=env_base, root=tempfile.gettempdir()) is None)
    env_on = dict(env_base, CC_VOICE="1", CC_VOICE_TONE="1",
                  CC_VOICE_TTS_BASE_URL="https://open.bigmodel.cn/api/paas/v4",
                  CC_VOICE_TTS_API_KEY="sk-tts-secret")
    get, gi, gb = getters(env_on)
    svc_on = voice_service_from_env(get, gi, gb, env=env_on,
                                    root=tempfile.gettempdir())
    check("CC_VOICE=1 构造服务且默认值正确",
          svc_on is not None and svc_on.mode == "single"
          and svc_on.max_chars == 80 and svc_on.model == "glm-tts"
          and svc_on.voice == "chuichui" and svc_on.fmt == "wav"
          and svc_on.timeout == 30 and svc_on.tone_enabled is True)
    env_off_tone = dict(env_base, CC_VOICE="0", CC_VOICE_TONE="1")
    get, gi, gb = getters(env_off_tone)
    check("CC_VOICE=0 时语气标签二级开关不生效（不构造服务）",
          voice_service_from_env(get, gi, gb, env=env_off_tone,
                                 root=tempfile.gettempdir()) is None)
    env_fb = dict(env_base, CC_VOICE="1", CC_VOICE_PLAY_MODE="bogus",
                  CC_VOICE_MAX_CHARS="999", CC_VOICE_TTS_FORMAT="xyz",
                  CC_VOICE_TTS_TIMEOUT="1")
    get, gi, gb = getters(env_fb)
    svc_fb = voice_service_from_env(get, gi, gb, env=env_fb,
                                    root=tempfile.gettempdir())
    check("非法配置回退安全默认值 / 超界夹紧",
          svc_fb.mode == "single" and svc_fb.max_chars == 600
          and svc_fb.fmt == "wav" and svc_fb.timeout == 5)
    check("base_url 留空沿用主力大模型地址",
          svc_fb.base_url == "https://api.example.com/v1")


def test_doubao_v3():
    print("\n== 4. 豆包 Seed-TTS 3.0（独立语音协议） ==")
    mp3 = b"ID3\x03\x00\x00\x00\x00\x00\x00fake-mp3-data-1234567890"

    def jsonl_audio(data, extra=None):
        lines = [json.dumps({"event": "ready", "session_id": "s1"})]
        if extra:
            lines.append(json.dumps(extra, ensure_ascii=False))
        mid = max(1, len(data) // 2)
        lines.append(json.dumps({
            "event": "audio",
            "audio": base64.b64encode(data[:mid]).decode("ascii")}))
        lines.append(json.dumps({
            "event": "audio",
            "audio": base64.b64encode(data[mid:]).decode("ascii")}))
        lines.append(json.dumps({
            "event": "final", "is_final": True,
            "reason": "TTS_STREAM_FINAL_REASON_CLOSED"}))
        return ("\n".join(lines) + "\n").encode("utf-8")

    doubao_url = ("https://voice.cn-beijing.volces.com/api/v3/"
                  "text-to-speech/{voice_id}/streaming")
    post = FakePost(handler=lambda c: (
        200, jsonl_audio(mp3),
        {"Content-Type": "text/plain; charset=utf-8"}))
    svc = VoiceService(
        mode="single", max_chars=80, tone_enabled=True,
        base_url=doubao_url, api_key="sk-doubao-secret",
        model="doubao-seed-tts-3.0", voice="Jamie 3.0",
        fmt="wav", timeout=30, post_fn=post)
    res = svc.synthesize("你好，今天天气不错。", "happy")
    call = post.calls[0]
    check("豆包 3.0 地址识别为独立协议",
          svc.provider == "doubao_v3" and "doubao" in res.get("provider", ""),
          str((svc.provider, res.get("provider"))))
    check("音色名 Jamie 3.0 映射为 voice_id 并替换路径占位符",
          call["url"] == ("https://voice.cn-beijing.volces.com/api/v3/"
                          "text-to-speech/multi_male_jamie_v3_uranus_bigtts/"
                          "streaming"), call["url"])
    check("使用 X-Api-Key 鉴权（不带 Bearer）",
          call["headers"].get("X-Api-Key") == "sk-doubao-secret"
          and "Authorization" not in call["headers"], str(call["headers"]))
    body = call["body"]
    check("请求体 text/model_id/output_format",
          body.get("text") == "你好，今天天气不错。"
          and body.get("model_id") == "doubao-seed-tts-3.0"
          and body.get("language_code") == "auto"
          and body.get("output_format") == {
              "format": "mp3", "sample_rate": 24000, "bit_rate": 64000},
          str(body))
    check("豆包 3.0 语气指令放入 voice_settings.instructions",
          body.get("voice_settings", {}).get("instructions")
          == ["请用开心的语气朗读这段话。"], str(body))
    check("JSONL ready/audio/final 拼接出完整 mp3 音频",
          res["ok"] and len(res["segments"]) == 1
          and res["segments"][0]["data"] == mp3
          and res["segments"][0]["mime"] == "audio/mpeg"
          and res["segments"][0]["ext"] == ".mp3",
          str(res["segments"][0].get("mime")))
    post_no_tone = FakePost(handler=lambda c: (
        200, jsonl_audio(mp3), {"Content-Type": "text/plain"}))
    VoiceService(
        mode="single", max_chars=80, tone_enabled=False,
        base_url=doubao_url, api_key="k",
        model="doubao-seed-tts-3.0", voice="团子 3.0",
        fmt="wav", post_fn=post_no_tone).synthesize("你好", "happy")
    check("关闭语气标签时不发送 voice_settings",
          "voice_settings" not in post_no_tone.calls[0]["body"],
          str(post_no_tone.calls[0]["body"]))

    # 音色别名 / 直接 voice_id / ogg_opus 输出格式
    check("音色别名与 voice_id 解析",
          resolve_doubao_voice("团子 3.0")
          == "multi_female_tuanzi_v3_uranus_bigtts"
          and resolve_doubao_voice("Jamie")
          == "multi_male_jamie_v3_uranus_bigtts"
          and resolve_doubao_voice("multi_male_jamie_v3_uranus_bigtts")
          == "multi_male_jamie_v3_uranus_bigtts")
    post_ogg = FakePost(handler=lambda c: (
        200, jsonl_audio(b"OggSfake-ogg-audio"),
        {"Content-Type": "text/plain"}))
    svc_ogg = VoiceService(
        mode="single", max_chars=80, tone_enabled=False,
        base_url=doubao_url, api_key="k", model="doubao-seed-tts-3.0",
        voice="团子 3.0", fmt="ogg", post_fn=post_ogg)
    res_ogg = svc_ogg.synthesize("你好", "")
    check("ogg 配置映射为 ogg_opus(48000) 并按魔数识别音频",
          post_ogg.calls[0]["body"].get("output_format") == {
              "format": "ogg_opus", "sample_rate": 48000, "bit_rate": 64000}
          and res_ogg["segments"][0]["mime"] == "audio/ogg"
          and res_ogg["segments"][0]["ext"] == ".ogg",
          str((post_ogg.calls[0]["body"].get("output_format"),
               res_ogg["segments"][0].get("mime"))))

    # HTTP 错误 / 200 内 error 事件 / Key 脱敏
    post_err = FakePost(handler=lambda c: (
        400, json.dumps({"event": "error", "error": {
            "type": "validation_error", "code": "invalid_voice_id",
            "message": "voice not found", "param": "voice_id",
            "request_id": "r1"}}, ensure_ascii=False).encode("utf-8"),
        {"Content-Type": "application/json"}))
    try:
        VoiceService(
            mode="single", max_chars=80, tone_enabled=False,
            base_url=doubao_url, api_key="sk-doubao-secret",
            model="doubao-seed-tts-3.0", voice="bad voice",
            fmt="wav", post_fn=post_err).synthesize("你好", "")
        check("豆包 400 抛出 VoiceError", False)
    except VoiceError as e:
        msg = str(e)
        check("豆包 400 映射中文并保留错误码/参数",
              "请求被拒绝" in msg and "invalid_voice_id" in msg
              and "voice not found" in msg and "voice_id" in msg
              and "sk-doubao-secret" not in msg, msg)
    post_401 = FakePost(handler=lambda c: (
        401, b'{"event":"error","error":{"code":"invalid_api_key",'
             b'"message":"bad key sk-doubao-secret"}}',
        {"Content-Type": "application/json"}))
    try:
        VoiceService(
            mode="single", max_chars=80, tone_enabled=False,
            base_url=doubao_url, api_key="sk-doubao-secret",
            model="doubao-seed-tts-3.0", voice="Jamie 3.0",
            fmt="wav", post_fn=post_401).synthesize("你好", "")
        check("豆包 401 抛出 VoiceError", False)
    except VoiceError as e:
        check("豆包 401 映射鉴权失败且不泄漏 Key",
              "鉴权失败" in str(e) and "sk-doubao-secret" not in str(e),
              str(e))
    post_200err = FakePost(handler=lambda c: (
        200, json.dumps({"event": "error", "error": {
            "code": "invalid_output_format",
            "message": "unsupported format"}}).encode("utf-8") + b"\n",
        {"Content-Type": "text/plain"}))
    try:
        VoiceService(
            mode="single", max_chars=80, tone_enabled=False,
            base_url=doubao_url, api_key="k",
            model="doubao-seed-tts-3.0", voice="Jamie 3.0",
            fmt="wav", post_fn=post_200err).synthesize("你好", "")
        check("豆包 200 内 error 事件被识别", False)
    except VoiceError as e:
        check("豆包 200 error 事件报错",
              "invalid_output_format" in str(e)
              and "unsupported format" in str(e), str(e))

    # 400 时自动去掉 voice_settings 重试并记住
    calls = []

    def handler_fallback(call):
        calls.append(call)
        if "voice_settings" in call["body"]:
            return 400, json.dumps({"event": "error", "error": {
                "code": "invalid_voice_settings",
                "message": "instructions unsupported"}}).encode(), {
                    "Content-Type": "application/json"}
        return 200, jsonl_audio(mp3), {"Content-Type": "text/plain"}

    svc_fb = VoiceService(
        mode="single", max_chars=80, tone_enabled=True,
        base_url=doubao_url, api_key="k", model="doubao-seed-tts-3.0",
        voice="Jamie 3.0", fmt="wav", post_fn=FakePost(
            handler=handler_fallback))
    svc_fb.synthesize("第一句", "happy")
    check("豆包 400 时去掉 voice_settings 自动重试成功",
          len(calls) == 2 and "voice_settings" in calls[0]["body"]
          and "voice_settings" not in calls[1]["body"])
    calls.clear()
    svc_fb.synthesize("第二句", "calm")
    check("回退后记住后续不再带 voice_settings",
          len(calls) == 1 and "voice_settings" not in calls[0]["body"])

    # 配置工厂：豆包模型未填地址或沿用 Ark 地址时自动用语音 streaming 模板
    env_db = dict(base_env(), CC_VOICE="1",
                  CC_VOICE_TTS_API_KEY="sk-doubao-secret",
                  CC_VOICE_TTS_MODEL="doubao-seed-tts-3.0",
                  CC_VOICE_TTS_VOICE="Jamie 3.0")
    get, gi, gb = getters(env_db)
    svc_db = voice_service_from_env(get, gi, gb, env=env_db,
                                    root=tempfile.gettempdir())
    check("豆包 3.0 未填 TTS 地址时自动使用官方 streaming 模板",
          svc_db is not None and svc_db.provider == "doubao_v3"
          and svc_db.base_url == DOUBAO_V3_DEFAULT_BASE_URL,
          str(getattr(svc_db, "base_url", "")))
    env_ark = dict(env_db, CC_VOICE_TTS_BASE_URL="https://ark.cn-beijing.volces.com/api/v3")
    get, gi, gb = getters(env_ark)
    svc_ark = voice_service_from_env(get, gi, gb, env=env_ark,
                                     root=tempfile.gettempdir())
    check("豆包 3.0 误填 Ark 地址时也落到语音 streaming 模板",
          svc_ark is not None and svc_ark.base_url == DOUBAO_V3_DEFAULT_BASE_URL,
          str(getattr(svc_ark, "base_url", "")))
    env_custom = dict(env_db, CC_VOICE_TTS_BASE_URL="https://tts.example.com/v1")
    get, gi, gb = getters(env_custom)
    svc_custom = voice_service_from_env(get, gi, gb, env=env_custom,
                                        root=tempfile.gettempdir())
    check("自定义 TTS 地址保持 OpenAI 兼容协议",
          svc_custom is not None and svc_custom.provider == "openai"
          and svc_custom.base_url == "https://tts.example.com/v1",
          str((getattr(svc_custom, "provider", ""),
               getattr(svc_custom, "base_url", ""))))


# ---------------- 4. 语气标签接入 harness ----------------

def test_harness_tone():
    print("\n== 5. 主 LLM 语气标签：提示词注入 / 服务端剥离 ==")
    sent = []

    class FakeOllama(OllamaRunner):
        def __init__(self, content, **kw):
            super().__init__(
                model="fake", base_url="http://127.0.0.1:11434",
                tools=[], hard_rules=build_hard_rules(False, False, False, False),
                **kw)
            self._content = content

        def _chat(self, messages):
            sent.append(messages)
            return ({"role": "assistant", "content": self._content},
                    None, False, False, {"prompt_eval_count": 10,
                                         "eval_count": 5})

    r1 = FakeOllama("今天也要开心呀！\n[tone:happy]", voice_tone=True, shared=None)
    res = r1.run("你好", "s1", "/tmp")
    check("结果正文已剥离语气标签",
          res["ok"] and res["text"] == "今天也要开心呀！"
          and "[tone" not in res["text"], repr(res.get("text")))
    check("结果携带隐藏 voice_tone", res.get("voice_tone") == "happy",
          str(res.get("voice_tone")))
    check("系统提示词包含朗读语气指令",
          any("朗读语气" in m.get("content", "") and "[tone:gentle]" in m.get("content", "")
              for m in sent[-1] if m.get("role") == "system"))
    user_msgs = [m for m in sent[-1] if m.get("role") == "user"]
    check("请求副本的用户消息尾部追加语气格式提醒",
          bool(user_msgs) and "回复格式" in user_msgs[-1].get("content", "")
          and "[tone:gentle]" in user_msgs[-1].get("content", ""))
    hist, _ = r1.session_snapshot("s1")
    check("历史中保存的是剥离后的正文",
          hist and hist[-1]["content"] == "今天也要开心呀！"
          and "[tone" not in hist[-1]["content"], str(hist[-1:]))
    check("历史不保存用户尾部的语气提醒",
          all("回复格式" not in (h.get("content") or "") for h in hist),
          str(hist))

    sent.clear()
    r2 = FakeOllama("普通回答", voice_tone=False)
    res2 = r2.run("你好", "s2", "/tmp")
    check("语气标签关闭时不注入提示词",
          not any("朗读语气" in m.get("content", "")
                  for m in sent[-1] if m.get("role") == "system"))
    u2 = [m for m in sent[-1] if m.get("role") == "user"]
    check("语气标签关闭时用户消息不追加格式提醒",
          bool(u2) and "回复格式" not in u2[-1].get("content", ""))
    check("关闭时 voice_tone 为空", res2.get("voice_tone") == "")

    sent.clear()
    r3 = FakeOllama("好吧\n[tone:invalid]", voice_tone=True)
    res3 = r3.run("你好", "s3", "/tmp")
    check("未知语气值剥离但不采用",
          res3["text"] == "好吧" and res3.get("voice_tone") == "",
          repr((res3.get("text"), res3.get("voice_tone"))))

    # OpenAI 兼容 runner 同样接受 voice_tone（共享基类提示词）
    r4 = OpenAiRunner(model="m", base_url="https://api.example.com/v1",
                      api_key="k", tools=[],
                      hard_rules=build_hard_rules(False, False, False, False),
                      voice_tone=True)
    p = r4._system_prompt_for()
    check("OpenAI runner 也注入朗读语气指令", "朗读语气" in p)


# ---------------- 5. EdgeApp 装配 ----------------

def test_edge_assembly():
    print("\n== 6. build_edge_agent 装配与二级开关 ==")
    tmp = tempfile.mkdtemp(prefix="voice-edge-")
    try:
        env = dict(base_env(), CC_VOICE="1", CC_VOICE_TONE="1",
                   CC_VOICE_PLAY_MODE="chat", CC_VOICE_MAX_CHARS="60",
                   CC_VOICE_TTS_BASE_URL="https://tts.example.com/v1",
                   CC_VOICE_TTS_API_KEY="sk-tts-secret")
        get, gi, gb = getters(env)
        edge = build_edge_agent(get, gi, gb, env=env, root=tmp)
        vs = getattr(edge, "voice_service", None)
        check("CC_VOICE=1 时装配 voice_service",
              vs is not None and vs.mode == "chat" and vs.max_chars == 60
              and vs.tone_enabled is True)
        check("runner.voice_tone 随二级开关开启", edge.runner.voice_tone is True)
        names = edge.runner.enabled_tool_names()
        check("语音气泡不向模型暴露任何新工具",
              not any("voice" in n or "tts" in n or "speak" in n for n in names),
              str(names))

        env2 = dict(base_env(), CC_VOICE="1", CC_VOICE_TONE="0")
        get, gi, gb = getters(env2)
        edge2 = build_edge_agent(get, gi, gb, env=env2, root=tmp + "2")
        check("CC_VOICE_TONE=0 时 runner.voice_tone 关闭",
              edge2.voice_service is not None and edge2.runner.voice_tone is False)
        env3 = dict(base_env(), CC_VOICE="0", CC_VOICE_TONE="1")
        get, gi, gb = getters(env3)
        edge3 = build_edge_agent(get, gi, gb, env=env3, root=tmp + "3")
        check("CC_VOICE=0 时语气标签不生效、不改提示词",
              edge3.voice_service is None and edge3.runner.voice_tone is False)
    finally:
        for d in (tmp, tmp + "2", tmp + "3"):
            shutil.rmtree(d, ignore_errors=True)


# ---------------- 6. WebRuntime + HTTP ----------------

class FakeRunner:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = []

    def clone(self):
        r = FakeRunner()
        r.results = self.results
        r.calls = self.calls
        return r

    def clear_stop(self):
        pass

    def kill_current(self):
        return True

    def session_snapshot(self, sid):
        return [], ""

    def session_restore(self, sid, history=None, summary=""):
        pass

    def session_drop(self, sid):
        pass

    def model_command(self, arg, actor=""):
        return "MODEL"

    def enabled_tool_names(self):
        return []

    def run(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
        self.calls.append(prompt)
        if self.results:
            return self.results.pop(0)
        return {"ok": True, "text": "你好呀", "is_error": False,
                "stopped": False, "timed_out": False,
                "context_usage": None, "usage_footer": ""}


class FakeEdge:
    def __init__(self, env, voice_service=None, runner=None):
        self.voice_service = voice_service
        self.runner = runner or FakeRunner()
        self.model_manager = SimpleNamespace(
            current=lambda: SimpleNamespace(
                id="cloud", harness="openai", label="云端 AI",
                display_label="云端 AI",
                model=env.get("CC_CLOUD_MODEL", "model-a"),
                base_url=env.get("CC_CLOUD_BASE_URL", ""),
                num_ctx=32768, num_predict=1024, summary=False,
                api_key_env="CC_CLOUD_API_KEY"))
        self.persona_manager = SimpleNamespace(
            current_id=lambda: "default", current_label=lambda: "比特")
        self.memory_manager = SimpleNamespace(count=lambda: 0)
        self.web_service = None
        self.ragbox_service = None
        self.vision_service = None
        self.image_service = None
        self.clock_service = None


def make_runtime(tmp, env, post=None, results=None):
    env_path = os.path.join(tmp, ".env")
    with open(env_path, "w", encoding="utf-8", newline="") as f:
        for k, v in env.items():
            f.write(f"{k}={v}\n")
    get, gi, gb = getters(env)
    vs = voice_service_from_env(get, gi, gb, env=env, root=tmp,
                                post_fn=post or FakePost())
    runner = FakeRunner(results)
    edge = FakeEdge(env, voice_service=vs, runner=runner)

    def factory(env_, get_, gi_, gb_):
        return edge

    rt = web.WebRuntime(root=tmp, env_path=env_path, environ={},
                        edge_factory=factory)
    return rt, edge, vs, post or FakePost()


def _http(port, method, path, body=None, token=""):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {}
    if token:
        headers["X-Bit-Token"] = token
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    hs = dict(resp.getheaders())
    conn.close()
    return resp.status, raw, hs


def test_runtime_lazy_synth():
    print("\n== 7. WebRuntime 懒合成 / 缓存 / 闲聊标记 / 路由 ==")
    tmp = tempfile.mkdtemp(prefix="voice-web-")
    try:
        env = dict(base_env(), CC_VOICE="1", CC_VOICE_TONE="1",
                   CC_VOICE_PLAY_MODE="chat", CC_VOICE_MAX_CHARS="80",
                   CC_VOICE_TTS_BASE_URL="https://tts.example.com/v1",
                   CC_VOICE_TTS_API_KEY="sk-tts-secret",
                   CC_VOICE_TTS_MODEL="glm-tts", CC_VOICE_TTS_VOICE="chuichui")
        post = FakePost()
        results = [
            {"ok": True, "text": "开心的一天！", "voice_tone": "happy",
             "is_error": False, "stopped": False, "timed_out": False,
             "context_usage": None, "usage_footer": ""},
            {"ok": True, "text": "啊" * 100, "is_error": False,
             "stopped": False, "timed_out": False,
             "context_usage": None, "usage_footer": ""},
            {"ok": True, "text": "做法：\n```python\nprint(1)\n```",
             "is_error": False, "stopped": False, "timed_out": False,
             "context_usage": None, "usage_footer": ""},
            {"ok": True, "text": "```python\nprint(1)\n```",
             "is_error": False, "stopped": False, "timed_out": False,
             "context_usage": None, "usage_footer": ""},
            {"ok": False, "text": "出错了", "is_error": True,
             "stopped": False, "timed_out": False,
             "context_usage": None, "usage_footer": ""},
        ]
        rt, edge, vs, post = make_runtime(tmp, env, post=post, results=results)
        info = rt.voice_info()
        check("voice_info 返回启用/模式/阈值/语气",
              info.get("enabled") is True and info.get("mode") == "chat"
              and info.get("max_chars") == 80 and info.get("tone") is True)

        evs = list(rt.chat_events("你好"))
        done = evs[-1]
        check("短回复完成事件带 message_id / 可读 / 闲聊标记",
              done.get("type") == "done" and done.get("ok")
              and str(done.get("message_id", "")).startswith("m-")
              and done.get("voice_readable") is True
              and done.get("voice_chitchat") is True, str(done))
        check("回复生成时未自动调用 TTS（点击才合成）",
              len(post.calls) == 0, f"calls={len(post.calls)}")
        detail = rt.session_detail()
        msg = detail["messages"][-1]
        check("消息落库带稳定 id 与隐藏 tone；尚未有语音附件",
              msg.get("id") == done.get("message_id")
              and msg.get("tone") == "happy" and not msg.get("voice")
              and msg.get("voice_readable") is True
              and msg.get("voice_chitchat") is True, str(msg))
        mid = msg["id"]

        r1 = rt.synthesize_voice(rt.session_id, mid)
        check("点击合成成功并返回音频附件元数据",
              r1.get("ok") and r1.get("cached") is False
              and len(r1["voice"]["segments"]) == 1
              and r1["voice"]["segments"][0]["mime"] == "audio/wav"
              and abs((r1["voice"].get("duration") or 0) - 1.6) < 0.05,
              str(r1.get("voice")))
        check("合成请求携带隐藏语气标签",
              len(post.calls) == 1
              and "开心" in post.calls[0]["body"].get("instructions", ""),
              str(post.calls[0]["body"] if post.calls else None))
        check("合成请求不含上下文 footer 或语气标签文本",
              "[tone" not in post.calls[0]["body"].get("input", ""))
        r2 = rt.synthesize_voice(rt.session_id, mid)
        check("重复点击复用缓存、不重复计费",
              r2.get("cached") is True and len(post.calls) == 1)
        detail2 = rt.session_detail()
        msg2 = detail2["messages"][-1]
        check("语音元数据回写到消息并持久化",
              isinstance(msg2.get("voice"), dict)
              and msg2["voice"]["segments"][0]["id"]
              == r1["voice"]["segments"][0]["id"])

        # 长回复：可读但不算闲聊；仍可单条合成
        evs2 = list(rt.chat_events("长一点"))
        d2 = evs2[-1]
        check("长回复：可读但不计入闲聊连播",
              d2.get("voice_readable") is True
              and d2.get("voice_chitchat") is False, str(d2))
        # 代码块：非闲聊，只读说明文字
        evs3 = list(rt.chat_events("代码"))
        d3 = evs3[-1]
        check("含代码块：可读但不计入闲聊",
              d3.get("voice_readable") is True
              and d3.get("voice_chitchat") is False, str(d3))
        mid3 = d3.get("message_id")
        post.calls.clear()
        rt.synthesize_voice(rt.session_id, mid3)
        check("点击朗读代码回复只合成说明文字（跳过代码）",
              len(post.calls) == 1
              and "print" not in post.calls[0]["body"]["input"]
              and "做法" in post.calls[0]["body"]["input"],
              str(post.calls[0]["body"]["input"] if post.calls else None))
        # 纯代码：不可读、合成被拒
        evs4 = list(rt.chat_events("纯代码"))
        d4 = evs4[-1]
        check("纯代码回复不可朗读",
              d4.get("voice_readable") is False
              and d4.get("voice_chitchat") is False)
        try:
            rt.synthesize_voice(rt.session_id, d4.get("message_id"))
            check("纯代码点击合成被拒", False)
        except VoiceError as e:
            check("纯代码点击合成被拒（中文原因）", "没有可朗读" in str(e), str(e))
        # 错误回复：不可朗读、合成被拒
        evs5 = list(rt.chat_events("报错"))
        d5 = evs5[-1]
        check("错误回复不可朗读",
              d5.get("ok") is False and d5.get("voice_readable") is False)
        try:
            rt.synthesize_voice(rt.session_id, d5.get("message_id"))
            check("错误消息点击合成被拒", False)
        except VoiceError as e:
            check("错误消息点击合成被拒（中文原因）", "不能朗读" in str(e), str(e))

        # HTTP 路由
        server, token = web.create_server(rt, host="127.0.0.1", port=0)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            code, raw, _ = _http(port, "GET", "/api/voice/config", token=token)
            data = json.loads(raw.decode("utf-8"))
            check("GET /api/voice/config 返回配置",
                  code == 200 and data.get("ok") and data.get("enabled") is True
                  and data.get("mode") == "chat", str(data))
            code, raw, _ = _http(port, "GET", "/api/voice/config")
            check("语音配置接口无令牌被拒", code == 401)
            code, raw, _ = _http(port, "POST", "/api/voice/synth",
                                 body={"session_id": rt.session_id,
                                       "message_id": mid},
                                 token=token)
            data = json.loads(raw.decode("utf-8"))
            check("POST /api/voice/synth 返回缓存语音",
                  code == 200 and data.get("ok") and data.get("cached") is True,
                  str(data))
            code, raw, _ = _http(port, "POST", "/api/voice/synth",
                                 body={"session_id": rt.session_id,
                                       "message_id": "m-not-exist"},
                                 token=token)
            data = json.loads(raw.decode("utf-8"))
            check("合成不存在消息返回 400 中文错误",
                  code == 400 and "不存在" in data.get("error", ""), str(data))
            st = rt.status()
            check("status 包含语音信息且不含 TTS Key",
                  st.get("voice", {}).get("enabled") is True
                  and "sk-tts-secret" not in json.dumps(st))
        finally:
            server.shutdown()
            server.server_close()
            try:
                th.join(timeout=2)
            except Exception:                      # noqa: BLE001
                pass

        # 未启用时 voice_info
        tmp2 = tempfile.mkdtemp(prefix="voice-off-")
        try:
            env2 = dict(base_env())
            rt2, edge2, _, _ = make_runtime(tmp2, env2)
            info2 = rt2.voice_info()
            check("CC_VOICE=0 时 voice_info.enabled=False",
                  info2.get("enabled") is False and info2.get("mode") == "single")
            try:
                rt2.synthesize_voice("x", "m-1")
                check("未启用时合成被拒", False)
            except VoiceError as e:
                check("未启用时合成被拒（中文原因）", "语音气泡未启用" in str(e), str(e))
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------- 7. 配置 Schema / 校验 ----------------

def test_web_config():
    print("\n== 8. Web 配置 Schema / 校验 / 脱敏 ==")
    ids = {s["id"]: s for s in web_config.SCHEMA}
    check("Schema 有 voice 折叠分区", "voice" in ids and ids["voice"]["collapsed"])
    keys = [f["key"] for f in ids["voice"]["fields"]]
    for k in ("CC_VOICE", "CC_VOICE_PLAY_MODE", "CC_VOICE_MAX_CHARS",
              "CC_VOICE_TONE", "CC_VOICE_TTS_BASE_URL",
              "CC_VOICE_TTS_API_KEY", "CC_VOICE_TTS_MODEL",
              "CC_VOICE_TTS_VOICE", "CC_VOICE_TTS_TIMEOUT"):
        check("Schema 含 " + k, k in keys)
    mode_field = [f for f in ids["voice"]["fields"]
                  if f["key"] == "CC_VOICE_PLAY_MODE"][0]
    check("播放模式默认 single 且三选一",
          mode_field["default"] == "single"
          and [o[0] for o in mode_field["options"]] == ["single", "chat", "all"])
    defaults = {f["key"]: f.get("default") for f in ids["voice"]["fields"]}
    check("语音默认关闭、语气标签默认关闭、阈值 80、模型 glm-tts",
          defaults.get("CC_VOICE") == "0"
          and defaults.get("CC_VOICE_TONE") == "0"
          and defaults.get("CC_VOICE_MAX_CHARS") == "80"
          and defaults.get("CC_VOICE_TTS_MODEL") == "glm-tts"
          and defaults.get("CC_VOICE_TTS_VOICE") == "chuichui")
    check("配置分组标题精简（去「（可选）」后缀与长描述）",
          ids["voice"].get("title") == "语音气泡"
          and not ids["voice"].get("desc")
          and ids["image_gen"].get("title") == "图像生成")

    env = base_env()
    raw = {
        "CC_VOICE": "1", "CC_VOICE_PLAY_MODE": "all",
        "CC_VOICE_MAX_CHARS": "120", "CC_VOICE_TONE": "1",
        "CC_VOICE_TTS_BASE_URL": "https://open.bigmodel.cn/api/paas/v4",
        "CC_VOICE_TTS_API_KEY": "sk-tts-secret",
        "CC_VOICE_TTS_MODEL": "glm-tts", "CC_VOICE_TTS_VOICE": "tongtong",
        "CC_VOICE_TTS_TIMEOUT": "45",
    }
    updates, errors = web_config.normalize_values(raw, env, root=tempfile.gettempdir())
    check("合法语音配置通过校验", not errors, str(errors))
    check("字段写入 updates",
          updates.get("CC_VOICE") == "1"
          and updates.get("CC_VOICE_PLAY_MODE") == "all"
          and updates.get("CC_VOICE_MAX_CHARS") == "120"
          and updates.get("CC_VOICE_TONE") == "1"
          and updates.get("CC_VOICE_TTS_API_KEY") == "sk-tts-secret")

    bad_cases = [
        ({"CC_VOICE_MAX_CHARS": "0"}, "聊天字数"),
        ({"CC_VOICE_MAX_CHARS": "601"}, "聊天字数"),
        ({"CC_VOICE_TTS_TIMEOUT": "2"}, "超时"),
        ({"CC_VOICE_TTS_BASE_URL": "ftp://x"}, "TTS API 地址"),
        ({"CC_VOICE_PLAY_MODE": "yolo"}, "播放模式"),
    ]
    for patch, keyword in bad_cases:
        _, errs = web_config.normalize_values(dict(raw, **patch), env,
                                              root=tempfile.gettempdir())
        check("非法配置被拒：" + list(patch)[0] + "=" + str(list(patch.values())[0]),
              bool(errs), str(errs))

    tmp = tempfile.mkdtemp(prefix="voice-cfg-")
    try:
        env_path = os.path.join(tmp, ".env")
        with open(env_path, "w", encoding="utf-8", newline="") as f:
            for k, v in env.items():
                f.write(f"{k}={v}\n")
        view = web_config.config_view(tmp, web_config.load_env_file(env_path))
        dump = json.dumps(view, ensure_ascii=False)
        check("config_view 包含语音分区且不泄漏密钥", "CC_VOICE_TTS_API_KEY" in dump)
        new_env = web_config.save_config(env_path, raw, root=tmp)
        check("保存后写入 .env",
              new_env.get("CC_VOICE") == "1"
              and new_env.get("CC_VOICE_TTS_VOICE") == "tongtong")
        view2 = web_config.config_view(tmp, new_env)
        dump2 = json.dumps(view2, ensure_ascii=False)
        check("保存后 config_view 不回显 TTS Key 明文",
              "sk-tts-secret" not in dump2)
        secret_f = None
        for sec in view2["sections"]:
            if sec["id"] != "voice":
                continue
            for f in sec["fields"]:
                if f["key"] == "CC_VOICE_TTS_API_KEY":
                    secret_f = f
        check("TTS Key 字段只给 is_set",
              secret_f is not None and secret_f.get("is_set") is True
              and secret_f.get("value") == "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_frontend_assets():
    print("\n== 9. 前端语音气泡资源静态检查 ==")
    ui = os.path.join(ROOT, "app", "web_ui")
    js = open(os.path.join(ui, "app.js"), encoding="utf-8").read()
    css = open(os.path.join(ui, "style.css"), encoding="utf-8").read()
    for token in ("/api/voice/config", "/api/voice/synth", "voice-bar",
                  "voiceEligibleForMode", "nextVoiceBubbleAfter",
                  "stopVoicePlayback", "onVoiceBarClick",
                  "voiceUnlocked", "loadVoiceConfig"):
        check("app.js 含 " + token, token in js)
    check("app.js 单气泡/闲聊/全部三种模式判定",
          'mode === "single"' in js and 'mode === "all"' in js
          and 'mode === "chat"' in js)
    check("app.js 二次点击当前气泡急停",
          "state.voicePlaying === bubble" in js
          and "stopVoicePlayback(true)" in js)
    check("配置页语音气泡含智谱 / 豆包参考模板",
          "VOICE_PRESETS" in js and "智谱 GLM-TTS" in js
          and "豆包 Seed-TTS 3.0" in js
          and "glm-tts" in js and "doubao-seed-tts-3.0" in js)
    check("豆包 Seed-TTS 3.0 模板默认音色为团子 3.0",
          "doubao-seed-tts-3.0" in js and 'voice: "团子 3.0"' in js
          and 'voice: "Jamie 3.0"' not in js)
    check("style.css 含语音条与播放态样式",
          ".voice-bar" in css and "voice-playing" in css
          and "voice-wave" in css)


def main():
    test_text_helpers()
    test_audio_helpers()
    test_voice_service()
    test_doubao_v3()
    test_harness_tone()
    test_edge_assembly()
    test_runtime_lazy_synth()
    test_web_config()
    test_frontend_assets()
    print()
    if FAIL:
        print("失败项：")
        for n in FAIL:
            print("  - " + n)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
