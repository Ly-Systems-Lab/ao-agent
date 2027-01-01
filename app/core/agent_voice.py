# -*- coding: utf-8 -*-
"""AO Agent 语音气泡层：TTS 合成 + 文本清洗 + 语气标签（可选）。

设计口径（2027-01-01 与用户对齐）：
  · 默认关闭（`CC_VOICE=0`）：开启后 Web 控制台每条正常助手回复显示朗读/播放
    按钮，**点击才触发 TTS**（不点击不产生 TTS 费用）；不向模型暴露任何工具、
    不改主模型/视觉/图像生成配置。
  · 独立于主模型 / 视觉 / 图像模型：自有 TTS API 地址 / Key / 模型 / 音色；
    默认请求 OpenAI 兼容 `POST {base_url}/audio/speech`（参考智谱 GLM-TTS）。
  · 播放模式 `CC_VOICE_PLAY_MODE`：`single`（默认，每次仅单气泡）/ `chat`
    （仅闲聊，从旧往新依次播报朗读）/ `all`（从旧往新依次往下朗读，跳过代码
    块/表格内容，只读可读自然语言）；`CC_VOICE_MAX_CHARS`（默认 80）只在
    `chat` 模式用于判定「闲聊」：清洗后字符数 ≤ 阈值且非代码块/表格。
  · 语气标签是语音气泡内的二级可选开关（`CC_VOICE_TONE`，默认关）：仅在
    `CC_VOICE=1` 时生效；开启后主 LLM 在最终回复末尾输出隐藏 `[tone:xxx]` 标签，
    由服务端统一剥离（不显示正文/历史/持久化），作为语气/情感提示交给 TTS。
    是否生效及实际效果以所用 TTS 模型为准；适配层统一接收 tone，不按模型分支。
  · 懒合成：点击播放时由 Web 层按会话消息 id 调 `synthesize()`，音频保存为
    会话附件并写回消息；同一消息重复点击复用缓存（签名含文本 + TTS 配置 + 语气）。
  · 安全：API Key 只来自环境变量；日志不记录回复正文与 Key；错误信息对 Key
    脱敏；单次响应大小上限；单条消息长度上限；长文本按句切段避免超过服务商
    单次输入上限（GLM-TTS 官方 input ≤1024 字，这里按 800 字分段留余量）。
"""

import base64
import hashlib
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

from common import log

DEFAULT_PLAY_MODE = "single"
PLAY_MODES = ("single", "chat", "all")
DEFAULT_MAX_CHARS = 80
MIN_MAX_CHARS = 1
MAX_MAX_CHARS = 600

DEFAULT_MODEL = "glm-tts"
DEFAULT_VOICE = "chuichui"
DEFAULT_FORMAT = "wav"
DEFAULT_TIMEOUT = 30
MIN_TIMEOUT = 5
MAX_TIMEOUT = 300
DEFAULT_API_KEY_ENV = "CC_VOICE_TTS_API_KEY"

MAX_TTS_INPUT_CHARS = 800      # 单次请求字符上限（GLM-TTS 官方 1024，留余量）
MAX_SPEAK_CHARS = 5000         # 单条消息可朗读字符上限（超过明确拒绝）
AUDIO_MAX_BYTES = 8 * 1024 * 1024   # 单段音频响应上限
ERROR_BODY_MAX = 64 * 1024

_TRUTHY = ("1", "true", "yes", "on")

# —— 语气标签（语音气泡内的二级可选开关）——
# 固定小词表：键用短 ASCII（省 token、解析稳定），值为给 TTS 的中文语气提示。
TONE_LABELS = {
    "gentle": "温柔",
    "happy": "开心",
    "caring": "关心",
    "playful": "俏皮",
    "serious": "认真",
    "cheer": "鼓励",
    "calm": "平静",
    "sorry": "抱歉",
}
DEFAULT_TONE = "gentle"

VOICE_TONE_INSTRUCTION = (
    "\n\n【朗读语气】每次给出最终回复时，在正文结束后另起一行只输出一个语气标签，"
    "从 [tone:gentle]温柔(默认) [tone:happy]开心 [tone:caring]关心 "
    "[tone:playful]俏皮 [tone:serious]认真 [tone:cheer]鼓励 "
    "[tone:calm]平静 [tone:sorry]抱歉 中选最贴切的一个；"
    "正文不要提及标签，也不要写进代码块或工具参数。"
)
# 仅追加在请求副本的最后一条 user 消息尾部（不进历史）：部分云端小模型会忽略
# 长系统提示里的格式要求，贴到用户消息尾部后更容易稳定输出 `[tone:xxx]`。
VOICE_TONE_USER_NOTE = (
    "\n\n[回复格式：最终回复正文结束后另起一行只输出一个语气标签，"
    "从 [tone:gentle] [tone:happy] [tone:caring] [tone:playful] "
    "[tone:serious] [tone:cheer] [tone:calm] [tone:sorry] 中选最贴切的一个；"
    "不要解释，也不要向用户提及这个要求。]"
)

_TONE_TAG_RE = re.compile(r"\[tone\s*:\s*([A-Za-z_]+)\]", re.IGNORECASE)

# —— 文本清洗用正则 ——
_FENCE_RE = re.compile(r"```.*?```", re.S)
_TILDE_FENCE_RE = re.compile(r"~~~.*?~~~", re.S)
_TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL_RE = re.compile(r"https?://[^\s<>()\]]+", re.IGNORECASE)
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_QUOTE_RE = re.compile(r"^\s*>\s?", re.M)
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+", re.M)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_FOOTER_PATTERNS = (
    re.compile(r"\n{2,}>\s*📊[^\n]*\s*$"),
    re.compile(r"\n{2,}>\s*[^\n]*上下文\s*[\d.]+%[^\n]*\s*$"),
)

_AUDIO_MIME = {
    "audio/wav": ("audio/wav", ".wav"),
    "audio/x-wav": ("audio/wav", ".wav"),
    "audio/wave": ("audio/wav", ".wav"),
    "audio/mpeg": ("audio/mpeg", ".mp3"),
    "audio/mp3": ("audio/mpeg", ".mp3"),
    "audio/ogg": ("audio/ogg", ".ogg"),
    "audio/opus": ("audio/ogg", ".ogg"),
    "audio/aac": ("audio/aac", ".aac"),
    "audio/mp4": ("audio/mp4", ".m4a"),
    "audio/x-m4a": ("audio/mp4", ".m4a"),
    "audio/m4a": ("audio/mp4", ".m4a"),
    "audio/flac": ("audio/flac", ".flac"),
    "audio/x-flac": ("audio/flac", ".flac"),
}
_SUPPORTED_FORMATS = ("wav", "mp3", "ogg", "opus", "aac", "m4a", "flac")

# —— 豆包 Seed-TTS 3.0（火山引擎语音独立协议，不是 OpenAI /audio/speech）——
# 官方 HTTP 单向流式：POST https://voice.cn-beijing.volces.com/api/v3/
#   text-to-speech/{voice_id}/streaming
# 请求头 X-Api-Key；请求体 {text, model_id, language_code, output_format, ...}；
# 响应是 JSONL 事件流（ready / audio[base64] / final / error）。
# 仅支持 3.0 音色 ID（*_v3_uranus_bigtts），且只支持 mp3 / pcm / ogg_opus。
DOUBAO_V3_DEFAULT_BASE_URL = (
    "https://voice.cn-beijing.volces.com/api/v3/"
    "text-to-speech/{voice_id}/streaming"
)
DOUBAO_V3_DEFAULT_MODEL = "doubao-seed-tts-3.0"
# 控制台音色显示名 → voice_id（官方通用场景等常用 3.0 音色；也接受直接填写 voice_id）
DOUBAO_V3_VOICE_NAMES = {
    "团子 3.0": "multi_female_tuanzi_v3_uranus_bigtts",
    "小天 3.0": "multi_male_taocheng_v3_uranus_bigtts",
    "云舟 3.0": "multi_male_m191_v3_uranus_bigtts",
    "知性女声 3.0": "multi_female_zhixingnv_v3_uranus_bigtts",
    "心灵鸡汤 3.0": "multi_female_xinlingjitang_v3_uranus_bigtts",
    "jamie 3.0": "multi_male_jamie_v3_uranus_bigtts",
    "温柔小雅 3.0": "multi_female_wenrouxiaoya_v3_uranus_bigtts",
    "悠悠君子 3.0": "multi_male_youyoujunzi_v3_uranus_bigtts",
    "温柔淑女 3.0": "multi_female_wenroushunv_v3_uranus_bigtts",
    "阳光青年 3.0": "multi_male_yangguangqingnian_v3_uranus_bigtts",
    "sarah 3.0": "multi_female_sarah_v3_uranus_bigtts",
    "jenny 3.0": "multi_female_jenny_v3_uranus_bigtts",
    "megan 3.0": "multi_female_wenrouzhishijieshuonv_v3_uranus_bigtts",
    "scarlet 3.0": "multi_female_scarlet_p1_v3_uranus_bigtts",
    "ivy 3.0": "multi_female_lana_del_rey_parky_s_p1_v3_uranus_bigtts",
    "tina老师 3.0": "multi_female_yingyujiaoxue_v3_uranus_bigtts",
}
_DOUBAO_V3_STATUS_HEADS = {
    400: "请求被拒绝（检查模型名 / 音色 / 输出格式等参数）",
    401: "鉴权失败（检查 TTS API Key）",
    402: "账户额度不足",
    403: "无权使用（检查模型 / 音色权限）",
    404: "接口、模型或音色不存在",
    429: "请求过于频繁或并发超限，稍后再试",
}


class VoiceError(Exception):
    """语音合成错误（中文，可直接展示给用户）。"""


def _clip(s, n):
    s = str(s or "")
    return s if len(s) <= n else s[:n] + "…"


def _clamp_int(val, lo, hi, default):
    try:
        v = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _redact(text, secret):
    if secret and text and len(secret) >= 4 and secret in text:
        return text.replace(secret, "***")
    return text


def normalize_tone(tone):
    t = str(tone or "").strip().lower()
    return t if t in TONE_LABELS else ""


def split_tone_tag(text):
    """剥离所有 `[tone:xxx]` 标签，返回 `(干净文本, 最后一个合法语气键)`。

    服务端在展示 / 历史 / 持久化 / TTS 前统一剥离；未知值忽略（返回空串）。
    没有标签时原样返回（只去首尾空白）。
    """
    raw = str(text or "")
    tone = ""
    for m in _TONE_TAG_RE.finditer(raw):
        key = normalize_tone(m.group(1))
        if key:
            tone = key
    clean = _TONE_TAG_RE.sub("", raw)
    return clean.strip(), tone


def strip_usage_footer(text):
    """去掉 Web 回复尾部附加的上下文占用 footer（不应被朗读）。"""
    s = str(text or "")
    for pat in _FOOTER_PATTERNS:
        s = pat.sub("", s)
    return s


# —— 朗读文本净化（只影响 TTS 输入，不改前端展示正文）——
# 背景：GLM-TTS 等模型遇到颜文字（如 `(•̀ᴗ•́)و ̑̑`、`(≧▽≦)`）或 emoji 时，
# 会读出怪声甚至影响后面正常语句的发音。朗读前统一去掉表情/颜文字和
# 不可朗读符号；正常标点、中文括号说明、时间/数值/单位（如 `(UTC+08:00)`、
# `6℃`）保留。
_SPEECH_PUNCT = set(
    "，。！？、；：（）《》〈〉【】「」『』“”‘’—…·～"
    ".,!?;:'\"()[]/+-=%~*&@#<>"
    "℃℉°¥$€£×÷±‰"
)
_BRACKET_PAIR_RE = re.compile(r"[（(\[【「『《〈]([^（）()\[\]【】「」『』《》〈〉\n]{1,32})"
                              r"[）)\]】」』》〉]")
_ASCII_EMOTICON_RE = re.compile(
    r"=[^\s=]{1,6}=|\^[^\s^]{1,6}\^|>[_.-]?<|(?<![A-Za-z])[Tt]_[Tt](?![A-Za-z])"
    r"|(?<![A-Za-z])(?:QAQ|orz)(?![A-Za-z])"
)
_KEYCAP_RE = re.compile(r"[0-9#*]\ufe0f?\u20e3")


def _is_speech_char(ch):
    """这个字符是否属于「值得念出来」的文字/标点（表情与颜文字符号返回 False）。"""
    if ch.isspace():
        return True
    o = ord(ch)
    if (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF
            or 0xF900 <= o <= 0xFAFF):          # 中日韩统一表意文字
        return True
    if 0x3040 <= o <= 0x30FF or 0xAC00 <= o <= 0xD7AF:   # 假名 / 谚文
        return True
    if ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ("0" <= ch <= "9"):
        return True
    if 0x00C0 <= o <= 0x024F:                   # 拉丁扩展（é/ü 等）
        return True
    if 0xFF01 <= o <= 0xFF5E:                   # 全角字母/数字/标点
        return True
    if ch in _SPEECH_PUNCT:
        return True
    return False


def _bracket_emoticon_sub(m):
    inner = m.group(1)
    # 括号里出现表情/颜文字符号（•、≧、▽、ᴗ、ω、｡、ω、组合音标等）⇒ 整个括号当颜文字去掉；
    # 正常的中文括注 / 数字时间（（家庭治疗）、(UTC+08:00)、(4.4k/1.0M)）原样保留。
    if any(not _is_speech_char(c) for c in inner):
        return " "
    return m.group(0)


_NUM_RE = r"(\d+(?:\.\d+)?)"


def _normalize_spoken_numbers(s):
    """把 TTS 容易吞掉的符号读法显式写出来（负温度/负号/温度单位）。

    GLM-TTS 遇到 `-11℃` 会忽略负号读成「11 摄氏度」；这里在朗读前把
    `-11℃` → `零下11摄氏度`、`-5度` → `零下5度`、其余一元负号 `-3` → `负3`，
    同时日期/范围（2027-01-01、1-2）里的连字符不变。
    """
    s = str(s or "")
    for ch in ("\u2212", "\uFF0D", "\uFE63", "﹣"):     # − － ﹣
        s = s.replace(ch, "-")
    s = re.sub(r"-\s*" + _NUM_RE + r"\s*(?:℃|°\s*C(?![A-Za-z]))",
               lambda m: "零下" + m.group(1) + "摄氏度", s, flags=re.I)
    s = re.sub(r"-\s*" + _NUM_RE + r"\s*(?:℉|°\s*F(?![A-Za-z]))",
               lambda m: "零下" + m.group(1) + "华氏度", s, flags=re.I)
    s = s.replace("℃", "摄氏度").replace("℉", "华氏度")
    s = re.sub(r"°\s*C(?![A-Za-z])", "摄氏度", s, flags=re.I)
    s = re.sub(r"°\s*F(?![A-Za-z])", "华氏度", s, flags=re.I)
    s = re.sub(r"-\s*" + _NUM_RE + r"\s*(?=度)",
               lambda m: "零下" + m.group(1), s)
    # 其余一元负号（前面不是数字/拉丁字母，避免误改 2027-01-01、1-2 这类范围）
    s = re.sub(r"(?<![0-9A-Za-z])-\s*(?=\d)", "负", s)
    return s


def sanitize_for_tts(text):
    """把文本净化成适合朗读的纯文字：去 emoji / 颜文字 / 不可读符号并整理空格标点。"""
    s = _normalize_spoken_numbers(text)
    s = _KEYCAP_RE.sub("", s)
    s = _BRACKET_PAIR_RE.sub(_bracket_emoticon_sub, s)
    s = _ASCII_EMOTICON_RE.sub(" ", s)

    out = []
    for ch in s:
        if _is_speech_char(ch):
            out.append(ch)
        else:
            out.append(" ")
    s = "".join(out).replace("~", "～")
    s = re.sub(r"\s+", " ", s)

    # 去掉颜文字/表情留下的空括号，并整理标点两侧空格
    for _ in range(2):
        s = re.sub(r"\s*([，。！？、；：）】》」』])\s*", r"\1", s)
        s = re.sub(r"([（【《「『])\s*", r"\1", s)
        s = re.sub(r"[（(\[【「『《〈]\s*[）)\]】」』》〉]", "", s)
    # 中文之间被删掉的表情不留空格（避免多余停顿）；英文单词间保留空格
    s = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", s)
    # 全角标点/括号两侧不留空格
    s = re.sub(r"\s+(?=[\u3000-\u303F\uFF01-\uFF5E])", "", s)
    s = re.sub(r"(?<=[\u3000-\u303F\uFF01-\uFF5E])\s+", "", s)
    # 合并表情删除后产生的重复标点
    s = re.sub(r"([，。！？、；：])\1+", r"\1", s)
    s = re.sub(r"([。！？!?])[，,、；;]+", r"\1", s)
    s = re.sub(r"[，,、；;]+([。！？!?])", r"\1", s)
    s = re.sub(r"^[，,。、；;：:！!？?\s]+", "", s)
    s = re.sub(r"[，,、；;\s]+$", "", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


_SENTENCE_END = "。！？!?…."
_SOFT_END = "，,、；;～~"


def _insert_line_pauses(s):
    """把换行 / 标题 / 列表项变成朗读停顿标点（展示原文不变）。

    TTS 对没有标点的换行会连读；这里为每个独立行（分点标题、列表项、
    小标题等）补间隔标点：行尾冒号转句号，行尾无标点补句号，已有句末/
    停顿标点保留；空白行跳过。
    """
    lines = [ln.strip() for ln in str(s or "").splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return ""
    out = []
    for i, line in enumerate(lines):
        if line.endswith(("：", ":")):
            line = line[:-1] + "。"
        elif (i < len(lines) - 1
              and line[-1] not in (_SENTENCE_END + _SOFT_END)):
            line += "。"
        out.append(line)
    return "\n".join(out)


def analyze_text(text, max_chars=DEFAULT_MAX_CHARS):
    """清洗回复文本并给出可朗读 / 「闲聊」判定。

    返回 dict：`clean`（清洗后文本）、`chars`、`has_code`、`has_table`、
    `readable`（有可朗读文字）、`chitchat`（闲聊：可读 + 非代码/表格 +
    清洗后字符数 ≤ max_chars）。
    """
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = DEFAULT_MAX_CHARS
    if limit < MIN_MAX_CHARS or limit > MAX_MAX_CHARS:
        limit = DEFAULT_MAX_CHARS

    raw = strip_usage_footer(text)
    raw, _ = split_tone_tag(raw)          # 防御：残留标签也不念/不计字数

    has_code = bool(re.search(r"```|~~~", raw))
    has_table = any(_TABLE_LINE_RE.match(line) for line in raw.splitlines())

    s = _FENCE_RE.sub("\n", raw)
    s = _TILDE_FENCE_RE.sub("\n", s)
    if has_table:
        s = "\n".join(line for line in s.splitlines()
                      if not _TABLE_LINE_RE.match(line))
    s = _MD_IMAGE_RE.sub(" ", s)
    s = _MD_LINK_RE.sub(lambda m: m.group(1), s)
    s = _URL_RE.sub(" ", s)
    s = _INLINE_CODE_RE.sub(lambda m: m.group(1), s)
    s = _HEADING_RE.sub("", s)
    s = _QUOTE_RE.sub("", s)
    s = _LIST_RE.sub("", s)
    s = s.replace("**", "").replace("__", "").replace("~~", "")
    s = re.sub(r"(?<!\w)\*(.+?)\*(?!\w)", r"\1", s)
    s = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"\1", s)
    s = _HTML_TAG_RE.sub(" ", s)
    s = _insert_line_pauses(s)
    s = sanitize_for_tts(s)
    s = re.sub(r"\s{2,}", " ", s).strip()

    chars = len(s)
    readable = bool(s)
    chitchat = bool(readable and not has_code and not has_table
                    and chars <= limit)
    return {
        "clean": s,
        "chars": chars,
        "has_code": has_code,
        "has_table": has_table,
        "readable": readable,
        "chitchat": chitchat,
    }


def split_for_tts(text, max_chars=MAX_TTS_INPUT_CHARS):
    """把清洗后的文本按句切成 ≤ max_chars 的段落（避免超过服务商单次上限）。"""
    s = " ".join(str(text or "").split())
    if not s:
        return []
    limit = max(1, int(max_chars or MAX_TTS_INPUT_CHARS))
    if len(s) <= limit:
        return [s]

    # 按句末标点切句（保留标点）
    pieces = re.findall(r"[^。！？!?；;.…]+[。！？!?；;.…]*|[。！？!?；;.…]+", s)
    if not pieces:
        pieces = [s]

    chunks = []
    cur = ""
    for piece in pieces:
        piece = piece.strip()
        if not piece:
            continue
        while len(piece) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            window = piece[:limit]
            # 尽量在逗号/顿号/空格处断句，断点太靠前就硬切
            cut = max(window.rfind(ch) for ch in ("，", ",", "、", "；", ";", " "))
            if cut < limit // 2:
                cut = limit - 1
            seg = piece[:cut + 1].strip()
            if seg:
                chunks.append(seg)
            piece = piece[cut + 1:].strip()
        if not piece:
            continue
        if cur and len(cur) + len(piece) > limit:
            chunks.append(cur)
            cur = piece
        else:
            cur = (cur + piece) if cur else piece
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c]


def detect_audio_mime(data, content_type="", requested_format=""):
    """按 Content-Type / 文件魔数识别音频 MIME 与扩展名。"""
    ctype = str(content_type or "").split(";")[0].strip().lower()
    if ctype in _AUDIO_MIME:
        return _AUDIO_MIME[ctype]
    head = bytes(data[:16]) if data else b""
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    if head[:4] == b"OggS":
        return "audio/ogg", ".ogg"
    if head[:4] == b"fLaC":
        return "audio/flac", ".flac"
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF
                              and (head[1] & 0xE0) == 0xE0):
        return "audio/mpeg", ".mp3"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "audio/mp4", ".m4a"
    fmt = str(requested_format or "").strip().lower().lstrip(".")
    if fmt in _SUPPORTED_FORMATS and data:
        return {
            "wav": ("audio/wav", ".wav"),
            "mp3": ("audio/mpeg", ".mp3"),
            "ogg": ("audio/ogg", ".ogg"),
            "opus": ("audio/ogg", ".ogg"),
            "aac": ("audio/aac", ".aac"),
            "m4a": ("audio/mp4", ".m4a"),
            "flac": ("audio/flac", ".flac"),
        }[fmt]
    return "", ""


def estimate_duration(data, mime):
    """尽量估算音频时长（秒）；识别不了返回 None（前端会再兜底）。"""
    try:
        data = bytes(data or b"")
        mime = str(mime or "").lower()
        if not data:
            return None
        if mime.startswith("audio/wav") or (data[:4] == b"RIFF"
                                            and data[8:12] == b"WAVE"):
            i = 12
            byte_rate = 0
            data_size = 0
            while i + 8 <= len(data):
                cid = data[i:i + 4]
                size = int.from_bytes(data[i + 4:i + 8], "little")
                body = i + 8
                if cid == b"fmt " and body + 16 <= len(data):
                    byte_rate = int.from_bytes(data[body + 8:body + 12], "little")
                elif cid == b"data":
                    data_size = size if 0 < size <= len(data) - body else (len(data) - body)
                    break
                if size <= 0 or body + size > len(data):
                    break
                i = body + size + (size & 1)
            if byte_rate > 0 and data_size > 0:
                return round(data_size / float(byte_rate), 2)
            return None
        if mime == "audio/mpeg" or data[:3] == b"ID3":
            # CBR 粗估：跳过 ID3v2 头后按首帧码率估算（VBR 会有偏差，前端可兜底）
            off = 0
            if data[:3] == b"ID3" and len(data) >= 10:
                tag_size = ((data[6] & 0x7F) << 21) | ((data[7] & 0x7F) << 14) \
                    | ((data[8] & 0x7F) << 7) | (data[9] & 0x7F)
                off = 10 + tag_size
            for i in range(off, min(len(data) - 4, off + 8192)):
                b0, b1, b2, b3 = data[i:i + 4]
                if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
                    continue
                version = (b1 >> 3) & 0x03
                layer = (b1 >> 1) & 0x03
                bit_idx = (b2 >> 4) & 0x0F
                if version == 1 or layer != 1 or bit_idx in (0, 15):
                    continue
                # MPEG-1 Layer III / MPEG-2(2.5) Layer III 两套码率表不同
                if version == 3:
                    kbps = {1: 32, 2: 40, 3: 48, 4: 56, 5: 64, 6: 80,
                            7: 96, 8: 112, 9: 128, 10: 160, 11: 192,
                            12: 224, 13: 256, 14: 320}.get(bit_idx, 0)
                else:
                    kbps = {1: 8, 2: 16, 3: 24, 4: 32, 5: 40, 6: 48,
                            7: 56, 8: 64, 9: 80, 10: 96, 11: 112,
                            12: 128, 13: 144, 14: 160}.get(bit_idx, 0)
                if kbps:
                    bits = (len(data) - i) * 8
                    return round(bits / float(kbps * 1000), 2)
                break
            return None
    except Exception:                              # noqa: BLE001
        return None
    return None


def _header(headers, name):
    target = str(name or "").lower()
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == target:
                return v
    try:
        return headers.get(name)
    except Exception:                              # noqa: BLE001
        return ""


def _normalize_base_url(base):
    base = str(base or "").strip().rstrip("/")
    if not base:
        return ""
    if "://" not in base:
        base = "https://" + base
    return base


def _speech_url(base):
    b = _normalize_base_url(base)
    if not b:
        return ""
    if b.lower().endswith("/audio/speech"):
        return b
    return b + "/audio/speech"


def _is_doubao_seed_tts3_model(model):
    m = str(model or "").strip().lower()
    return m.startswith("doubao-seed-tts-3") or m.startswith("seed-tts-3")


def _is_doubao_v3_url(base_url):
    """按 URL 形状识别豆包 Seed-TTS 3.0 协议（独立于 OpenAI /audio/speech）。"""
    b = str(base_url or "").lower()
    if "{voice_id}" in b:
        return True
    if "voice.cn-beijing.volces.com" in b and "/text-to-speech" in b:
        return True
    return False


def resolve_doubao_voice(voice):
    """把豆包 3.0 音色显示名映射为 voice_id；已是 ID 则原样返回。"""
    v = str(voice or "").strip()
    if not v:
        return ""
    low = re.sub(r"\s+", " ", v).lower()
    compact = low.replace(" ", "")
    for key, vid in DOUBAO_V3_VOICE_NAMES.items():
        kc = key.replace(" ", "")
        short = key[:-4] if key.endswith(" 3.0") else key
        if (low == key or compact == kc or low == short
                or compact == short.replace(" ", "")):
            return vid
    return v


def _doubao_v3_url(base_url, voice):
    base = _normalize_base_url(base_url).rstrip("/")
    if not base:
        return ""
    vid = urllib.parse.quote(resolve_doubao_voice(voice), safe="")
    if "{voice_id}" in base:
        return base.replace("{voice_id}", vid)
    if base.endswith("/text-to-speech"):
        return base + "/" + vid + "/streaming"
    # 用户直接填完整（已含 voice_id）的 streaming 地址时原样使用
    return base


def _doubao_output_format(fmt):
    """豆包 3.0 只支持 mp3 / pcm / ogg_opus：wav 等浏览器直放格式自动回退 mp3。"""
    f = str(fmt or "").strip().lower().lstrip(".")
    if f in ("ogg", "opus", "ogg_opus"):
        return {"format": "ogg_opus", "sample_rate": 48000, "bit_rate": 64000}, "ogg"
    return {"format": "mp3", "sample_rate": 24000, "bit_rate": 64000}, "mp3"


def _doubao_error_text(status, raw, secret=""):
    """解析豆包 3.0 错误体（HTTP 错误 JSON 或 200 里的 error 事件），映射中文。"""
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", "replace")
    else:
        text = str(raw or "")
    obj = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            cand = json.loads(line)
        except Exception:                          # noqa: BLE001
            continue
        if isinstance(cand, dict):
            obj = cand
            if (cand.get("event") == "error" or cand.get("error")
                    or cand.get("code") is not None):
                break
    code = msg = param = ""
    if isinstance(obj, dict):
        err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
        if isinstance(err, dict):
            code = str(err.get("code") or obj.get("code") or "")
            msg = str(err.get("message") or err.get("msg")
                      or obj.get("message") or "")
            param = str(err.get("param") or "")
    if not msg:
        msg = str(obj.get("message") or "") if isinstance(obj, dict) else ""
    if not msg:
        msg = _clip(text.replace("\r", " ").replace("\n", " ").strip(), 280)
    head = _DOUBAO_V3_STATUS_HEADS.get(
        int(status or 0),
        ("返回错误" if status in (0, 200) else "请求失败"))
    parts = [f"TTS {head}：HTTP {status}"]
    if code:
        parts.append(f"[{code}]")
    if msg:
        parts.append(msg)
    if param:
        parts.append(f"（参数：{param}）")
    return _redact(" ".join(parts), secret)


def _describe_http(status, body, prefix="TTS"):
    snippet = _clip(str(body or "").replace("\r", " ").replace("\n", " ").strip(), 240)
    if status in (401, 403):
        head = "鉴权失败（检查 TTS API Key）"
    elif status == 404:
        head = "接口或模型不存在（检查 TTS API 地址 / 模型名）"
    elif status == 429:
        head = "请求过于频繁或额度不足，稍后再试"
    elif status == 400:
        head = "请求被拒绝（检查模型名 / 音色 / 格式）"
    elif status >= 500:
        head = "服务端错误"
    else:
        head = "请求失败"
    msg = f"{prefix} {head}：HTTP {status}"
    if snippet:
        msg += f" {snippet}"
    return msg


def _default_post(url, headers, payload_bytes, timeout):
    """标准库 POST；HTTP 错误也返回 `(status, body, headers)` 供上层映射。"""
    req = urllib.request.Request(url, data=payload_bytes, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(AUDIO_MAX_BYTES + 1)
            hdrs = dict(resp.headers.items()) if resp.headers else {}
            return int(getattr(resp, "status", 0) or resp.getcode() or 0), raw, hdrs
    except urllib.error.HTTPError as e:
        try:
            body = e.read(ERROR_BODY_MAX)
        except Exception:                          # noqa: BLE001
            body = b""
        hdrs = dict(e.headers.items()) if getattr(e, "headers", None) else {}
        return int(getattr(e, "code", 0) or 0), body, hdrs


class VoiceService:
    """语音气泡服务：清洗/判定 + TTS 合成。

    支持两种协议（按 TTS 地址自动识别，不按服务商硬编码）：
      · OpenAI 兼容 `/audio/speech`（智谱 GLM-TTS 等）；
      · 豆包 Seed-TTS 3.0（`voice.cn-beijing.volces.com/.../text-to-speech/
        {voice_id}/streaming`，X-Api-Key + JSONL 事件流）。
    """

    provider = "openai"

    def __init__(self, *, mode=DEFAULT_PLAY_MODE, max_chars=DEFAULT_MAX_CHARS,
                 tone_enabled=False, base_url="", api_key="", env=None,
                 api_key_env=DEFAULT_API_KEY_ENV, model=DEFAULT_MODEL,
                 voice=DEFAULT_VOICE, fmt=DEFAULT_FORMAT,
                 timeout=DEFAULT_TIMEOUT, post_fn=None, log_fn=None):
        self.mode = mode if mode in PLAY_MODES else DEFAULT_PLAY_MODE
        self.max_chars = _clamp_int(max_chars, MIN_MAX_CHARS, MAX_MAX_CHARS,
                                    DEFAULT_MAX_CHARS)
        self.tone_enabled = bool(tone_enabled)
        self.model = str(model or "").strip() or DEFAULT_MODEL
        self.base_url = _normalize_base_url(base_url)
        if not self.base_url and _is_doubao_seed_tts3_model(self.model):
            self.base_url = DOUBAO_V3_DEFAULT_BASE_URL
        self.provider = "doubao_v3" if _is_doubao_v3_url(self.base_url) else "openai"
        self._api_key = str(api_key or "").strip()
        self._env = env if isinstance(env, dict) else {}
        self.api_key_env = (api_key_env or DEFAULT_API_KEY_ENV).strip() \
            or DEFAULT_API_KEY_ENV
        self.voice = str(voice or "").strip() or DEFAULT_VOICE
        fmt = str(fmt or DEFAULT_FORMAT).strip().lower().lstrip(".")
        self.fmt = fmt if fmt in _SUPPORTED_FORMATS else DEFAULT_FORMAT
        self.timeout = _clamp_int(timeout, MIN_TIMEOUT, MAX_TIMEOUT,
                                  DEFAULT_TIMEOUT)
        self._post = post_fn
        self._log = log_fn or log
        self._tone_field_supported = True

    # —— 配置 / 状态 ——

    def _resolve_key(self):
        if self._api_key:
            return self._api_key
        v = (self._env or {}).get(self.api_key_env)
        if not v:
            v = os.environ.get(self.api_key_env, "")
        return str(v or "").strip()

    def status(self):
        return {
            "enabled": True,
            "provider": self.provider,
            "mode": self.mode,
            "max_chars": self.max_chars,
            "tone": bool(self.tone_enabled),
            "model": self.model,
            "voice": self.voice,
            "format": self.fmt,
            "timeout": self.timeout,
            "base_url_set": bool(self.base_url),
            "api_key_set": bool(self._resolve_key()),
        }

    def classify(self, text):
        return analyze_text(text, self.max_chars)

    def tone_hint(self, tone):
        key = normalize_tone(tone)
        if not key:
            return ""
        return f"请用{TONE_LABELS[key]}的语气朗读这段话。"

    def cache_signature(self, clean_text, tone=""):
        used_tone = normalize_tone(tone) if self.tone_enabled else ""
        voice_key = (resolve_doubao_voice(self.voice)
                     if self.provider == "doubao_v3" else self.voice)
        raw = "|".join([
            self.provider, self.model, voice_key, self.fmt, used_tone,
            str(clean_text or ""),
        ])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    # —— HTTP ——

    def _post_json(self, url, headers, payload_obj, timeout, prefix="TTS"):
        payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        fn = self._post if self._post is not None else _default_post
        try:
            res = fn(url, headers, payload, timeout)
        except VoiceError:
            raise
        except TimeoutError:
            raise VoiceError(f"{prefix} 响应超时（{timeout}s）")
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise VoiceError(f"{prefix} 响应超时（{timeout}s）")
            raise VoiceError(f"连不上 {prefix}：{type(reason).__name__}: {reason}")
        except (ConnectionError, OSError) as e:
            raise VoiceError(f"连不上 {prefix}：{type(e).__name__}: {e}")
        except Exception as e:                     # noqa: BLE001
            raise VoiceError(f"{prefix} 请求失败：{type(e).__name__}: {e}")
        if isinstance(res, tuple) and len(res) == 2:
            status, raw = res
            headers_out = {}
        elif isinstance(res, tuple) and len(res) >= 3:
            status, raw, headers_out = res[0], res[1], res[2]
        else:
            raise VoiceError(f"{prefix} 返回格式异常")
        return int(status or 0), bytes(raw or b""), headers_out or {}

    def _synthesize_chunk_doubao(self, chunk, tone, key):
        """豆包 Seed-TTS 3.0：HTTP 单向流式 JSONL 事件 → 拼接音频字节。"""
        url = _doubao_v3_url(self.base_url, self.voice)
        out_fmt, actual_fmt = _doubao_output_format(self.fmt)
        payload = {
            "text": chunk,
            "model_id": self.model or DOUBAO_V3_DEFAULT_MODEL,
            "language_code": "auto",
            "output_format": out_fmt,
            "enable_inline_tag": False,
        }
        hint = self.tone_hint(tone) if self.tone_enabled else ""
        use_hint = bool(hint and self._tone_field_supported)
        if use_hint:
            payload["voice_settings"] = {"instructions": [hint]}
        headers = {
            "Content-Type": "application/json",
            "X-Api-Key": key,
        }
        status, raw, resp_headers = self._post_json(
            url, headers, payload, self.timeout, "TTS")
        if status in (400, 422) and use_hint:
            self._tone_field_supported = False
            self._log.info(
                "[voice] 豆包 Seed-TTS 3.0 不接受语气 instructions（HTTP %s），"
                "改为不带该字段重试；语气标签效果以实际模型为准", status)
            payload.pop("voice_settings", None)
            status, raw, resp_headers = self._post_json(
                url, headers, payload, self.timeout, "TTS")
        if status != 200:
            raise VoiceError(_doubao_error_text(status, raw, key))
        if len(raw) > AUDIO_MAX_BYTES:
            raise VoiceError(
                f"TTS 返回音频过大（超过 {AUDIO_MAX_BYTES // (1024 * 1024)} MB）")
        parts = []
        total = 0
        err_obj = None
        for line in raw.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:                      # noqa: BLE001
                continue
            if not isinstance(ev, dict):
                continue
            typ = ev.get("event")
            if typ == "audio":
                b64 = ev.get("audio")
                if isinstance(b64, str) and b64:
                    try:
                        piece = base64.b64decode(b64)
                    except Exception:              # noqa: BLE001
                        raise VoiceError("TTS 返回的音频分片无法解码")
                    parts.append(piece)
                    total += len(piece)
                    if total > AUDIO_MAX_BYTES:
                        raise VoiceError(
                            "TTS 返回音频过大（超过 "
                            f"{AUDIO_MAX_BYTES // (1024 * 1024)} MB）")
            elif typ == "error":
                err_obj = ev.get("error") if isinstance(ev.get("error"), dict) else ev
                break
        if err_obj is not None:
            body = json.dumps({"event": "error", "error": err_obj},
                              ensure_ascii=False).encode("utf-8")
            raise VoiceError(_doubao_error_text(200, body, key))
        if not parts:
            text = raw.decode("utf-8", "replace").strip()
            if text.startswith("{"):
                raise VoiceError(_doubao_error_text(200, raw, key))
            raise VoiceError("TTS 返回了空音频")
        data = b"".join(parts)
        mime, ext = detect_audio_mime(
            data, "", "ogg" if actual_fmt == "ogg_opus" else "mp3")
        if not mime or not ext:
            if actual_fmt == "ogg_opus":
                mime, ext = "audio/ogg", ".ogg"
            else:
                mime, ext = "audio/mpeg", ".mp3"
        return data, mime, ext

    def _synthesize_chunk(self, chunk, tone, key):
        if self.provider == "doubao_v3":
            return self._synthesize_chunk_doubao(chunk, tone, key)
        url = _speech_url(self.base_url)
        payload = {
            "model": self.model,
            "input": chunk,
            "voice": self.voice,
            "response_format": self.fmt,
        }
        hint = self.tone_hint(tone) if self.tone_enabled else ""
        use_hint = bool(hint and self._tone_field_supported)
        if use_hint:
            # 客观地把语气提示交给 TTS；不按模型名分支。服务商若不认该字段
            # （HTTP 400/422），下面自动去掉重试并记住，不影响正常朗读。
            payload["instructions"] = hint
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        }
        status, raw, resp_headers = self._post_json(
            url, headers, payload, self.timeout, "TTS")
        if status in (400, 422) and use_hint:
            self._tone_field_supported = False
            self._log.info(
                "[voice] TTS 服务不接受语气提示字段（HTTP %s），改为不带该字段重试；"
                "语气标签效果以实际模型为准", status)
            payload.pop("instructions", None)
            status, raw, resp_headers = self._post_json(
                url, headers, payload, self.timeout, "TTS")
        text = raw.decode("utf-8", "replace")
        if status != 200:
            raise VoiceError(_redact(
                _describe_http(status, text, "TTS"), key))
        if len(raw) > AUDIO_MAX_BYTES:
            raise VoiceError(
                f"TTS 返回音频过大（超过 {AUDIO_MAX_BYTES // (1024 * 1024)} MB）")
        ctype = str(_header(resp_headers, "content-type") or "")
        # 有些服务商用 200 + JSON 错误体返回失败
        if "json" in ctype.lower() or raw[:1] in (b"{", b"["):
            msg = text
            try:
                data = json.loads(text)
                if isinstance(data, dict):
                    err = data.get("error") or data.get("message") or data
                    if isinstance(err, dict):
                        err = err.get("message") or err.get("code") or err
                    msg = str(err)
            except Exception:                      # noqa: BLE001
                pass
            raise VoiceError(_redact(
                f"TTS 返回错误：{_clip(msg, 300)}", key))
        if not raw:
            raise VoiceError("TTS 返回了空音频")
        mime, ext = detect_audio_mime(raw, ctype, self.fmt)
        if not mime or not ext:
            raise VoiceError("TTS 返回的内容不是可识别的音频格式")
        return raw, mime, ext

    # —— 合成入口 ——

    def synthesize(self, text, tone=""):
        """合成一条回复的语音（长文本自动切段）。返回 segments 列表与元数据。"""
        if not isinstance(text, str) or not text.strip():
            raise VoiceError("没有可朗读的文字")
        info = analyze_text(text, self.max_chars)
        clean = info["clean"]
        if not info["readable"]:
            raise VoiceError("这条回复没有可朗读的文字内容（可能是纯代码或表格）")
        if len(clean) > MAX_SPEAK_CHARS:
            raise VoiceError(
                f"这条回复过长（{len(clean)} 字，超过 {MAX_SPEAK_CHARS} 字上限），暂不朗读")
        key = self._resolve_key()
        if not key:
            raise VoiceError(
                "语音合成缺少 API Key：请在 Web 配置「语音气泡 → TTS API Key」"
                f"填写（或设置环境变量 `{self.api_key_env}`）")
        if self.provider == "doubao_v3":
            if not self.base_url:
                raise VoiceError("语音合成缺少 API 地址：请配置 `CC_VOICE_TTS_BASE_URL`"
                                 f"（豆包 Seed-TTS 3.0 参考：{DOUBAO_V3_DEFAULT_BASE_URL}）")
            if not resolve_doubao_voice(self.voice):
                raise VoiceError(
                    "豆包 Seed-TTS 3.0 需要填写音色名称或 voice_id"
                    "（例如 Jamie 3.0 或 multi_male_jamie_v3_uranus_bigtts）")
        elif not _speech_url(self.base_url):
            raise VoiceError("语音合成缺少 API 地址：请配置 `CC_VOICE_TTS_BASE_URL`"
                             "（留空会沿用主力大模型 API 地址）")
        if not self.model:
            raise VoiceError("TTS 模型名称未配置")

        used_tone = normalize_tone(tone) if self.tone_enabled else ""
        chunks = split_for_tts(clean, MAX_TTS_INPUT_CHARS)
        if not chunks:
            raise VoiceError("没有可朗读的文字")
        t0 = time.time()
        segments = []
        total_bytes = 0
        total_duration = 0.0
        duration_known = True
        for chunk in chunks:
            data, mime, ext = self._synthesize_chunk(chunk, used_tone, key)
            total_bytes += len(data)
            dur = estimate_duration(data, mime)
            if dur is None:
                duration_known = False
            else:
                total_duration += dur
            segments.append({"data": data, "mime": mime, "ext": ext})
        ms = int((time.time() - t0) * 1000)
        self._log.info(
            "[voice] 合成成功 provider=%s model=%s voice=%s tone=%s chunks=%d "
            "chars=%d bytes=%d ms=%d",
            self.provider, self.model, self.voice, used_tone or "-",
            len(chunks), len(clean), total_bytes, ms)
        return {
            "ok": True,
            "segments": segments,
            "mime": segments[0]["mime"],
            "ext": segments[0]["ext"],
            "chars": len(clean),
            "chunks": len(chunks),
            "duration": round(total_duration, 2) if duration_known and total_duration > 0 else None,
            "tone": used_tone,
            "provider": self.provider,
            "model": self.model,
            "voice": self.voice,
            "sig": self.cache_signature(clean, used_tone),
        }


# —— 配置工厂（edge_app 装配时调用）——

def voice_service_from_env(get, get_int=None, get_bool=None, env=None,
                           root=None, fallback_cloud=None, post_fn=None):
    """按 `.env` 构建 VoiceService；默认关闭，`CC_VOICE=1` 才启用。

    配置项：
        CC_VOICE=0                 设 1 启用（默认关闭）
        CC_VOICE_PLAY_MODE=single  single / chat / all
        CC_VOICE_MAX_CHARS=80      「闲聊」字数阈值（仅 chat 模式，1~600）
        CC_VOICE_TONE=0            语气标签二级开关（仅 CC_VOICE=1 时生效）
        CC_VOICE_TTS_BASE_URL=     OpenAI 兼容 TTS 地址（留空沿用主力大模型地址）；
                                   豆包 Seed-TTS 3.0 填
                                   https://voice.cn-beijing.volces.com/api/v3/
                                   text-to-speech/{voice_id}/streaming
        CC_VOICE_TTS_API_KEY=      TTS 独立 Key（同厂商可填同一个）
        CC_VOICE_TTS_API_KEY_ENV=  高级项：Key 环境变量名（留空用 CC_VOICE_TTS_API_KEY）
        CC_VOICE_TTS_MODEL=glm-tts 参考示例：智谱 GLM-TTS / doubao-seed-tts-3.0
        CC_VOICE_TTS_VOICE=chuichui 音色名或豆包 3.0 voice_id
        CC_VOICE_TTS_FORMAT=wav    wav / mp3 / ogg / opus / aac / m4a / flac
                                   （豆包 3.0 仅支持 mp3 / ogg_opus，其它自动用 mp3）
        CC_VOICE_TTS_TIMEOUT=30    单次合成超时秒数
    """
    enabled = False
    if get_bool is not None:
        try:
            enabled = bool(get_bool("CC_VOICE", False))
        except Exception:                          # noqa: BLE001
            enabled = False
    else:
        raw = str((get("CC_VOICE", "") if get else "") or "").strip().lower()
        enabled = raw in _TRUTHY
    if not enabled:
        log.info("[voice] 语音气泡未启用（CC_VOICE=0）")
        return None

    def _gi(name, default):
        if get_int is not None:
            try:
                v = get_int(name, default)
                return int(v) if v is not None else default
            except (TypeError, ValueError):
                return default
        try:
            return int((get(name, default) if get else default))
        except (TypeError, ValueError):
            return default

    def _gb(name, default=False):
        if get_bool is not None:
            try:
                return bool(get_bool(name, default))
            except Exception:                      # noqa: BLE001
                return default
        raw = str((get(name, default) if get else default) or "").strip().lower()
        return raw in _TRUTHY

    mode = str((get("CC_VOICE_PLAY_MODE", "") or "")).strip().lower()
    if mode not in PLAY_MODES:
        if mode:
            log.warning("[voice] CC_VOICE_PLAY_MODE 不合法（%s）⇒ single", mode)
        mode = DEFAULT_PLAY_MODE
    max_chars = _clamp_int(_gi("CC_VOICE_MAX_CHARS", DEFAULT_MAX_CHARS),
                           MIN_MAX_CHARS, MAX_MAX_CHARS, DEFAULT_MAX_CHARS)
    timeout = _clamp_int(_gi("CC_VOICE_TTS_TIMEOUT", DEFAULT_TIMEOUT),
                         MIN_TIMEOUT, MAX_TIMEOUT, DEFAULT_TIMEOUT)

    fb = fallback_cloud
    fb_base = str(getattr(fb, "base_url", "") or "").strip() if fb else ""
    explicit_base = (get("CC_VOICE_TTS_BASE_URL", "") or "").strip()
    base_url = (explicit_base
                or (get("CC_CLOUD_BASE_URL", "") or "").strip() or fb_base)
    model = ((get("CC_VOICE_TTS_MODEL", "") or "").strip() or DEFAULT_MODEL)
    if _is_doubao_seed_tts3_model(model):
        # Seed-TTS 3.0 用独立语音域名，不是 Ark / OpenAI 兼容地址：
        # 未填 TTS 地址或误沿用 Ark 地址时自动落到官方 streaming 模板。
        low_base = base_url.lower()
        if (not explicit_base or not base_url
                or "ark.cn-beijing.volces.com" in low_base):
            base_url = DOUBAO_V3_DEFAULT_BASE_URL
    voice = ((get("CC_VOICE_TTS_VOICE", "") or "").strip() or DEFAULT_VOICE)
    fmt = ((get("CC_VOICE_TTS_FORMAT", "") or "").strip().lower()
           or DEFAULT_FORMAT)
    if fmt not in _SUPPORTED_FORMATS:
        log.warning("[voice] CC_VOICE_TTS_FORMAT 不合法（%s）⇒ wav", fmt)
        fmt = DEFAULT_FORMAT
    api_key_env = ((get("CC_VOICE_TTS_API_KEY_ENV", "") or "").strip()
                   or DEFAULT_API_KEY_ENV)
    tone_enabled = _gb("CC_VOICE_TONE", False)

    svc = VoiceService(
        mode=mode, max_chars=max_chars, tone_enabled=tone_enabled,
        base_url=base_url, env=env, api_key_env=api_key_env,
        model=model, voice=voice, fmt=fmt, timeout=timeout,
        post_fn=post_fn)
    log.info("[voice] 语音气泡已启用：协议 %s · 模式 %s · 闲聊≤%d字 · 模型 %s"
             " · 音色 %s · 语气标签 %s",
             svc.provider, svc.mode, svc.max_chars, svc.model, svc.voice,
             "开" if svc.tone_enabled else "关")
    return svc
