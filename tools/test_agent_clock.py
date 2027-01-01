# -*- coding: utf-8 -*-
"""时钟感知 / 安卓闹钟计时器离线单测（不联网、不启动真实模型/设备）。

覆盖：
  1. 分钟级时间上下文格式、不写历史、不放进 system 提示
  2. 安卓时区元数据 / 缺失时降级
  3. get_current_time：秒级、跨时区、按需联网校准（mock）
  4. set_alarm / set_timer / cancel_alarm 参数、重复规则、一次性日期边界、
     计时器上限、比特闹钟台账与取消打开时钟界面
  5. AndroidHostBridge 文件协议（mock 安卓回执 / 超时）
  6. 显式意图闸门：设置/关闭请求 / 能力询问 / 否定
  7. EdgeAgentRunner 工具装配（Windows 无闹钟、Android 有闹钟）与静态硬规则

用法： python -X utf8 tools/test_agent_clock.py
"""

import datetime as dt
import json
import os
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "app"))

from core import agent_clock as ac  # noqa: E402
from core.agent_clock import (  # noqa: E402
    AndroidHostBridge, ClockService, ClockSnapshot, HostClock,
    clock_action_intent, clock_cancel_intent, clock_cancel_requested,
    clock_schedule_requested,
)
from core.agent_runner import EdgeAgentRunner  # noqa: E402
from core.harness_edge import build_hard_rules  # noqa: E402
from core.harness_ollama import OllamaRunner  # noqa: E402
from core.harness_openai import OpenAiRunner  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class FakeBridge:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or {"ok": True, "status": "set",
                                 "effective_mode": "alarm"}

    def request(self, action, params):
        self.calls.append({"action": action, "params": dict(params)})
        out = dict(self.result)
        out.setdefault("effective_mode", "alarm" if action == "set_alarm" else "timer")
        return out


def fixed_snapshot(year=2026, month=12, day=30, hour=21, minute=0,
                   tz_name="Asia/Shanghai"):
    try:
        tz = ac.ZoneInfo(tz_name)
    except Exception:                              # noqa: BLE001
        tz = dt.timezone(dt.timedelta(hours=8))
    local = dt.datetime(year, month, day, hour, minute, 0, tzinfo=tz)
    off = int(local.utcoffset().total_seconds())
    return ClockSnapshot(
        epoch=local.timestamp(), local_dt=local, timezone_label=tz_name,
        utc_offset_seconds=off, tz_known=True, host="android", source="device")


def make_android_service(bridge=None, snapshot=None):
    d = tempfile.mkdtemp(prefix="clock-test-")
    envp = os.path.join(d, "android_env.json")
    with open(envp, "w", encoding="utf-8") as f:
        json.dump({"tz_id": "Asia/Shanghai", "utc_offset_sec": 28800}, f)
    svc = ClockService(host="android", android_env_file=envp,
                       actions_dir=os.path.join(d, "actions"),
                       ledger_file=os.path.join(d, "clock_ledger.json"),
                       action_timeout=0.3)
    if bridge is not None:
        svc.android_bridge = bridge
    if snapshot is not None:
        svc.host_clock.snapshot = lambda: snapshot
    return svc


def main():
    print("== 1. 时间上下文格式 / 安卓时区元数据 ==")
    with tempfile.TemporaryDirectory() as d:
        envp = os.path.join(d, "android_env.json")
        with open(envp, "w", encoding="utf-8") as f:
            json.dump({"tz_id": "Asia/Shanghai", "utc_offset_sec": 28800}, f)
        hc = HostClock(android=True, android_env_file=envp)
        txt = hc.context_text()
        _wd = "星期" + "一二三四五六日"[
            dt.datetime.now(ac.ZoneInfo("Asia/Shanghai")).weekday()]
        check("分钟级、日期、星期、时区", all(
            x in txt for x in ("环境信息", _wd, "Asia/Shanghai",
                               "UTC+08:00", "设备本机时钟")))
        import re as _re
        check("不含秒（无 HH:MM:SS）", _re.search(r"\d{2}:\d{2}:\d{2}", txt) is None)
        snap = hc.snapshot()
        check("安卓 snapshot 用手机时区", snap.tz_known
              and snap.utc_offset_seconds == 28800)
    with tempfile.TemporaryDirectory() as d:
        hc = HostClock(android=True,
                       android_env_file=os.path.join(d, "missing.json"))
        snap = hc.snapshot()
        txt = hc.context_text()
        check("缺少安卓时区元数据 ⇒ 明确标未知，不冒充本地时间",
              (not snap.tz_known) and "时区未知" in txt and "UTC" in txt)

    print("\n== 2. get_current_time ==")
    with tempfile.TemporaryDirectory() as d:
        envp = os.path.join(d, "android_env.json")
        with open(envp, "w", encoding="utf-8") as f:
            json.dump({"tz_id": "Asia/Shanghai", "utc_offset_sec": 28800}, f)
        svc = ClockService(host="android", android_env_file=envp)
        svc.host_clock.snapshot = lambda: fixed_snapshot()
        res = svc.run_tool("get_current_time", {})
        check("秒级本地时间", res.get("ok") and res.get("time") == "21:00:00"
              and res.get("weekday") == "星期三")
        ny = svc.run_tool("get_current_time", {"timezone": "America/New_York"})
        check("跨时区换算（夏令时/冬令时由 zoneinfo 负责）",
              ny.get("ok") and ny.get("time") == "08:00:00"
              and ny.get("utc_offset") == "-05:00", str(ny.get("time")))
        bad = svc.run_tool("get_current_time", {"timezone": "Not/AZone"})
        check("非法时区报错", not bad.get("ok") and "未知时区" in bad.get("error", ""))
        svc.host_clock._network_sntp = lambda timeout: (1798638840.0, "")
        svc.host_clock._network_http = lambda timeout: (1798638840.0, "")
        nr = svc.run_tool("get_current_time", {"network": True})
        check("按需联网校准返回 network 字段", nr.get("ok")
              and nr.get("network", {}).get("ok")
              and nr.get("network", {}).get("source") == "ntp")
        svc.host_clock._network_sntp = lambda timeout: (None, "udp blocked")
        svc.host_clock._network_http = lambda timeout: (None, "http blocked")
        nf = svc.run_tool("get_current_time", {"network": True})
        check("联网失败仍返回本机时间，并标失败原因",
              nf.get("ok") and not nf.get("network", {}).get("ok")
              and "blocked" in nf.get("network", {}).get("error", ""))

    print("\n== 3. set_alarm / set_timer ==")
    fb = FakeBridge()
    svc = make_android_service(fb, fixed_snapshot(2026, 12, 30, 21, 0))
    r = svc.run_tool("set_alarm", {"hour": 7, "minute": 0})
    call = fb.calls[-1] if fb.calls else {}
    check("下一次响：once / 无 days", r.get("ok") and r.get("status") == "set"
          and call.get("action") == "set_alarm"
          and call["params"].get("days") == []
          and call["params"].get("skip_ui") is True)
    svc.run_tool("set_alarm", {"hour": 7, "minute": 0, "repeat": "daily"})
    check("每天：7 天", fb.calls[-1]["params"]["days"] == list(ac._DAY_KEYS))
    svc.run_tool("set_alarm", {"hour": 7, "minute": 0, "repeat": "weekdays"})
    check("工作日：周一到周五", fb.calls[-1]["params"]["days"] == list(ac._WEEKDAYS))
    svc.run_tool("set_alarm", {"hour": 7, "minute": 0, "repeat": "days",
                               "days": ["mon", "wed", "mon"]})
    check("指定星期去重保序", fb.calls[-1]["params"]["days"] == ["mon", "wed"])
    r = svc.run_tool("set_alarm", {"hour": 24, "minute": 0})
    check("小时越界报错", not r.get("ok"))
    r = svc.run_tool("set_alarm", {"hour": 7, "minute": 0, "repeat": "days",
                                   "days": ["mon", "monday"]})
    check("非法星期报错", not r.get("ok"))
    r = svc.run_tool("set_alarm", {"hour": 7, "minute": 0, "repeat": "once",
                                   "date": "2026-12-31"})
    check("明天 7 点（现在 21:00）正好是下一次响 ⇒ 系统闹钟",
          r.get("ok") and fb.calls[-1]["action"] == "set_alarm")
    svc2 = make_android_service(FakeBridge(), fixed_snapshot(2026, 12, 30, 6, 0))
    r = svc2.run_tool("set_alarm", {"hour": 7, "minute": 0, "repeat": "once",
                                    "date": "2026-12-31"})
    check("现在 6:00 要求明天 7:00：超过 24h 计时器上限 ⇒ 明确拒绝，不误设今天",
          (not r.get("ok")) and r.get("error_code") == "one_off_date_unsupported")
    old_max = ac.MAX_TIMER_SECONDS
    ac.MAX_TIMER_SECONDS = 26 * 3600
    fb3 = FakeBridge()
    svc3 = make_android_service(fb3, fixed_snapshot(2026, 12, 30, 6, 0))
    r = svc3.run_tool("set_alarm", {"hour": 7, "minute": 0, "repeat": "once",
                                    "date": "2026-12-31"})
    check("日期边界在计时器上限内 ⇒ 自动改用计时器并标明",
          r.get("ok") and r.get("effective_mode") == "timer"
          and fb3.calls[-1]["action"] == "set_timer"
          and fb3.calls[-1]["params"]["seconds"] == 25 * 3600)
    ac.MAX_TIMER_SECONDS = old_max
    r = svc.run_tool("set_alarm", {"hour": 7, "minute": 0, "repeat": "daily",
                                   "date": "2026-12-31"})
    check("重复闹钟不接受 date", not r.get("ok"))
    fb.calls.clear()
    r = svc.run_tool("set_timer", {"duration_minutes": 1.5, "label": "茶"})
    check("计时器 1.5 分钟 = 90 秒",
          r.get("ok") and fb.calls[-1]["params"]["seconds"] == 90
          and fb.calls[-1]["params"]["label"] == "茶")
    r = svc.run_tool("set_timer", {"duration_minutes": 1500})
    check("计时器超上限明确拒绝", not r.get("ok")
          and r.get("error_code") == "timer_too_long")

    print("\n== 3b. cancel_alarm：统一打开时钟界面，由用户手动关闭 ==")
    fb_c = FakeBridge({
        "ok": True, "status": "needs_user_action", "ui_opened": True,
        "verified": False, "closed": False, "deleted": False,
        "message": "已请求打开系统时钟的闹钟界面，请手动关闭闹钟",
    })
    svc_c = make_android_service(fb_c, fixed_snapshot(2026, 12, 30, 21, 0))
    r = svc_c.run_tool("cancel_alarm", {})
    check("无台账也打开时钟界面（不拦截手动闹钟）",
          r.get("ok") and r.get("status") == "needs_user_action"
          and r.get("ui_opened") is True and r.get("closed") is False
          and r.get("deleted") is False
          and "手动关闭" in r.get("message", "")
          and fb_c.calls[-1]["action"] == "cancel_alarm"
          and fb_c.calls[-1]["params"] == {})
    check("无台账时不带 managed_alarm", "managed_alarm" not in r)

    fb_c.result = {"ok": True, "status": "set", "verified": True,
                   "trigger_ms": 1798645200000}
    svc_c.run_tool("set_alarm", {"hour": 23, "minute": 40,
                                 "repeat": "days", "days": ["fri"],
                                 "label": "周五提醒"})
    check("set_alarm 成功写入比特台账", len(svc_c._ledger_load()) == 1)
    fb_c.result = {
        "ok": True, "status": "needs_user_action", "ui_opened": True,
        "verified": False, "closed": False, "deleted": False,
    }
    r = svc_c.run_tool("cancel_alarm", {"hour": 23, "minute": 40})
    call = fb_c.calls[-1]
    check("按小时/分钟匹配台账并打开界面",
          call.get("action") == "cancel_alarm" and call["params"] == {}
          and r.get("managed_alarm", {}).get("hour") == 23
          and r.get("managed_alarm", {}).get("minute") == 40
          and r.get("managed_alarm", {}).get("label") == "周五提醒"
          and "23:40" in r.get("message", "")
          and "周五提醒" in r.get("message", ""))
    check("关闭请求不声称已关闭，台账保留",
          r.get("status") == "needs_user_action"
          and r.get("closed") is False and r.get("deleted") is False
          and len(svc_c._ledger_load()) == 1)
    r = svc_c.run_tool("cancel_alarm", {"hour": 7, "minute": 0})
    check("匹配不到台账时仍打开界面、不附 managed_alarm",
          r.get("ok") and r.get("status") == "needs_user_action"
          and "managed_alarm" not in r
          and "7:00" not in r.get("message", ""))
    check("hour/minute 必须成对",
          not svc_c.run_tool("cancel_alarm", {"hour": 7}).get("ok"))
    check("label 必须是字符串",
          not svc_c.run_tool("cancel_alarm", {"label": 123}).get("ok"))
    fb_c.result = {"ok": False, "status": "unsupported",
                   "error": "系统没有可处理打开闹钟界面的时钟应用"}
    r = svc_c.run_tool("cancel_alarm", {})
    check("打开界面失败如实返回",
          (not r.get("ok")) and r.get("status") == "unsupported"
          and r.get("deleted") is False and r.get("closed") is False)

    print("\n== 3c. set_alarm：核对不到也不二次打开时钟界面 ==")
    fb_u = FakeBridge({
        "ok": True, "status": "set", "verified": False,
        "verification": "intent_accepted_unverified",
        "effective_mode": "alarm", "trigger_ms": 1798645200000,
    })
    svc_u = make_android_service(fb_u, fixed_snapshot(2026, 12, 30, 21, 0))
    r = svc_u.run_tool("set_alarm", {"hour": 7, "minute": 30})
    check("未独立核对仍按 set 回执（不跳转时钟界面）",
          r.get("ok") and r.get("status") == "set"
          and r.get("verified") is False
          and r.get("verification") == "intent_accepted_unverified"
          and len(fb_u.calls) == 1
          and fb_u.calls[-1]["action"] == "set_alarm")
    check("未独立核对的 set 也写入比特台账", len(svc_u._ledger_load()) == 1)
    check("set_alarm 工具说明写明正常设置不跳转时钟界面",
          "不会跳转到时钟界面" in ac.SET_ALARM_TOOL["function"]["description"])
    _hr_u = build_hard_rules(False, False, False, False,
                             clock_enabled=True, alarm_enabled=True)
    check("硬规则写明正常设置不跳转、仅取消打开界面",
          "正常设置闹钟不会跳转到时钟界面" in _hr_u
          and "只有取消/关闭才打开时钟界面" in _hr_u)
    print("\n== 4. AndroidHostBridge 文件协议 ==")
    with tempfile.TemporaryDirectory() as d:
        bridge = AndroidHostBridge(base_dir=d, timeout=1.5)

        def fake_android():
            inbox = os.path.join(d, "inbox")
            done = os.path.join(d, "done")
            os.makedirs(inbox, exist_ok=True)
            os.makedirs(done, exist_ok=True)
            deadline = time.time() + 2
            while time.time() < deadline:
                for name in os.listdir(inbox):
                    if not name.endswith(".json"):
                        continue
                    p = os.path.join(inbox, name)
                    with open(p, encoding="utf-8") as f:
                        req = json.load(f)
                    os.remove(p)
                    with open(os.path.join(done, name), "w",
                              encoding="utf-8") as f:
                        json.dump({"ok": True, "status": "set",
                                   "id": req["id"],
                                   "action": req["action"]}, f)
                    return
                time.sleep(0.05)
        t = threading.Thread(target=fake_android, daemon=True)
        t.start()
        res = bridge.request("set_alarm", {"hour": 7})
        check("写请求并读回执", res.get("ok") and res.get("status") == "set"
              and res.get("action") == "set_alarm")
        t.join(timeout=1)
    with tempfile.TemporaryDirectory() as d:
        bridge = AndroidHostBridge(base_dir=d, timeout=0.2)
        res = bridge.request("set_timer", {"seconds": 10})
        check("无回执 ⇒ timeout，不报成功", not res.get("ok")
              and res.get("status") == "timeout")

    print("\n== 5. 显式意图闸门 ==")
    positives = ["定个7点闹钟", "帮我设个7点闹钟", "明天早上7点叫我",
                 "明天7点叫我好吗？", "30分钟后提醒我", "设个计时器",
                 "能帮我设个闹钟吗"]
    negatives = ["你能设闹钟吗", "你能定闹钟吗", "设闹钟怎么弄", "不要设闹钟",
                 "取消闹钟", "闹钟是什么", "30分钟后提醒我该怎么设置"]
    for s in positives:
        check(f"正向：{s}", clock_schedule_requested(s))
    for s in negatives:
        check(f"反向：{s}", not clock_schedule_requested(s))
    check("按工具类型区分：设个计时器不是闹钟",
          clock_action_intent("设个计时器", "timer")
          and not clock_action_intent("设个计时器", "alarm"))
    cancel_pos = ["取消闹钟", "帮我关掉刚才的闹钟", "把7点的闹钟删了",
                  "关闭所有闹钟", "确认关闭所有闹钟", "能帮我取消闹钟吗"]
    cancel_neg = ["你能取消闹钟吗", "怎么取消闹钟", "能关闹钟吗", "不要关闹钟",
                  "先别关闹钟", "闹钟是什么", "确认关闭"]
    for s in cancel_pos:
        check(f"关闭正向：{s}", clock_cancel_requested(s))
    for s in cancel_neg:
        check(f"关闭反向：{s}", not clock_cancel_requested(s))
    check("关闭不再区分全量/单个（仅打开界面）",
          clock_cancel_intent("帮我关掉刚才的闹钟", "all")
          and clock_cancel_intent("关闭所有闹钟", "all")
          and clock_cancel_intent("确认关闭所有闹钟", "all"))
    check("关闭请求不触发设置重试",
          not clock_schedule_requested("取消闹钟")
          and not clock_schedule_requested("关闭所有闹钟"))
    check("取消结合上下文放宽：只说「帮我关闭吧」但上文谈过闹钟 ⇒ 放行",
          clock_cancel_requested(
              "非常好，你现在来帮我关闭吧",
              context_text="用户：帮我设一个早上8点的闹钟；助手：已交给系统时钟")
          and clock_cancel_intent(
              "关掉吧", context_text="闹钟工具 set_alarm {'hour': 8}"))
    check("取消结合上下文放宽：没有闹钟上下文/否定/能力询问仍拦截",
          not clock_cancel_requested("帮我关闭吧")
          and not clock_cancel_requested("帮我关闭吧", context_text="今天天气不错")
          and not clock_cancel_requested("不要关闹钟",
                                         context_text="刚才设了闹钟")
          and not clock_cancel_requested("怎么关闭闹钟",
                                         context_text="刚才设了闹钟"))

    print("\n== 6. EdgeAgentRunner 装配 / 提示词 / 注入位置 ==")
    win_svc = ClockService(host="windows")
    win_svc.host_clock.snapshot = lambda: fixed_snapshot()
    and_svc = make_android_service(FakeBridge(), fixed_snapshot())
    w = EdgeAgentRunner(manager=None, clock_service=win_svc, device_enabled=False)
    a = EdgeAgentRunner(manager=None, clock_service=and_svc, device_enabled=False)
    check("Windows 工具只有 get_current_time",
          w.enabled_tool_names() == ["get_current_time"],
          str(w.enabled_tool_names()))
    check("Android 工具含 set_alarm / set_timer / cancel_alarm",
          "set_alarm" in a.enabled_tool_names()
          and "set_timer" in a.enabled_tool_names()
          and "cancel_alarm" in a.enabled_tool_names())
    hr_win = build_hard_rules(False, False, False, False,
                              clock_enabled=True, alarm_enabled=False)
    hr_and = build_hard_rules(False, False, False, False,
                              clock_enabled=True, alarm_enabled=True)
    check("Windows 提示词不提闹钟", "set_alarm" not in hr_win
          and "get_current_time" in hr_win)
    check("Android 提示词含闹钟规则", "set_alarm" in hr_and
          and "cancel_alarm" in hr_and)
    check("硬规则静态（无当前时间）", "星期三" not in hr_and
          and hr_and == build_hard_rules(False, False, False, False,
                                         clock_enabled=True, alarm_enabled=True))

    clock_text = win_svc.context_text()
    hist = [{"role": "user", "content": "现在几点"}]
    hist_before = json.dumps(hist, ensure_ascii=False)
    for cls, kw in ((OllamaRunner, {"model": "m", "base_url": "http://x"}),
                    (OpenAiRunner, {"model": "m", "base_url": "https://x/v1",
                                    "api_key": "k"})):
        r = cls(clock_fn=win_svc.run_tool, clock_context_fn=win_svc.context_text,
                hard_rules=hr_win, **kw)
        msgs = r._build_messages(hist)
        last_user = [m for m in msgs if m.get("role") == "user"][-1]["content"]
        check(f"{cls.__name__}: 时间块只贴在最后一条 user 副本尾部",
              clock_text in last_user and "现在几点" in last_user
              and json.dumps(hist, ensure_ascii=False) == hist_before)
        sysmsg = msgs[0]["content"]
        check(f"{cls.__name__}: 系统提示不含动态时间",
              "星期三" not in sysmsg and "当前时间（分钟级" in sysmsg)
        msgs2 = r._build_messages(hist)
        check(f"{cls.__name__}: 重试/重复构建不重复追加",
              msgs2[-1]["content"].count("环境信息·当前时间") == 1)

    # EdgeAgentRunner._build_inner 真正装配出的工具集（Windows 无闹钟）
    profile = SimpleNamespace(
        id="cloud", harness="openai", model="m",
        base_url="https://api.example.com/v1", num_ctx=8192,
        num_predict=512, summary=False, api_key_env="CC_TEST_CLOCK_KEY")
    inner = w._build_inner(profile)
    inner_names = [((t.get("function") or {}).get("name"))
                   for t in inner.tools]
    check("_build_inner：Windows 只加 get_current_time，不加闹钟",
          "get_current_time" in inner_names and "set_alarm" not in inner_names,
          str(inner_names))
    inner_a = a._build_inner(profile)
    inner_a_names = [((t.get("function") or {}).get("name"))
                     for t in inner_a.tools]
    check("_build_inner：Android 加 set_alarm / set_timer / cancel_alarm",
          "set_alarm" in inner_a_names and "set_timer" in inner_a_names
          and "cancel_alarm" in inner_a_names)
    check("_build_inner：Windows 不加 cancel_alarm",
          "cancel_alarm" not in inner_names)

    # 工具调用闸门：能力询问不得执行；明确请求才放行
    class FakeChatRunner(OllamaRunner):
        def __init__(self, *a, **kw):
            self.call_name = kw.pop("call_name", "set_alarm")
            self.call_args = kw.pop("call_args", {"hour": 7, "minute": 0})
            super().__init__(*a, **kw)
            self._n = 0
            self.tool_calls = []

        def _chat(self, messages):
            self._n += 1
            if self._n == 1:
                return {"role": "assistant", "content": "",
                        "tool_calls": [{"function": {
                            "name": self.call_name,
                            "arguments": dict(self.call_args)}}]}, "", False, False, {}
            return {"role": "assistant", "content": "好的"}, "", False, False, {}

    called = []
    def fake_clock(name, args):
        called.append((name, args))
        if name == "cancel_alarm":
            return {"ok": True, "status": "needs_user_action", "ui_opened": True,
                    "verified": False, "closed": False, "deleted": False}
        return {"ok": True, "status": "set", "verified": True}

    fr = FakeChatRunner(model="m", base_url="http://x",
                        tools=[ac.SET_ALARM_TOOL], hard_rules=hr_and,
                        clock_fn=fake_clock, clock_context_fn=win_svc.context_text)
    fr.run("你能设闹钟吗？", "sid-gate-1", "cwd")
    check("能力询问：模型即使调用 set_alarm 也被代码闸门拦下",
          not called)
    fr2 = FakeChatRunner(model="m", base_url="http://x",
                         tools=[ac.SET_ALARM_TOOL], hard_rules=hr_and,
                         clock_fn=fake_clock, clock_context_fn=win_svc.context_text)
    fr2.run("定个7点闹钟", "sid-gate-2", "cwd")
    check("明确请求：set_alarm 放行", len(called) == 1)

    called.clear()
    fr3 = FakeChatRunner(model="m", base_url="http://x",
                         tools=[ac.CANCEL_ALARM_TOOL], hard_rules=hr_and,
                         call_name="cancel_alarm", call_args={},
                         clock_fn=fake_clock, clock_context_fn=win_svc.context_text)
    fr3.run("把刚才的闹钟关了", "sid-gate-3", "cwd")
    check("取消请求：明确请求放行 cancel_alarm",
          len(called) == 1 and called[0][0] == "cancel_alarm")
    called.clear()
    fr4 = FakeChatRunner(model="m", base_url="http://x",
                         tools=[ac.CANCEL_ALARM_TOOL], hard_rules=hr_and,
                         call_name="cancel_alarm", call_args={},
                         clock_fn=fake_clock, clock_context_fn=win_svc.context_text)
    fr4.run("你能取消闹钟吗", "sid-gate-4", "cwd")
    check("取消能力询问：模型即使调用 cancel_alarm 也被代码闸门拦下",
          not called)
    called.clear()
    fr5 = FakeChatRunner(model="m", base_url="http://x",
                         tools=[ac.CANCEL_ALARM_TOOL], hard_rules=hr_and,
                         call_name="cancel_alarm", call_args={},
                         clock_fn=fake_clock, clock_context_fn=win_svc.context_text)
    fr5.run("关闭所有闹钟", "sid-gate-5", "cwd")
    check("明确“关闭所有闹钟”放行 cancel_alarm（仅打开界面）",
          len(called) == 1 and called[0][0] == "cancel_alarm")
    called.clear()
    fr6 = FakeChatRunner(model="m", base_url="http://x",
                         tools=[ac.CANCEL_ALARM_TOOL], hard_rules=hr_and,
                         call_name="cancel_alarm", call_args={},
                         clock_fn=fake_clock, clock_context_fn=win_svc.context_text)
    fr6._histories_get("sid-gate-6").extend([
        {"role": "user", "content": "帮我设一个早上8点的闹钟"},
        {"role": "assistant", "content": "已交给系统时钟"},
    ])
    fr6.run("非常好，你现在来帮我关闭吧", "sid-gate-6", "cwd")
    check("结合上下文：只说「帮我关闭吧」且上文谈过闹钟 ⇒ 放行 cancel_alarm",
          len(called) == 1 and called[0][0] == "cancel_alarm")
    called.clear()
    fr7 = FakeChatRunner(model="m", base_url="http://x",
                         tools=[ac.CANCEL_ALARM_TOOL], hard_rules=hr_and,
                         call_name="cancel_alarm", call_args={},
                         clock_fn=fake_clock, clock_context_fn=win_svc.context_text)
    fr7.run("帮我关闭吧", "sid-gate-7", "cwd")
    check("无闹钟上下文：只说「帮我关闭吧」仍被闸门拦下", not called)

    print("\n== 7. 配置装配 ==")
    check("CC_CLOCK 默认开", ac.clock_enabled_from_env(lambda k, d="": "", {}))
    check("CC_CLOCK=0 关闭",
          not ac.clock_enabled_from_env(lambda k, d="": "0", {}))

    print()
    if FAIL:
        print(f"❌ 失败 {len(FAIL)} 项：")
        for x in FAIL:
            print("  -", x)
        return 1
    print("✅ 时钟感知/闹钟离线单测全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
