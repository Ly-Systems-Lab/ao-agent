/* AO Agent Web 控制台 · 前端逻辑（无构建、无外部依赖；移动端 WebView 也可用） */
(function () {
  "use strict";

  var TOKEN = (document.querySelector('meta[name="bit-token"]') || {}).content || "";
  var state = {
    chatRunning: false,
    uploading: false,
    config: null,
    status: null,
    statusTimer: null,
    toastTimer: null,
    currentSessionId: "",
    currentSessionTitle: "",
    sessions: [],
    pendingImage: null,
    pendingSwitchSession: "",
    voice: { enabled: false, mode: "single", max_chars: 80, tone: false },
    voicePlaying: null,
    voiceLoading: false,
    voiceToken: 0,
    voiceUnlocked: false,
    voiceAudio: null
  };

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = v;
        else if (k === "hidden") node.hidden = true;
        else if (k.indexOf("on") === 0 && typeof v === "function") node.addEventListener(k.slice(2), v);
        else node.setAttribute(k, v === true ? "" : String(v));
      });
    }
    (children || []).forEach(function (c) {
      if (c === null || c === undefined) return;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return node;
  }

  function toast(text, isErr) {
    var t = $("#toast");
    if (!t) return;
    t.textContent = text;
    t.className = "toast" + (isErr ? " err" : "");
    t.hidden = false;
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(function () { t.hidden = true; }, 3600);
  }

  function api(path, body) {
    var opts = {
      method: body === undefined ? "GET" : "POST",
      headers: { "X-Bit-Token": TOKEN }
    };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function (res) {
      return res.text().then(function (txt) {
        var data = {};
        try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = { error: txt }; }
        if (!res.ok) {
          var err = new Error(data.error || ("请求失败（" + res.status + "）"));
          err.data = data;
          err.status = res.status;
          throw err;
        }
        return data;
      });
    });
  }

  function fmtUptime(sec) {
    sec = Number(sec || 0);
    if (sec < 60) return sec + " 秒";
    var m = Math.floor(sec / 60);
    if (m < 60) return m + " 分钟";
    var h = Math.floor(m / 60);
    if (h < 24) return h + " 小时 " + (m % 60) + " 分";
    return Math.floor(h / 24) + " 天 " + (h % 24) + " 小时";
  }

  function errList(err) {
    if (err && err.data && Array.isArray(err.data.errors) && err.data.errors.length) {
      return err.data.errors.join("；");
    }
    return (err && err.message) || "操作失败";
  }

  // ---------------- 标签切换 ----------------

  function switchTab(name) {
    document.body.dataset.tab = name;
    $all(".tab").forEach(function (t) {
      var on = t.dataset.tab === name;
      t.classList.toggle("active", on);
      t.setAttribute("aria-selected", on ? "true" : "false");
    });
    $all(".panel").forEach(function (p) {
      p.classList.toggle("active", p.id === "panel-" + name);
    });
    if (name === "status") loadStatus();
    if (name === "chat") reclampWideMath();
    // 不自动 focus 输入框：手机 WebView 里 focus 会立刻弹出输入法，影响体验。
  }

  // ---------------- 对话 ----------------

  var welcomeTemplate = null;
  var attachmentCache = {};
  var attachmentBlobCache = {};
  var imageViewerState = { url: "", meta: null };
  var mdRenderer = null;
  var mdRendererInit = false;
  var katexLoading = null;

  function getMdRenderer() {
    if (mdRendererInit) return mdRenderer;
    mdRendererInit = true;
    try {
      if (window.BitMarkdown && window.markdownit) {
        mdRenderer = window.BitMarkdown.create({
          markdownit: window.markdownit,
          getKatex: function () { return window.katex || null; },
          onMath: function () { ensureKatex().catch(function () {}); }
        });
      }
    } catch (e) {
      mdRenderer = null;
    }
    return mdRenderer;
  }

  function ensureKatex() {
    if (window.katex && typeof window.katex.renderToString === "function") {
      return Promise.resolve();
    }
    if (katexLoading) return katexLoading;
    katexLoading = new Promise(function (resolve, reject) {
      var css = document.createElement("link");
      css.rel = "stylesheet";
      css.href = "/vendor/katex/katex.min.css";
      css.onload = function () { scheduleWideMathRecheck(); };
      document.head.appendChild(css);
      var script = document.createElement("script");
      script.src = "/vendor/katex/katex.min.js";
      script.async = true;
      script.onload = function () {
        if (!window.katex || typeof window.katex.renderToString !== "function") {
          katexLoading = null;
          reject(new Error("KaTeX 加载失败"));
          return;
        }
        resolve();
        rerenderMathMessages();
      };
      script.onerror = function () {
        katexLoading = null;
        reject(new Error("KaTeX 加载失败"));
      };
      document.head.appendChild(script);
    });
    return katexLoading;
  }

  function rerenderMathMessages() {
    $all(".msg .text.md").forEach(function (node) {
      if (typeof node._rawText === "string") renderMarkdownInto(node, node._rawText);
    });
  }

  function containWideMath(node) {
    if (!node || !node.querySelectorAll) return;
    var avail = node.clientWidth;
    if (!avail) return;
    $all(".katex", node).forEach(function (k) {
      if (k.closest && k.closest(".katex-display")) return;
      k.classList.remove("math-wide");
      if (k.getBoundingClientRect().width > avail + 1) {
        k.classList.add("math-wide");
      }
    });
  }

  function reclampWideMath() {
    $all(".msg .text.md").forEach(containWideMath);
  }

  var wideMathTimer = null;
  function scheduleWideMathRecheck() {
    clearTimeout(wideMathTimer);
    wideMathTimer = setTimeout(reclampWideMath, 120);
  }

  function renderMarkdownInto(node, text) {
    var raw = text == null ? "" : String(text);
    var renderer = getMdRenderer();
    if (!renderer) {
      node.classList.remove("md");
      node._rawText = undefined;
      node.textContent = raw;
      return;
    }
    node._rawText = raw;
    try {
      var res = renderer.render(raw);
      node.innerHTML = res.html;
      node.classList.add("md");
      containWideMath(node);
      if (res.mathPending) ensureKatex().catch(function () {});
    } catch (e) {
      node.classList.remove("md");
      node.textContent = raw;
    }
  }

  function messagesEl() { return $("#chat-messages"); }

  function attachmentUrl(id) {
    if (!id) return Promise.resolve("");
    if (attachmentCache[id]) return attachmentCache[id];
    var p = fetch("/api/attachment/" + encodeURIComponent(id), {
      headers: { "X-Bit-Token": TOKEN }
    }).then(function (res) {
      if (!res.ok) throw new Error("附件加载失败");
      return res.blob();
    }).then(function (blob) {
      attachmentBlobCache[id] = blob;
      return URL.createObjectURL(blob);
    }).catch(function () {
      delete attachmentCache[id];
      delete attachmentBlobCache[id];
      return "";
    });
    attachmentCache[id] = p;
    return p;
  }

  function appendImageNode(parent, meta, cls, beforeNode) {
    if (!parent || !meta || !meta.id) return null;
    var img = el("img", {
      class: "msg-image" + (cls ? " " + cls : ""),
      alt: "生成的图片",
      title: "点按查看大图"
    });
    img.setAttribute("data-attachment-id", meta.id);
    attachmentUrl(meta.id).then(function (url) {
      if (url) img.src = url;
      else img.alt = "图片已失效";
    });
    img.addEventListener("click", function () {
      if (img.src && img.src.indexOf("blob:") === 0) {
        openImageViewer(img.src, meta);
      }
    });
    if (beforeNode && beforeNode.parentNode === parent) {
      parent.insertBefore(img, beforeNode);
    } else {
      parent.appendChild(img);
    }
    return img;
  }

  function imageExt(meta) {
    var name = (meta && meta.name) || "";
    var m = /\.([a-z0-9]{2,5})$/i.exec(name);
    if (m) {
      var ext = m[1].toLowerCase();
      if (ext === "jpeg") return "jpg";
      if (ext === "png" || ext === "jpg" || ext === "webp" || ext === "gif") return ext;
    }
    var mime = String((meta && meta.mime) || "").toLowerCase();
    if (mime.indexOf("jpeg") >= 0) return "jpg";
    if (mime.indexOf("webp") >= 0) return "webp";
    if (mime.indexOf("gif") >= 0) return "gif";
    return "png";
  }

  function generatedFilename(meta) {
    var d = new Date();
    function p2(n) { return (n < 10 ? "0" : "") + n; }
    var stamp = String(d.getFullYear()) + p2(d.getMonth() + 1) + p2(d.getDate())
      + "-" + p2(d.getHours()) + p2(d.getMinutes()) + p2(d.getSeconds());
    return "bit-image-" + stamp + "." + imageExt(meta);
  }

  function blobToBase64(blob) {
    return new Promise(function (resolve, reject) {
      var fr = new FileReader();
      fr.onload = function () {
        var s = String(fr.result || "");
        var i = s.indexOf(",");
        resolve(i >= 0 ? s.slice(i + 1) : s);
      };
      fr.onerror = function () { reject(new Error("读取图片失败")); };
      fr.readAsDataURL(blob);
    });
  }

  function saveViewedImage() {
    var st = imageViewerState;
    if (!st || !st.url) return;
    var filename = generatedFilename(st.meta);
    if (window.BitAndroid && typeof window.BitAndroid.saveImage === "function") {
      var cached = (st.meta && st.meta.id) ? attachmentBlobCache[st.meta.id] : null;
      var blobPromise = cached ? Promise.resolve(cached)
        : fetch(st.url).then(function (res) { return res.blob(); });
      blobPromise.then(blobToBase64).then(function (b64) {
        var mime = (st.meta && st.meta.mime) || "image/png";
        var res = String(window.BitAndroid.saveImage(b64, filename, mime) || "");
        if (res.indexOf("ok:") === 0) {
          toast("已保存到 " + res.slice(3));
        } else if (res.indexOf("pending:") === 0) {
          toast(res.slice(8));
        } else {
          toast("保存失败：" + (res.replace(/^err:/, "") || "未知错误"), true);
        }
      }).catch(function (err) {
        toast("保存失败：" + errList(err), true);
      });
      return;
    }
    var a = document.createElement("a");
    a.href = st.url;
    a.download = filename;
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    setTimeout(function () {
      try { document.body.removeChild(a); } catch (e) {}
    }, 500);
    toast("已开始保存图片；如浏览器弹出下载提示请允许");
  }

  function openImageViewer(url, meta) {
    var modal = $("#image-viewer");
    if (!modal) return;
    imageViewerState = { url: url, meta: meta || null };
    var img = $("#image-viewer-img");
    var nameEl = $("#image-viewer-name");
    if (img) img.src = url;
    if (nameEl) nameEl.textContent = (meta && meta.name) || "生成的图片";
    modal.hidden = false;
    document.body.classList.add("modal-open");
  }

  function closeImageViewer() {
    var modal = $("#image-viewer");
    if (!modal || modal.hidden) return;
    modal.hidden = true;
    var img = $("#image-viewer-img");
    if (img) img.removeAttribute("src");
    imageViewerState = { url: "", meta: null };
    var tut = $("#tutorial-modal");
    if (!tut || tut.hidden) document.body.classList.remove("modal-open");
  }

  function initImageViewer() {
    var modal = $("#image-viewer");
    if (!modal) return;
    var closeBtn = $("#btn-viewer-close");
    var saveBtn = $("#btn-viewer-save");
    if (closeBtn) closeBtn.addEventListener("click", closeImageViewer);
    if (saveBtn) saveBtn.addEventListener("click", saveViewedImage);
    modal.addEventListener("click", function (ev) {
      if (ev.target && ev.target.getAttribute("data-close-viewer") !== null) {
        closeImageViewer();
      }
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && !modal.hidden) closeImageViewer();
    });
  }

  // ---------------- 语音气泡（懒合成 + 队列播放） ----------------

  function fmtVoiceDuration(sec) {
    var n = Number(sec || 0);
    if (!isFinite(n) || n <= 0) return "语音";
    var s = Math.round(n);
    var m = Math.floor(s / 60);
    s = s % 60;
    return m + ":" + (s < 10 ? "0" : "") + s;
  }

  function voiceBarText(bubble) {
    var d = bubble && bubble.voiceDuration;
    if (!(d > 0) && bubble && bubble.voiceMeta) d = bubble.voiceMeta.duration;
    return (d > 0) ? fmtVoiceDuration(d) : "语音";
  }

  function updateVoiceBar(bubble) {
    if (!bubble || !bubble.voiceBtn) return;
    var show = !!(state.voice.enabled && bubble.voiceReadable && bubble.mid);
    bubble.voiceBtn.hidden = !show;
    var playing = state.voicePlaying === bubble;
    bubble.root.classList.toggle("voice-playing", playing);
    if (playing && state.voiceLoading) {
      bubble.voiceIcon.textContent = "…";
      bubble.voiceBtn.classList.add("loading");
      bubble.voiceBtn.setAttribute("aria-label", "正在合成语音");
      bubble.voiceBtn.title = "正在合成语音…";
    } else if (playing) {
      bubble.voiceIcon.textContent = "■";
      bubble.voiceBtn.classList.remove("loading");
      bubble.voiceBtn.setAttribute("aria-label", "停止播放");
      bubble.voiceBtn.title = "再点一次停止播放";
    } else {
      bubble.voiceIcon.textContent = "▶";
      bubble.voiceBtn.classList.remove("loading");
      bubble.voiceBtn.setAttribute("aria-label", "播放语音");
      bubble.voiceBtn.title = "点击播放语音";
    }
    bubble.voiceTime.textContent = voiceBarText(bubble);
  }

  function buildVoiceBar(bubble) {
    var btn = el("button", { class: "voice-bar", type: "button",
      "aria-label": "播放语音", title: "点击播放语音" });
    var icon = el("span", { class: "voice-icon", text: "▶" });
    var wave = el("span", { class: "voice-wave", "aria-hidden": "true" }, [
      el("i"), el("i"), el("i")
    ]);
    var time = el("span", { class: "voice-time", text: "语音" });
    btn.appendChild(icon);
    btn.appendChild(wave);
    btn.appendChild(time);
    btn.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      onVoiceBarClick(bubble);
    });
    bubble.voiceBtn = btn;
    bubble.voiceIcon = icon;
    bubble.voiceTime = time;
    return btn;
  }

  function stopVoicePlayback(lock) {
    state.voiceToken += 1;
    state.voiceLoading = false;
    var audio = state.voiceAudio;
    if (audio) {
      audio.onended = null;
      audio.onerror = null;
      audio.onloadedmetadata = null;
      try { audio.pause(); } catch (e) {}
      try { audio.removeAttribute("src"); audio.load(); } catch (e) {}
    }
    var prev = state.voicePlaying;
    state.voicePlaying = null;
    if (prev) updateVoiceBar(prev);
    if (lock) state.voiceUnlocked = false;
  }

  function voiceBubblesInDom() {
    var box = messagesEl();
    if (!box) return [];
    var out = [];
    $all(".msg.assistant", box).forEach(function (node) {
      if (node._voiceBubble) out.push(node._voiceBubble);
    });
    return out;
  }

  function voiceEligibleForMode(bubble, mode) {
    if (!bubble || !bubble.mid || !bubble.voiceReadable) return false;
    if (mode === "all") return true;
    if (mode === "chat") return !!bubble.voiceChitchat;
    return true;
  }

  function nextVoiceBubbleAfter(bubble) {
    var mode = state.voice.mode || "single";
    if (mode === "single") return null;
    var list = voiceBubblesInDom();
    var idx = list.indexOf(bubble);
    if (idx < 0) return null;
    for (var i = idx + 1; i < list.length; i++) {
      if (voiceEligibleForMode(list[i], mode)) return list[i];
    }
    return null;
  }

  function onNewVoiceBubble(bubble) {
    if (!state.voice.enabled) return;
    var mode = state.voice.mode || "single";
    if (mode === "single") return;
    if (!state.voiceUnlocked || state.voicePlaying) return;
    if (voiceEligibleForMode(bubble, mode)) {
      startVoiceBubble(bubble);
    }
  }

  function onVoiceBarClick(bubble) {
    if (!state.voice.enabled || !bubble || !bubble.mid) return;
    if (state.voicePlaying === bubble) {
      // 再点当前正在播放/合成中的气泡：急停并取消自动接续
      stopVoicePlayback(true);
      return;
    }
    if (state.voicePlaying) stopVoicePlayback(false);
    state.voiceUnlocked = true;
    startVoiceBubble(bubble);
  }

  function playVoiceSegments(bubble, segments, token) {
    function playAt(i) {
      if (token !== state.voiceToken) return;
      if (i >= segments.length) {
        state.voiceLoading = false;
        state.voicePlaying = null;
        updateVoiceBar(bubble);
        var mode = state.voice.mode || "single";
        if (mode !== "single" && state.voiceUnlocked) {
          var nxt = nextVoiceBubbleAfter(bubble);
          if (nxt) startVoiceBubble(nxt);
        }
        return;
      }
      var seg = segments[i] || {};
      attachmentUrl(seg.id).then(function (url) {
        if (token !== state.voiceToken) return;
        if (!url) throw new Error("语音文件加载失败");
        var audio = state.voiceAudio;
        if (!audio) {
          audio = new Audio();
          state.voiceAudio = audio;
        }
        audio.onended = function () { playAt(i + 1); };
        audio.onerror = function () {
          if (token !== state.voiceToken) return;
          state.voiceLoading = false;
          state.voicePlaying = null;
          updateVoiceBar(bubble);
          toast("音频播放失败", true);
        };
        audio.onloadedmetadata = function () {
          if (token !== state.voiceToken) return;
          if (isFinite(audio.duration) && audio.duration > 0
              && (!(bubble.voiceDuration > 0)
                  || Math.abs(audio.duration - bubble.voiceDuration) > 0.1)) {
            bubble.voiceDuration = audio.duration;
            updateVoiceBar(bubble);
          }
        };
        try { audio.pause(); } catch (e) {}
        audio.src = url;
        state.voiceLoading = false;
        updateVoiceBar(bubble);
        var p = audio.play();
        if (p && typeof p.catch === "function") {
          p.catch(function (err) {
            if (token !== state.voiceToken) return;
            state.voiceLoading = false;
            state.voicePlaying = null;
            updateVoiceBar(bubble);
            toast("无法播放语音：" + ((err && err.message) || "浏览器拒绝播放"), true);
          });
        }
      }).catch(function (err) {
        if (token !== state.voiceToken) return;
        state.voiceLoading = false;
        state.voicePlaying = null;
        updateVoiceBar(bubble);
        toast("语音播放失败：" + ((err && err.message) || "未知错误"), true);
      });
    }
    playAt(0);
  }

  function startVoiceBubble(bubble) {
    if (!bubble || !bubble.mid) return;
    if (state.voicePlaying) stopVoicePlayback(false);
    state.voiceToken += 1;
    var token = state.voiceToken;
    state.voicePlaying = bubble;
    state.voiceLoading = true;
    updateVoiceBar(bubble);
    var sid = state.currentSessionId || "";
    api("/api/voice/synth", { session_id: sid, message_id: bubble.mid }).then(function (data) {
      if (token !== state.voiceToken) return;
      if (!data || !data.voice) throw new Error("没有返回语音");
      bubble.voiceMeta = data.voice;
      if (typeof data.voice.duration === "number" && data.voice.duration > 0) {
        bubble.voiceDuration = data.voice.duration;
      }
      var segments = data.voice.segments || [];
      if (!segments.length) throw new Error("没有返回音频");
      playVoiceSegments(bubble, segments, token);
    }).catch(function (err) {
      if (token !== state.voiceToken) return;
      state.voiceLoading = false;
      state.voicePlaying = null;
      updateVoiceBar(bubble);
      toast("语音播放失败：" + errList(err), true);
    });
  }

  function syncVoiceButtons() {
    $all(".msg.assistant").forEach(function (node) {
      if (node._voiceBubble) updateVoiceBar(node._voiceBubble);
    });
  }

  function loadVoiceConfig() {
    return api("/api/voice/config").then(function (data) {
      state.voice = {
        enabled: !!(data && data.enabled),
        mode: (data && data.mode) || "single",
        max_chars: Number((data && data.max_chars) || 80),
        tone: !!(data && data.tone)
      };
      if (!state.voice.enabled) stopVoicePlayback(true);
      syncVoiceButtons();
      return state.voice;
    }).catch(function () { return state.voice; });
  }

  function addBubble(role, text, opts) {
    opts = opts || {};
    var msg = el("div", { class: "msg " + role });
    var progress = el("span", { class: "progress", hidden: true });
    var body = el("span", { class: "body" });
    if (opts.image) {
      var img = el("img", { class: "msg-image", alt: "图片" });
      if (opts.imageUrl) {
        img.src = opts.imageUrl;
      } else if (opts.image.id) {
        attachmentUrl(opts.image.id).then(function (url) {
          if (url) img.src = url;
          else img.alt = "图片已失效";
        });
      }
      body.appendChild(img);
    }
    if (opts.images && opts.images.length) {
      opts.images.forEach(function (meta) {
        appendImageNode(body, meta, "generated");
      });
    }
    var textNode = el("div", { class: "text" });
    var bubble = {
      root: msg, progress: progress, body: body, text: textNode,
      mid: opts.mid || "",
      voiceMeta: opts.voice || null,
      voiceReadable: !!opts.voiceReadable,
      voiceChitchat: !!opts.voiceChitchat,
      voiceDuration: (opts.voice && typeof opts.voice.duration === "number")
        ? opts.voice.duration : 0,
      voiceBtn: null, voiceIcon: null, voiceTime: null
    };
    if (role === "assistant") {
      body.appendChild(buildVoiceBar(bubble));
    }
    body.appendChild(textNode);
    msg.appendChild(progress);
    msg.appendChild(body);
    msg._voiceBubble = bubble;
    messagesEl().appendChild(msg);
    if (text) setBubbleText(bubble, text, { markdown: !!opts.markdown });
    updateVoiceBar(bubble);
    scrollToBottom();
    return bubble;
  }

  function setBubbleText(bubble, text, opts) {
    if (!bubble || !bubble.text) return;
    opts = opts || {};
    var raw = text == null ? "" : String(text);
    if (opts.markdown) {
      renderMarkdownInto(bubble.text, raw);
    } else {
      bubble.text.classList.remove("md");
      bubble.text._rawText = undefined;
      bubble.text.textContent = raw;
    }
  }

  function scrollToBottom() {
    var box = messagesEl();
    if (box) box.scrollTop = box.scrollHeight;
  }

  function setChatRunning(on) {
    state.chatRunning = on;
    var send = $("#btn-send");
    var stop = $("#btn-stop");
    var attach = $("#btn-attach-image");
    if (send) send.disabled = on || state.uploading;
    if (attach) attach.disabled = on || state.uploading;
    if (stop) {
      stop.hidden = !on;
      stop.disabled = false;
      stop.textContent = "停止";
    }
  }

  function setUploading(on) {
    state.uploading = on;
    var send = $("#btn-send");
    var attach = $("#btn-attach-image");
    var remove = $("#btn-remove-image");
    if (send) send.disabled = on || state.chatRunning;
    if (attach) attach.disabled = on || state.chatRunning;
    if (remove) remove.disabled = on;
  }

  function handleChatEvent(bubble, ev) {
    if (!ev || !ev.type) return;
    if (ev.type === "start") {
      if (ev.session) {
        state.currentSessionId = ev.session;
        updateSessionLabel(ev.session, state.currentSessionTitle);
      }
      return;
    }
    if (ev.type === "progress") {
      bubble.progress.hidden = false;
      bubble.progress.textContent = ev.text + (ev.n ? "  #" + ev.n : "");
      bubble.root.classList.add("thinking");
      scrollToBottom();
      return;
    }
    if (ev.type === "command") {
      bubble.root.classList.remove("thinking");
      bubble.progress.hidden = true;
      setBubbleText(bubble, ev.text || "", { markdown: false });
      scrollToBottom();
      return;
    }
    if (ev.type === "done") {
      bubble.root.classList.remove("thinking");
      bubble.progress.hidden = true;
      if (ev.kind !== "command") {
        var useMd = ev.ok !== false && !ev.stopped;
        setBubbleText(bubble, ev.text || "（没有返回内容）", { markdown: useMd });
      }
      if (ev.images && ev.images.length) {
        ev.images.forEach(function (meta) {
          appendImageNode(bubble.body, meta, "generated", bubble.text);
        });
      }
      if (ev.ok === false) bubble.root.classList.add("error");
      if (ev.message_id) bubble.mid = ev.message_id;
      bubble.voiceReadable = !!ev.voice_readable;
      bubble.voiceChitchat = !!ev.voice_chitchat;
      updateVoiceBar(bubble);
      if (ev.ok !== false && !ev.stopped && bubble.voiceReadable) {
        onNewVoiceBubble(bubble);
      }
      if (ev.session_switched && ev.session_id) {
        state.pendingSwitchSession = ev.session_id;
      }
      scrollToBottom();
    }
  }

  function clearPendingImage(keepUrl) {
    if (state.pendingImage && state.pendingImage.previewUrl && !keepUrl) {
      try { URL.revokeObjectURL(state.pendingImage.previewUrl); } catch (e) {}
    }
    state.pendingImage = null;
    updateImagePreview();
    var inp = $("#chat-image-input");
    if (inp) inp.value = "";
  }

  function updateImagePreview() {
    var box = $("#chat-image-preview");
    var thumb = $("#chat-image-thumb");
    var nameEl = $("#chat-image-name");
    if (!box) return;
    var p = state.pendingImage;
    if (!p) {
      box.hidden = true;
      if (thumb) thumb.removeAttribute("src");
      if (nameEl) nameEl.textContent = "";
      return;
    }
    box.hidden = false;
    if (thumb) thumb.src = p.previewUrl;
    if (nameEl) nameEl.textContent = p.name || "图片";
  }

  function pickImageFile() {
    if (state.chatRunning || state.uploading) return;
    var input = $("#chat-image-input");
    if (input) {
      input.value = "";
      input.click();
    }
  }

  function onImageSelected(file) {
    if (!file) return;
    if (file.size > 20 * 1024 * 1024) {
      toast("图片超过 20 MB 上限", true);
      return;
    }
    var allowed = ["image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"];
    if (file.type && allowed.indexOf(file.type) < 0) {
      toast("只支持 PNG / JPEG / GIF / WebP / BMP 图片", true);
      return;
    }
    clearPendingImage();
    state.pendingImage = {
      file: file,
      name: file.name || "图片",
      previewUrl: URL.createObjectURL(file)
    };
    updateImagePreview();
  }

  function uploadImageFile(file) {
    var headers = { "X-Bit-Token": TOKEN };
    headers["Content-Type"] = file.type || "application/octet-stream";
    headers["X-File-Name"] = encodeURIComponent(file.name || "image");
    return fetch("/api/upload", {
      method: "POST",
      headers: headers,
      body: file
    }).then(function (res) {
      return res.text().then(function (txt) {
        var data = {};
        try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = { error: txt }; }
        if (!res.ok) throw new Error(data.error || ("上传失败（" + res.status + "）"));
        return data.image || data;
      });
    });
  }

  function sendMessage(rawText) {
    var text = (rawText || "").trim();
    if (state.chatRunning || state.uploading) return;
    if (!text && !state.pendingImage) return;
    var input = $("#chat-input");
    var pending = state.pendingImage;

    function startChat(imageMeta, previewUrl) {
      if (input) {
        input.value = "";
        autoGrow(input);
      }
      if (pending) {
        // 预览 URL 交给用户气泡继续使用，不在发送时回收
        state.pendingImage = null;
        updateImagePreview();
        var imgInput = $("#chat-image-input");
        if (imgInput) imgInput.value = "";
      }
      addBubble("user", text, pending
        ? { image: imageMeta, imageUrl: previewUrl }
        : null);
      var bubble = addBubble("assistant", "");
      bubble.root.classList.add("thinking");
      setChatRunning(true);
      var body = { text: text };
      if (imageMeta) body.image_id = imageMeta.id;

      fetch("/api/chat", {
        method: "POST",
        headers: { "X-Bit-Token": TOKEN, "Content-Type": "application/json" },
        body: JSON.stringify(body)
      }).then(function (res) {
        if (!res.ok) {
          return res.text().then(function (txt) {
            var data = {};
            try { data = JSON.parse(txt); } catch (e) { data = { error: txt }; }
            throw new Error(data.error || ("发送失败（" + res.status + "）"));
          });
        }
        if (!res.body || !res.body.getReader) {
          return res.json().then(function (data) {
            if (data && data.text) handleChatEvent(bubble, { type: "done", ok: true, text: data.text });
          });
        }
        var reader = res.body.getReader();
        var decoder = new TextDecoder("utf-8");
        var buf = "";
        function drain() {
          return reader.read().then(function (r) {
            if (r.done) {
              if (buf.trim()) {
                try { handleChatEvent(bubble, JSON.parse(buf)); } catch (e) {}
                buf = "";
              }
              return;
            }
            buf += decoder.decode(r.value, { stream: true });
            var idx;
            while ((idx = buf.indexOf("\n")) >= 0) {
              var line = buf.slice(0, idx).trim();
              buf = buf.slice(idx + 1);
              if (!line) continue;
              try { handleChatEvent(bubble, JSON.parse(line)); } catch (e) { /* 忽略脏行 */ }
            }
            return drain();
          });
        }
        return drain();
      }).catch(function (err) {
        bubble.root.classList.remove("thinking");
        bubble.root.classList.add("error");
        bubble.progress.hidden = true;
        setBubbleText(bubble, "⚠️ " + ((err && err.message) || "网络错误"));
        scrollToBottom();
      }).then(function () {
        setChatRunning(false);
        if (state.pendingSwitchSession) {
          var next = state.pendingSwitchSession;
          state.pendingSwitchSession = "";
          resetChatMessages();
          loadSessionDetail(next).then(loadSessionList);
        } else {
          loadSessionList();
        }
        // 同理：回复结束后不再自动 focus，避免手机端输入法反复弹出。
      });
    }

    if (pending) {
      setUploading(true);
      uploadImageFile(pending.file).then(function (meta) {
        setUploading(false);
        startChat(meta, pending.previewUrl);
      }).catch(function (err) {
        setUploading(false);
        toast("图片上传失败：" + ((err && err.message) || "网络错误"), true);
      });
      return;
    }
    startChat(null, "");
  }

  function stopChat() {
    if (!state.chatRunning) return;
    var btn = $("#btn-stop");
    if (btn) { btn.disabled = true; btn.textContent = "停止中…"; }
    api("/api/stop", {}).catch(function () {}).then(function () {
      // 等服务端返回 done 事件后由 sendMessage 的 then 恢复按钮
    });
  }

  function fmtTime(ts) {
    if (!ts) return "";
    var d = new Date(ts * 1000);
    if (isNaN(d.getTime())) return "";
    function pad(n) { return n < 10 ? "0" + n : "" + n; }
    var now = new Date();
    var hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
    if (d.toDateString() === now.toDateString()) return "今天 " + hm;
    var date = (d.getMonth() + 1) + "-" + d.getDate();
    if (d.getFullYear() !== now.getFullYear()) date = d.getFullYear() + "-" + date;
    return date + " " + hm;
  }

  function updateSessionLabel(sid, title) {
    var e = $("#chat-session-label");
    if (!e) return;
    if (sid) state.currentSessionId = sid;
    if (!state.currentSessionId) { e.textContent = "会话准备中…"; return; }
    if (title) state.currentSessionTitle = title;
    if (!state.currentSessionTitle) {
      var found = (state.sessions || []).filter(function (s) {
        return s.id === state.currentSessionId;
      })[0];
      if (found) state.currentSessionTitle = found.title || "新会话";
    }
    e.textContent = state.currentSessionTitle || "新会话";
  }

  function resetChatMessages() {
    stopVoicePlayback(true);
    var box = messagesEl();
    if (!box) return;
    box.innerHTML = "";
    if (welcomeTemplate) box.appendChild(welcomeTemplate.cloneNode(true));
  }

  function renderSessionMessages(messages) {
    stopVoicePlayback(true);
    var box = messagesEl();
    if (!box) return;
    box.innerHTML = "";
    if (!messages || !messages.length) {
      if (welcomeTemplate) box.appendChild(welcomeTemplate.cloneNode(true));
      return;
    }
    messages.forEach(function (m) {
      if (!m || !m.role) return;
      var role = m.role === "user" ? "user" : "assistant";
      var useMd = role === "assistant" && m.kind !== "error"
        && m.kind !== "command" && !m.stopped;
      var bubble = addBubble(role, m.text || "", {
        image: m.image || null,
        images: m.images || null,
        markdown: useMd,
        mid: m.id || "",
        voice: m.voice || null,
        voiceReadable: !!m.voice_readable,
        voiceChitchat: !!m.voice_chitchat
      });
      if (m.kind === "error") bubble.root.classList.add("error");
    });
    scrollToBottom();
  }

  function applySessionDetail(session, opts) {
    opts = opts || {};
    if (!session) return;
    state.currentSessionId = session.id;
    state.currentSessionTitle = session.title || "新会话";
    state.pendingSwitchSession = "";
    updateSessionLabel(session.id, state.currentSessionTitle);
    if (!opts.keepMessages) renderSessionMessages(session.messages || []);
  }

  function loadSessionDetail(sid) {
    var path = "/api/session/detail";
    if (sid) path += "?session_id=" + encodeURIComponent(sid);
    return api(path).then(function (data) {
      applySessionDetail(data.session || data);
      return data;
    }).catch(function (err) {
      toast("加载会话失败：" + errList(err), true);
      throw err;
    });
  }

  function loadSessionList() {
    return api("/api/sessions").then(function (data) {
      state.sessions = data.sessions || [];
      if (data.current_id) state.currentSessionId = data.current_id;
      var found = state.sessions.filter(function (s) {
        return s.id === state.currentSessionId;
      })[0];
      if (found) state.currentSessionTitle = found.title || "新会话";
      updateSessionLabel(state.currentSessionId, state.currentSessionTitle);
      renderSessionList();
      return data;
    });
  }

  function renderSessionList() {
    var ul = $("#session-list");
    if (!ul) return;
    ul.innerHTML = "";
    var list = state.sessions || [];
    if (!list.length) {
      ul.appendChild(el("li", { class: "session-empty", text: "还没有历史会话" }));
      return;
    }
    list.forEach(function (s) {
      var active = s.id === state.currentSessionId;
      var item = el("li", { class: "session-item" + (active ? " active" : "") });
      var main = el("button", { class: "session-main", type: "button" }, [
        el("span", { class: "session-title", text: s.title || "新会话" }),
        el("span", { class: "session-meta", text: fmtTime(s.updated_at) + " · " + (s.count || 0) + " 条" })
      ]);
      main.addEventListener("click", function () { switchSession(s.id); });
      var del = el("button", {
        class: "session-del", type: "button", title: "删除会话",
        "aria-label": "删除会话", text: "删除"
      });
      del.addEventListener("click", function (ev) {
        ev.stopPropagation();
        deleteSession(s.id);
      });
      item.appendChild(main);
      item.appendChild(del);
      ul.appendChild(item);
    });
  }

  function openSessionDrawer() {
    var d = $("#session-drawer");
    if (!d) return;
    renderSessionList();
    d.hidden = false;
    loadSessionList().catch(function () {});
  }

  function closeSessionDrawer() {
    var d = $("#session-drawer");
    if (d) d.hidden = true;
  }

  function switchSession(id) {
    if (state.chatRunning || state.uploading) {
      toast("请先等待当前对话结束", true);
      return;
    }
    if (!id || id === state.currentSessionId) {
      closeSessionDrawer();
      return;
    }
    stopVoicePlayback(true);
    api("/api/session/switch", { session_id: id }).then(function (data) {
      applySessionDetail(data.session);
      closeSessionDrawer();
      return loadSessionList();
    }).catch(function (err) { toast(errList(err), true); });
  }

  function deleteSession(id) {
    if (state.chatRunning || state.uploading) {
      toast("请先等待当前对话结束", true);
      return;
    }
    var item = (state.sessions || []).filter(function (s) { return s.id === id; })[0];
    var title = item ? item.title : "该会话";
    if (!window.confirm("确定删除「" + title + "」吗？聊天记录和图片会一起删除。")) return;
    stopVoicePlayback(true);
    api("/api/session/delete", { session_id: id }).then(function (data) {
      applySessionDetail(data.session);
      return loadSessionList();
    }).then(function () {
      toast("会话已删除");
    }).catch(function (err) { toast(errList(err), true); });
  }

  function newSession() {
    if (state.chatRunning || state.uploading) {
      toast("请先停止当前对话", true);
      return;
    }
    clearPendingImage();
    stopVoicePlayback(true);
    api("/api/session/new", {}).then(function (data) {
      return loadSessionDetail(data.session_id).then(loadSessionList);
    }).then(function () {
      closeSessionDrawer();
      toast("已开启新会话");
    }).catch(function (err) { toast(errList(err), true); });
  }

  function autoGrow(ta) {
    if (!ta) return;
    ta.style.height = "auto";
    ta.style.height = Math.min(ta.scrollHeight, 140) + "px";
  }

  function initChat() {
    var box = messagesEl();
    var w = box && box.querySelector(".welcome");
    if (w) welcomeTemplate = w.cloneNode(true);

    box.addEventListener("click", function (e) {
      var chip = e.target.closest(".chip[data-send]");
      if (chip) sendMessage(chip.dataset.send);
    });
    var input = $("#chat-input");
    var send = $("#btn-send");
    var stop = $("#btn-stop");
    var newBtn = $("#btn-new-session");
    if (send) send.addEventListener("click", function () { sendMessage(input.value); });
    if (stop) stop.addEventListener("click", stopChat);
    if (newBtn) newBtn.addEventListener("click", newSession);
    var listBtn = $("#btn-session-list");
    if (listBtn) listBtn.addEventListener("click", openSessionDrawer);
    var closeBtn = $("#btn-close-sessions");
    if (closeBtn) closeBtn.addEventListener("click", closeSessionDrawer);
    var drawer = $("#session-drawer");
    if (drawer) {
      drawer.addEventListener("click", function (e) {
        if (e.target && e.target.getAttribute("data-close-drawer") !== null) {
          closeSessionDrawer();
        }
      });
    }
    var attach = $("#btn-attach-image");
    var imgInput = $("#chat-image-input");
    var removeImg = $("#btn-remove-image");
    if (attach) attach.addEventListener("click", pickImageFile);
    if (imgInput) {
      imgInput.addEventListener("change", function () {
        var f = imgInput.files && imgInput.files[0];
        onImageSelected(f);
        imgInput.value = "";
      });
    }
    if (removeImg) removeImg.addEventListener("click", function () { clearPendingImage(); });
    if (input) {
      input.addEventListener("input", function () { autoGrow(input); });
      input.addEventListener("keydown", function (e) {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          if (!state.chatRunning && !state.uploading) sendMessage(input.value);
        }
      });
    }
  }

  // ---------------- 配置页 ----------------

  var PRESETS = [
    { name: "智谱 GLM-4-Flash", base: "https://open.bigmodel.cn/api/paas/v4", model: "glm-4-flash" },
    { name: "DeepSeek", base: "https://api.deepseek.com/v1", model: "deepseek-chat" },
    { name: "通义百炼", base: "", model: "qwen-plus", needsBase: true },
    { name: "FreeModel（第三方中转）", base: "https://api.freemodel.dev/v1", model: "", relay: true },
    { name: "FaroAPI（第三方中转）", base: "https://faroapi.com/v1", model: "", relay: true }
  ];

  var IMAGE_PRESETS = [
    { name: "阿里云百炼 · qwen-image-2.1-pro",
      base: "",
      model: "qwen-image-2.1-pro",
      needsBase: true }
  ];

  var VOICE_PRESETS = [
    { name: "智谱 GLM-TTS",
      base: "https://open.bigmodel.cn/api/paas/v4",
      model: "glm-tts",
      voice: "chuichui" },
    { name: "豆包 Seed-TTS 3.0",
      base: "https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice_id}/streaming",
      model: "doubao-seed-tts-3.0",
      voice: "团子 3.0" }
  ];

  function fieldInputId(key) { return "cfg-" + key; }

  function renderField(field) {
    var key = field.key;
    var id = fieldInputId(key);
    var wrap = el("div", { class: "field" });
    var label = el("label", { for: id, text: field.label || key });
    wrap.appendChild(label);
    var modelInput = null;
    var modelFetchBtn = null;

    if (field.type === "bool") {
      var checked = String(field.value) === "1" || field.value === true;
      var row = el("div", { class: "switch-row" });
      var cb = el("input", { type: "checkbox", id: id });
      cb.checked = checked;
      row.appendChild(cb);
      row.appendChild(el("span", { class: "muted", text: checked ? "已开启" : "未开启" }));
      cb.addEventListener("change", function () {
        row.lastChild.textContent = cb.checked ? "已开启" : "未开启";
      });
      wrap.appendChild(row);
    } else if (field.type === "select") {
      var sel = el("select", { id: id });
      (field.options || []).forEach(function (opt) {
        var o = el("option", { value: opt[0], text: opt[1] });
        if (String(opt[0]) === String(field.value)) o.selected = true;
        sel.appendChild(o);
      });
      wrap.appendChild(sel);
    } else {
      var input = el("input", {
        id: id,
        type: field.type === "secret" ? "password" : (field.type === "number" ? "number" : "text"),
        placeholder: field.placeholder || (field.type === "secret" && field.is_set ? "已保存，留空保持不变" : ""),
        autocomplete: "off"
      });
      if (field.type === "number") input.min = "0";
      input.value = field.type === "secret" ? "" : (field.value === undefined ? "" : field.value);
      if (key === "CC_CLOUD_MODEL") {
        var modelRow = el("div", { class: "input-with-action" });
        modelRow.appendChild(input);
        modelFetchBtn = el("button", {
          class: "btn small", id: "btn-fetch-models",
          type: "button", text: "获取模型列表"
        });
        modelRow.appendChild(modelFetchBtn);
        wrap.appendChild(modelRow);
        modelInput = input;
      } else {
        wrap.appendChild(input);
      }
      if (field.type === "secret") {
        var badge = el("span", {
          class: "badge " + (field.is_set ? "ok" : "warn"),
          text: field.is_set ? "已保存 · 留空保持不变" : "未填写"
        });
        wrap.insertBefore(badge, input);
      }
    }
    if (field.help) wrap.appendChild(el("p", { class: "field-help", text: field.help }));
    if (modelInput) setupModelPicker(wrap, modelInput, modelFetchBtn);
    return wrap;
  }

  function setupModelPicker(wrap, input, btn) {
    var status = el("p", {
      id: "model-picker-status", class: "model-status", role: "status"
    });
    var picker = el("div", { id: "model-picker", class: "model-picker", hidden: true });
    var filter = el("input", {
      id: "model-picker-filter", type: "search",
      placeholder: "搜索模型名称…", autocomplete: "off"
    });
    var count = el("span", { class: "model-picker-count" });
    var head = el("div", { class: "model-picker-head" });
    head.appendChild(filter);
    head.appendChild(count);
    var list = el("div", { class: "model-picker-list", role: "listbox" });
    picker.appendChild(head);
    picker.appendChild(list);
    wrap.appendChild(status);
    wrap.appendChild(picker);

    var models = [];
    function setStatus(text, cls) {
      status.textContent = text || "";
      status.className = "model-status" + (cls ? " " + cls : "");
    }
    function renderList(filterText) {
      var q = String(filterText || "").trim().toLowerCase();
      list.innerHTML = "";
      var shown = 0;
      models.forEach(function (m) {
        if (q && m.toLowerCase().indexOf(q) < 0) return;
        shown += 1;
        var item = el("button", {
          class: "model-item" + (input.value.trim() === m ? " active" : ""),
          type: "button", text: m
        });
        item.addEventListener("click", function () {
          input.value = m;
          picker.hidden = true;
          setStatus("已选择模型：" + m, "ok");
          toast("已选择模型：" + m);
        });
        list.appendChild(item);
      });
      if (!shown) {
        list.appendChild(el("div", {
          class: "model-picker-empty", text: "没有匹配的模型"
        }));
      }
    }
    filter.addEventListener("input", function () { renderList(filter.value); });
    filter.addEventListener("keydown", function (e) {
      if (e.key === "Enter") e.preventDefault();
    });
    btn.addEventListener("click", function () {
      if (btn.disabled) return;
      btn.disabled = true;
      btn.textContent = "获取中…";
      picker.hidden = true;
      setStatus("正在查询模型列表…", "");
      api("/api/config/models", { values: collectConfigValues() }).then(function (data) {
        if (!data || !data.ok) {
          setStatus("获取失败：" + ((data && data.detail) || "未知错误"), "err");
          return;
        }
        models = Array.isArray(data.models)
          ? data.models.filter(function (m) { return typeof m === "string" && m.trim(); })
          : [];
        if (!models.length) {
          setStatus("接口返回空列表，请手动填写模型名称", "warn");
          return;
        }
        count.textContent = "共 " + models.length + " 个";
        filter.value = "";
        setStatus(data.detail || ("共 " + models.length + " 个模型"), "ok");
        renderList("");
        picker.hidden = false;
      }).catch(function (err) {
        setStatus("获取失败：" + errList(err), "err");
      }).then(function () {
        btn.disabled = false;
        btn.textContent = "获取模型列表";
      });
    });
  }

  function renderConfig(data) {
    state.config = data;
    var form = $("#config-form");
    form.innerHTML = "";
    var advancedShown = false;
    (data.sections || []).forEach(function (sec) {
      if (sec.collapsed && !advancedShown) {
        advancedShown = true;
        form.appendChild(el("div", { class: "advanced-title", text: "高级设置（视觉 / 图像生成 / 语音气泡 / 搜索 / 企业微信 / 飞书 / Slack / MQTT / 直连 HTTP / 本地权限 / 运行参数）" }));
      }
      var details = el("details", { class: "config-section", "data-section": sec.id });
      if (!sec.collapsed) details.open = true;
      details.appendChild(el("summary", { text: sec.title }));
      var body = el("div", { class: "section-body" });
      if (sec.desc) body.appendChild(el("p", { class: "section-desc", text: sec.desc }));
      if (sec.id === "image_gen") {
        var imagePresetRow = el("div", { class: "preset-row" });
        IMAGE_PRESETS.forEach(function (p) {
          var btn = el("button", { class: "chip", type: "button", text: "填入：" + p.name });
          btn.addEventListener("click", function () {
            var base = document.getElementById(fieldInputId("CC_IMAGE_GEN_BASE_URL"));
            var model = document.getElementById(fieldInputId("CC_IMAGE_GEN_MODEL"));
            if (p.base && base) base.value = p.base;
            if (model) model.value = p.model || "";
            if (p.needsBase) {
              toast("已填入模型名；请填入百炼控制台给你的专属 API 地址（每人不同）和 API Key");
              if (base && typeof base.scrollIntoView === "function") {
                try { base.scrollIntoView({ block: "center", behavior: "smooth" }); } catch (e) {}
              }
            } else {
              toast("已填入 " + p.name + "；请填写图像模型 API Key，并打开「启用图像生成」");
            }
          });
          imagePresetRow.appendChild(btn);
        });
        body.appendChild(imagePresetRow);
        body.appendChild(el("p", {
          class: "preset-note",
          text: "阿里云百炼的图像 API 地址每人不同（形如 https://ws-<前缀>.cn-beijing.maas.aliyuncs.com/compatible-mode/v1），请从百炼控制台复制你的地址填入；模板只填模型名。"
        }));
      }
      if (sec.id === "voice") {
        var voicePresetRow = el("div", { class: "preset-row" });
        VOICE_PRESETS.forEach(function (p) {
          var btn = el("button", { class: "chip", type: "button", text: "填入：" + p.name });
          btn.addEventListener("click", function () {
            var base = document.getElementById(fieldInputId("CC_VOICE_TTS_BASE_URL"));
            var model = document.getElementById(fieldInputId("CC_VOICE_TTS_MODEL"));
            var voice = document.getElementById(fieldInputId("CC_VOICE_TTS_VOICE"));
            if (base) base.value = p.base || "";
            if (model) model.value = p.model || "";
            if (voice) voice.value = p.voice || "";
            toast("已填入 " + p.name + "；请填写 TTS API Key，并打开「启用语音气泡」");
          });
          voicePresetRow.appendChild(btn);
        });
        body.appendChild(voicePresetRow);
      }
      if (sec.id === "local_permissions") {
        var permRow = el("div", { class: "perm-row", id: "android-calendar-row" });
        var permHead = el("div", { class: "card-title-row" });
        permHead.appendChild(el("h3", { text: "手机日历权限" }));
        var permSwitch = el("label", { class: "switch-row", for: "android-calendar-toggle" });
        permSwitch.appendChild(el("input", { type: "checkbox", id: "android-calendar-toggle" }));
        permSwitch.appendChild(el("span", {
          class: "muted", id: "android-calendar-toggle-text", text: "未开启"
        }));
        permHead.appendChild(permSwitch);
        permRow.appendChild(permHead);
        permRow.appendChild(el("p", {
          class: "field-help", id: "android-calendar-status",
          text: "用于让比特把日程直接写入系统日历。"
        }));
        body.appendChild(permRow);
      }
      if (sec.id === "llm") {
        var presetRow = el("div", { class: "preset-row" });
        PRESETS.forEach(function (p) {
          var btn = el("button", { class: "chip", type: "button", text: "填入：" + p.name });
          btn.addEventListener("click", function () {
            var base = document.getElementById(fieldInputId("CC_CLOUD_BASE_URL"));
            var model = document.getElementById(fieldInputId("CC_CLOUD_MODEL"));
            var harness = document.getElementById(fieldInputId("CC_HARNESS"));
            if (p.base && base) base.value = p.base;
            if (model) model.value = p.model || "";
            if (harness) harness.value = "openai";
            var picker = document.getElementById("model-picker");
            if (picker) picker.hidden = true;
            var mstatus = document.getElementById("model-picker-status");
            if (mstatus) { mstatus.textContent = ""; mstatus.className = "model-status"; }
            if (p.relay) {
              if (mstatus) {
                mstatus.textContent = "已填入中转 API 地址，模型名称留空；请填写 API Key 后点「获取模型列表」选择，或手动输入模型名称。";
                mstatus.className = "model-status warn";
              }
              toast("已填入 " + p.name + " 的 API 地址；请填写 API Key 后可点「获取模型列表」选择模型，列表不一定齐全，也可手动输入");
            } else if (p.needsBase) {
              toast("已填入模型名；请填入百炼控制台给你的专属 API 地址（每人不同）和 API Key");
              if (base && typeof base.scrollIntoView === "function") {
                try { base.scrollIntoView({ block: "center", behavior: "smooth" }); } catch (e) {}
              }
            } else {
              toast("已填入 " + p.name + " 的地址和模型；请再填写你的 API Key");
            }
          });
          presetRow.appendChild(btn);
        });
        body.appendChild(presetRow);
        body.appendChild(el("p", {
          class: "preset-note",
          text: "标注「第三方中转」的模板为非官方第三方服务，我们不提供任何担保；其可用性、模型列表/质量、计费与隐私合规均以服务商为准。API Key 与对话内容会经第三方服务器转发，请谨慎评估并勿发送敏感信息。阿里云百炼的 API 地址每人不同，请从百炼控制台复制你的专属地址填入。"
        }));
      }
      (sec.fields || []).forEach(function (f) {
        body.appendChild(renderField(f));
      });
      details.appendChild(body);
      form.appendChild(details);
    });
    initAndroidCalendar();
  }

  function collectConfigValues() {
    var values = {};
    if (!state.config) return values;
    (state.config.sections || []).forEach(function (sec) {
      (sec.fields || []).forEach(function (f) {
        var node = document.getElementById(fieldInputId(f.key));
        if (!node) return;
        if (f.type === "bool") values[f.key] = node.checked ? "1" : "0";
        else values[f.key] = node.value;
      });
    });
    return values;
  }

  function loadConfig() {
    return api("/api/config").then(function (data) {
      renderConfig(data);
    }).catch(function (err) {
      setConfigResult("加载配置失败：" + errList(err), "err");
    });
  }

  function setConfigResult(text, cls) {
    var e = $("#config-result");
    if (!e) return;
    e.textContent = text || "";
    e.className = "result" + (cls ? " " + cls : "");
  }

  function saveConfig() {
    var btn = $("#btn-save-config");
    var testBtn = $("#btn-test-llm");
    if (btn) btn.disabled = true;
    if (testBtn) testBtn.disabled = true;
    setConfigResult("正在保存…", "");
    api("/api/config", { values: collectConfigValues() }).then(function (data) {
      setConfigResult(data.message || "配置已保存", "ok");
      toast(data.message || "配置已保存");
      // 保存配置会重建比特核心，但当前会话 / 历史 / 气泡保留，不重置界面
      return loadConfig().then(loadStatus).then(loadVoiceConfig);
    }).catch(function (err) {
      setConfigResult("保存失败：" + errList(err), "err");
      toast("保存失败", true);
    }).then(function () {
      if (btn) btn.disabled = false;
      if (testBtn) testBtn.disabled = false;
    });
  }

  function testLLM() {
    var btn = $("#btn-test-llm");
    if (btn) btn.disabled = true;
    setConfigResult("正在测试大模型连接…", "");
    api("/api/config/test", { values: collectConfigValues() }).then(function (data) {
      if (data.ok) setConfigResult("✅ 连接成功：" + (data.detail || "模型可用"), "ok");
      else setConfigResult("⚠️ 连接未通过：" + (data.detail || "未知错误"), "warn");
    }).catch(function (err) {
      setConfigResult("测试失败：" + errList(err), "err");
    }).then(function () {
      if (btn) btn.disabled = false;
    });
  }

  function initConfig() {
    var save = $("#btn-save-config");
    var test = $("#btn-test-llm");
    if (save) save.addEventListener("click", saveConfig);
    if (test) test.addEventListener("click", testLLM);
  }

  function initTutorial() {
    var modal = $("#tutorial-modal");
    var openBtn = $("#btn-open-tutorial");
    var closeBtn = $("#btn-close-tutorial");
    if (!modal || !openBtn) return;
    function openTutorial() {
      modal.hidden = false;
      document.body.classList.add("modal-open");
      var body = $(".tutorial-body", modal);
      if (body) body.scrollTop = 0;
      if (closeBtn) closeBtn.focus();
    }
    function closeTutorial() {
      modal.hidden = true;
      document.body.classList.remove("modal-open");
      try { openBtn.focus(); } catch (e) {}
    }
    openBtn.addEventListener("click", openTutorial);
    if (closeBtn) closeBtn.addEventListener("click", closeTutorial);
    modal.addEventListener("click", function (ev) {
      if (ev.target && ev.target.getAttribute("data-close-tutorial") !== null) {
        closeTutorial();
      }
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && !modal.hidden) closeTutorial();
    });
    $all("a[data-external]", modal).forEach(function (a) {
      a.addEventListener("click", function (ev) {
        var href = a.getAttribute("href") || "";
        if (!/^https?:\/\//i.test(href)) return;
        ev.preventDefault();
        openExternalUrl(href);
      });
    });
  }

  // ---------------- 状态页 ----------------

  function kvList(rows) {
    var dl = el("dl", { class: "kv" });
    rows.forEach(function (r) {
      dl.appendChild(el("dt", { text: r[0] }));
      var dd = el("dd");
      if (r[1] instanceof Node) dd.appendChild(r[1]);
      else dd.textContent = (r[1] === null || r[1] === undefined || r[1] === "") ? "—" : String(r[1]);
      dl.appendChild(dd);
    });
    return dl;
  }

  function tagList(items, clsFn) {
    var box = el("div", { class: "tool-tags" });
    (items || []).forEach(function (t) {
      box.appendChild(el("span", { class: "tag " + (clsFn ? clsFn(t) : ""), text: t }));
    });
    return box;
  }

  var BRIDGE_STATE_TEXT = {
    stopped: "未启动", starting: "启动中", running: "运行中",
    stopping: "停止中", error: "出错"
  };

  function renderStatus(data) {
    state.status = data;
    var cards = $("#status-cards");
    cards.innerHTML = "";
    updateSessionLabel(data.session_id, data.session_title);

    // 概览
    cards.appendChild(el("div", { class: "card" }, [
      el("h3", { text: "概览" }),
      kvList([
        ["版本", "v" + (data.version || "?")],
        ["运行时长", fmtUptime(data.uptime_sec)],
        ["对话", data.chat_busy ? "进行中" : "空闲"],
        ["会话", (data.session_title || "新会话") + " · " +
                 (data.session_id || "").slice(0, 18) + "…"]
      ])
    ]));

    // 模型
    var m = data.model || {};
    if (m.error) {
      cards.appendChild(el("div", { class: "card" }, [
        el("h3", { text: "模型" }), el("p", { class: "result err", text: m.error })
      ]));
    } else {
      cards.appendChild(el("div", { class: "card" }, [
        el("h3", { text: "模型" }),
        kvList([
          ["档案", (m.id || "") + " · " + (m.harness || "")],
          ["名称", m.label || ""],
          ["模型", m.model || "（未配置）"],
          ["接口", m.base_url || "—"],
          ["窗口", m.num_ctx + " / 输出预留 " + m.num_predict],
          ["API Key", el("span", {
            class: "badge " + (m.api_key_set ? "ok" : "warn"),
            text: m.api_key_set ? "已配置" : "未配置"
          })]
        ])
      ]));
    }

    // 人格 / 记忆 / 工具
    var persona = data.persona || {};
    cards.appendChild(el("div", { class: "card" }, [
      el("h3", { text: "人格与工具" }),
      kvList([
        ["人格", persona.error ? persona.error : ((persona.id || "") + "（" + (persona.label || "") + "）")],
        ["长期记忆", data.memory_count === null ? "—" : (data.memory_count + " 条")],
        ["工具", tagList(data.tools || [])]
      ])
    ]));

    // 视觉 / 图像生成 / 搜索 / 外置记忆
    var v = data.vision;
    var visionText = "未启用";
    if (v) visionText = (v.provider || "") + " · " + (v.model || "（未配置）");
    var im = data.image || {};
    var imageText = "未启用";
    if (im.enabled) {
      imageText = "已启用 · " + (im.model || "（未配置）") +
        (im.max_per_turn ? (" · 每轮最多 " + im.max_per_turn + " 张") : "");
    }
    var ws = data.web_search || {};
    var rag = data.ragbox || {};
    var vc = data.voice || {};
    var voiceText = "未启用";
    if (vc.enabled) {
      voiceText = "已启用 · 模式 " + (vc.mode || "single") +
        " · " + (vc.model || "（未配置模型）") +
        " · " + (vc.voice || "（未配置音色）") +
        " · 闲聊≤" + (vc.max_chars || 80) + "字" +
        (vc.tone ? " · 语气标签开" : "");
    }
    cards.appendChild(el("div", { class: "card" }, [
      el("h3", { text: "扩展能力" }),
      kvList([
        ["视觉识图", visionText],
        ["图像生成", imageText],
        ["语音气泡", voiceText],
        ["联网搜索", ws.enabled ? ("已启用 · " + ws.provider) : "未启用"],
        ["外置记忆", rag.enabled ? "已启用" : "未启用"]
      ])
    ]));

    // 平台机器人（企业微信 / 飞书，同一时间只托管一个）
    var b = data.bridge || {};
    var bridgeLabel = b.platform_label || "机器人";
    var stateText = BRIDGE_STATE_TEXT[b.state] || b.state || "未知";
    var bridgeBadge = el("span", {
      class: "badge " + (b.state === "running" ? "ok" : (b.state === "error" ? "warn" : "")),
      text: stateText
    });
    var bridgeCard = el("div", { class: "card" });
    bridgeCard.appendChild(el("h3", { text: bridgeLabel + "（同进程托管）" }));
    bridgeCard.appendChild(kvList([
      ["平台", bridgeLabel],
      ["状态", bridgeBadge],
      ["连接", b.connected === null || b.connected === undefined ? "—" : (b.connected ? "已订阅" : "未订阅")],
      ["详情", b.detail || "—"],
      ["最近错误", b.error ? el("span", { class: "result err", text: b.error }) : "—"],
      ["启动时间", b.started_at || "—"]
    ]));
    var actions = el("div", { class: "bridge-actions" });
    var startBtn = el("button", {
      class: "btn primary small", type: "button", text: "启动" + bridgeLabel,
      disabled: b.state === "running" || b.state === "starting"
    });
    var stopBtn = el("button", {
      class: "btn danger small", type: "button", text: "停止",
      disabled: !(b.state === "running" || b.state === "starting" || b.state === "stopping")
    });
    startBtn.addEventListener("click", function () {
      startBtn.disabled = true;
      api("/api/bridge/start", {}).then(function () {
        toast(bridgeLabel + "已启动"); return loadStatus();
      }).catch(function (err) {
        toast(errList(err), true); return loadStatus();
      });
    });
    stopBtn.addEventListener("click", function () {
      stopBtn.disabled = true;
      api("/api/bridge/stop", {}).then(function () {
        toast(bridgeLabel + "已停止"); return loadStatus();
      }).catch(function (err) {
        toast(errList(err), true); return loadStatus();
      });
    });
    actions.appendChild(startBtn);
    actions.appendChild(stopBtn);
    bridgeCard.appendChild(actions);
    bridgeCard.appendChild(el("p", {
      class: "hint",
      text: "同一时间只托管一个平台（企业微信 / 飞书），可在「配置」页切换；同一个机器人只允许一个实例在线。"
    }));
    cards.appendChild(bridgeCard);

    // 最近事件
    var notices = data.notices || [];
    var ul = $("#status-notices");
    ul.innerHTML = "";
    if (!notices.length) {
      ul.appendChild(el("li", { class: "empty", text: "暂无事件" }));
    } else {
      notices.slice().reverse().forEach(function (n) {
        ul.appendChild(el("li", null, [
          el("span", { class: "time", text: n.time || "" }),
          el("span", { text: n.text || "" })
        ]));
      });
    }
  }

  function loadStatus() {
    return api("/api/status").then(renderStatus).catch(function (err) {
      var cards = $("#status-cards");
      if (cards) {
        cards.innerHTML = "";
        cards.appendChild(el("div", { class: "card" }, [
          el("h3", { text: "状态读取失败" }),
          el("p", { class: "result err", text: errList(err) })
        ]));
      }
    });
  }

  function initStatus() {
    var btn = $("#btn-refresh-status");
    if (btn) btn.addEventListener("click", function () { loadStatus(); });
    state.statusTimer = setInterval(function () {
      var panel = $("#panel-status");
      if (panel && panel.classList.contains("active") && !document.hidden) loadStatus();
    }, 8000);
  }

  // ---------------- 检查更新（Android 壳注入 app_ver） ----------------

  function queryParam(name) {
    var q = window.location.search || "";
    var m = new RegExp("[?&]" + name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "=([^&]*)").exec(q);
    if (!m) return "";
    try { return decodeURIComponent(m[1].replace(/\+/g, " ")); } catch (e) { return m[1]; }
  }

  function appRuntimeInfo() {
    var vc = parseInt(queryParam("app_ver"), 10);
    return {
      versionCode: (isFinite(vc) && vc > 0) ? vc : 0,
      versionName: queryParam("app_ver_name")
    };
  }

  function openExternalUrl(url) {
    if (!url) return;
    if (window.BitAndroid && typeof window.BitAndroid.openExternal === "function") {
      try { window.BitAndroid.openExternal(url); return; } catch (e) {}
    }
    var a = document.createElement("a");
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  }

  function initUpdateCheck() {
    var info = appRuntimeInfo();
    // 仅在 Android 壳里检查移动端更新；PC 浏览器没有 app_ver，不弹安装包提示。
    if (!info.versionCode) return;
    api("/api/update?version_code=" + encodeURIComponent(String(info.versionCode)))
      .then(function (data) {
        if (!data || !data.ok || !data.has_update || !data.latest) return;
        var latest = data.latest;
        try {
          if (window.sessionStorage.getItem("bit-update-dismissed")
              === String(latest.versionCode)) return;
        } catch (e) {}
        var banner = $("#update-banner");
        var titleEl = $("#update-title");
        var notesEl = $("#update-notes");
        var dlBtn = $("#btn-update-download");
        var mirrorBtn = $("#btn-update-mirror");
        var closeBtn = $("#btn-update-dismiss");
        if (!banner || !dlBtn) return;
        var title = "发现新版本 " + (latest.versionName || "");
        if (info.versionName) title += "（当前 " + info.versionName + "）";
        if (titleEl) titleEl.textContent = title;
        if (notesEl) notesEl.textContent = latest.notes || "点击下载最新安装包，安装后数据会保留。";
        var primary = latest.downloadUrl || latest.mirrorUrl || "";
        var mirror = latest.mirrorUrl || "";
        dlBtn.hidden = !primary;
        dlBtn.onclick = function () { openExternalUrl(primary); };
        if (mirrorBtn) {
          mirrorBtn.hidden = !mirror || mirror === primary;
          mirrorBtn.onclick = function () { openExternalUrl(mirror); };
        }
        if (closeBtn) {
          closeBtn.onclick = function () {
            banner.hidden = true;
            try {
              window.sessionStorage.setItem("bit-update-dismissed", String(latest.versionCode));
            } catch (e) {}
          };
        }
        banner.hidden = false;
      })
      .catch(function () {});
  }

  // ---------------- 启动 ----------------

  function initMarkdownLinks() {
    document.addEventListener("click", function (ev) {
      var node = ev.target;
      var a = null;
      while (node && node !== document) {
        if (node.nodeType === 1 && node.tagName === "A") { a = node; break; }
        if (node.nodeType === 1 && node.classList && node.classList.contains("md")) return;
        node = node.parentNode;
      }
      if (!a) return;
      var md = null;
      var p = a.parentNode;
      while (p && p !== document) {
        if (p.nodeType === 1 && p.classList && p.classList.contains("md")) { md = p; break; }
        p = p.parentNode;
      }
      if (!md) return;
      var href = a.getAttribute("href") || "";
      if (!/^https?:\/\//i.test(href)) { ev.preventDefault(); return; }
      ev.preventDefault();
      openExternalUrl(href);
    });
  }

  var androidCalRefresh = null;
  var androidCalGlobalsBound = false;

  function bindAndroidCalendarGlobals() {
    if (androidCalGlobalsBound) return;
    androidCalGlobalsBound = true;
    window.onBitCalendarPermission = function (status) {
      if (androidCalRefresh) androidCalRefresh();
      if (status === "granted") {
        toast("已获得日历权限");
      } else {
        toast("未获得日历权限，将改用日历编辑页");
      }
    };
    window.onBitCalendarStatus = function () {
      if (androidCalRefresh) androidCalRefresh();
    };
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && androidCalRefresh) androidCalRefresh();
    });
    window.addEventListener("focus", function () {
      if (androidCalRefresh) androidCalRefresh();
    });
  }

  // 渲染「本地权限」分区里的手机日历权限开关（Android 端可操作；PC 端只展示说明）
  function initAndroidCalendar() {
    var row = $("#android-calendar-row");
    if (!row) { androidCalRefresh = null; return; }
    var statusEl = $("#android-calendar-status");
    var cb = $("#android-calendar-toggle");
    var toggleText = $("#android-calendar-toggle-text");
    var bridge = window.BitAndroid;
    if (!bridge || typeof bridge.calendarPermissionStatus !== "function") {
      androidCalRefresh = null;
      cb.checked = false;
      cb.disabled = true;
      toggleText.textContent = "仅安卓端可用";
      statusEl.textContent = "仅在安卓 App 内可用：在比特 App 打开本页可授权手机日历权限。";
      return;
    }
    function refresh() {
      var current = "denied";
      try { current = String(bridge.calendarPermissionStatus() || "denied"); } catch (e) { current = "denied"; }
      if (current === "granted") {
        cb.checked = true;
        toggleText.textContent = "已开启";
        statusEl.textContent = "已授权：比特可直接把日程写入系统日历（后台静默、可删除）。点开关可前往系统设置关闭。";
      } else if (current === "partial") {
        cb.checked = false;
        toggleText.textContent = "未开启";
        statusEl.textContent = "日历权限不完整：需要同时允许读取和写入日历，点开关重新授权。";
      } else {
        cb.checked = false;
        toggleText.textContent = "未开启";
        statusEl.textContent = "未授权：设置日程时比特会打开系统日历编辑页，由你手动保存。";
      }
    }
    cb.addEventListener("change", function () {
      if (cb.checked) {
        // 试图开启：等系统授权结果回来后再刷新开关状态
        cb.checked = false;
        try { bridge.requestCalendarPermission(); } catch (e) {}
      } else {
        // 应用不能自行撤销已授予的运行时权限：保持开启状态，引导去系统设置关闭
        cb.checked = true;
        if (typeof bridge.openCalendarSettings === "function") {
          toast("请在系统设置中关闭比特的日历权限");
          try { bridge.openCalendarSettings(); } catch (e) {}
        } else {
          toast("请到系统设置 → 应用 → 比特 → 权限 中关闭日历权限");
        }
      }
    });
    androidCalRefresh = refresh;
    bindAndroidCalendarGlobals();
    refresh();
  }

  function init() {
    $all(".tab").forEach(function (t) {
      t.addEventListener("click", function () { switchTab(t.dataset.tab); });
    });
    initMarkdownLinks();
    initChat();
    initConfig();
    initTutorial();
    initImageViewer();
    initStatus();
    initUpdateCheck();
    loadConfig();
    loadStatus();
    loadVoiceConfig();
    window.addEventListener("resize", scheduleWideMathRecheck);
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) stopVoicePlayback(true);
    });
    window.addEventListener("pagehide", function () { stopVoicePlayback(true); });
    loadSessionList().then(function () {
      return loadSessionDetail(state.currentSessionId);
    }).catch(function () {});
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
