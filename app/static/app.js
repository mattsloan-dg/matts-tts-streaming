// Deepgram TTS Lab — browser client.
//
// Maps UI → one WebSocket per (encoding, sample_rate) combo. Per-combo state:
//   status, flushPending, audio byte buffer, last finalized WAV + AudioBuffer.
// Server-measured metrics (TTFB, time-to-32KB) arrive as JSON messages and
// are displayed alongside client-side progress bars.

const TARGET_BYTES = 32 * 1024;

const ui = {};
let voices = [];
let serverConfig = null;
const combos = new Map();
let audioCtx = null;
let lastConnectedSignature = null;

// ------------------------------------------------------------------ init

async function init() {
  cacheDom();
  await loadVoices();
  await loadConfig();
  renderVoiceSelect();
  renderEncodingGroup();
  renderSampleRateGroup();
  wireEvents();
  updateDirtyState();
  // Auto-connect with default voice + linear16/24000.
  connectAll();
}

function cacheDom() {
  ui.voiceSelect = document.getElementById("voice-select");
  ui.encodingGroup = document.getElementById("encoding-group");
  ui.sampleRateGroup = document.getElementById("sample-rate-group");
  ui.btnConnect = document.getElementById("btn-connect");
  ui.btnReconnect = document.getElementById("btn-reconnect");
  ui.btnDisconnect = document.getElementById("btn-disconnect");
  ui.btnSpeak = document.getElementById("btn-speak");
  ui.btnFlush = document.getElementById("btn-flush");
  ui.textInput = document.getElementById("text-input");
  ui.chunkToggle = document.getElementById("chunk-toggle");
  ui.chunkDelayWrap = document.getElementById("chunk-delay-wrap");
  ui.chunkDelay = document.getElementById("chunk-delay");
  ui.combosGrid = document.getElementById("combos-grid");
  ui.noCombosHint = document.getElementById("no-combos-hint");
  ui.comboCount = document.getElementById("combo-count");
  ui.dirtyIndicator = document.getElementById("dirty-indicator");
  ui.globalStatus = document.getElementById("global-status");
}

async function loadVoices() {
  const res = await fetch("/api/voices");
  if (!res.ok) throw new Error("Failed to load voices");
  voices = await res.json();
}

async function loadConfig() {
  const res = await fetch("/api/config");
  if (!res.ok) throw new Error("Failed to load config");
  serverConfig = await res.json();
}

function renderVoiceSelect() {
  // Group by architecture using optgroups for readability.
  const groups = { "aura-2": [], aura: [] };
  voices.forEach((v) => {
    if (groups[v.architecture]) groups[v.architecture].push(v);
  });
  const labels = { "aura-2": "Aura-2 (newer)", aura: "Aura" };
  ["aura-2", "aura"].forEach((arch) => {
    if (!groups[arch].length) return;
    const optgroup = document.createElement("optgroup");
    optgroup.label = labels[arch];
    groups[arch].forEach((v) => {
      const option = document.createElement("option");
      option.value = v.canonical_name;
      const lang = v.language_tag || v.language || "";
      option.textContent = `${v.display_name} — ${lang} (${v.canonical_name})`;
      optgroup.appendChild(option);
    });
    ui.voiceSelect.appendChild(optgroup);
  });
  const preferred = voices.find((v) => v.canonical_name === "aura-2-thalia-en");
  ui.voiceSelect.value = preferred ? preferred.canonical_name : voices[0]?.canonical_name || "";
}

function renderEncodingGroup() {
  serverConfig.encodings.forEach((enc) => {
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = enc;
    input.className = "encoding-check";
    if (enc === serverConfig.default_encoding) input.checked = true;
    const span = document.createElement("span");
    span.textContent = enc;
    label.append(input, span);
    ui.encodingGroup.appendChild(label);
  });
}

function renderSampleRateGroup() {
  serverConfig.sample_rates.forEach((rate) => {
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = String(rate);
    input.className = "sample-rate-check";
    if (rate === serverConfig.default_sample_rate) input.checked = true;
    const span = document.createElement("span");
    span.textContent = String(rate);
    label.append(input, span);
    ui.sampleRateGroup.appendChild(label);
  });
}

function wireEvents() {
  ui.btnConnect.addEventListener("click", async () => {
    await ensureAudioContext();
    connectAll();
  });
  ui.btnReconnect.addEventListener("click", async () => {
    await ensureAudioContext();
    disconnectAll();
    connectAll();
  });
  ui.btnDisconnect.addEventListener("click", () => {
    disconnectAll();
  });
  ui.btnSpeak.addEventListener("click", async () => {
    await ensureAudioContext();
    speakAll();
  });
  ui.btnFlush.addEventListener("click", async () => {
    await ensureAudioContext();
    flushAll();
  });
  ui.chunkToggle.addEventListener("change", () => {
    ui.chunkDelayWrap.hidden = !ui.chunkToggle.checked;
  });
  ui.voiceSelect.addEventListener("change", updateDirtyState);
  ui.encodingGroup.addEventListener("change", updateDirtyState);
  ui.sampleRateGroup.addEventListener("change", updateDirtyState);
}

async function ensureAudioContext() {
  if (!audioCtx) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    audioCtx = new Ctx();
  }
  if (audioCtx.state === "suspended") {
    try {
      await audioCtx.resume();
    } catch (err) {
      console.warn("AudioContext resume failed:", err);
    }
  }
}

// ------------------------------------------------------------- selection

function getSelectedEncodings() {
  return Array.from(document.querySelectorAll(".encoding-check:checked")).map((c) => c.value);
}

function getSelectedSampleRates() {
  return Array.from(document.querySelectorAll(".sample-rate-check:checked")).map((c) =>
    parseInt(c.value, 10),
  );
}

function getSelectedCombos() {
  const encodings = getSelectedEncodings();
  const rates = getSelectedSampleRates();
  const out = [];
  encodings.forEach((enc) => {
    rates.forEach((rate) => {
      out.push({ encoding: enc, sample_rate: rate, id: `${enc}_${rate}` });
    });
  });
  return out;
}

function currentSignature() {
  return JSON.stringify({
    voice: ui.voiceSelect.value,
    combos: getSelectedCombos()
      .map((c) => c.id)
      .sort(),
  });
}

function updateDirtyState() {
  const isConnected = combos.size > 0;
  if (!isConnected) {
    ui.btnConnect.hidden = false;
    ui.btnReconnect.hidden = true;
    ui.btnDisconnect.disabled = true;
    ui.dirtyIndicator.hidden = true;
    return;
  }
  const dirty = currentSignature() !== lastConnectedSignature;
  ui.btnConnect.hidden = true;
  ui.btnReconnect.hidden = !dirty;
  ui.btnDisconnect.disabled = false;
  ui.dirtyIndicator.hidden = !dirty;
}

// --------------------------------------------------- combo / connection

function connectAll() {
  disconnectAll();
  const voice = ui.voiceSelect.value;
  if (!voice) {
    setGlobalStatus("No voice selected", "error");
    return;
  }
  const selected = getSelectedCombos();
  if (selected.length === 0) {
    setGlobalStatus("Select at least one encoding and sample rate", "error");
    return;
  }
  ui.noCombosHint.hidden = true;
  ui.combosGrid.innerHTML = "";
  selected.forEach((combo) => {
    const state = createComboState(voice, combo);
    combos.set(combo.id, state);
    ui.combosGrid.appendChild(state.card);
    openSocket(state);
  });
  lastConnectedSignature = currentSignature();
  updateDirtyState();
  updateComboCount();
  updateButtonStates();
  setGlobalStatus(`Connecting ${selected.length} combo${selected.length > 1 ? "s" : ""}`, "connecting");
}

function disconnectAll() {
  combos.forEach((state) => {
    try {
      state.ws?.close();
    } catch (_) {
      /* ignore */
    }
    if (state.lastWav?.url) URL.revokeObjectURL(state.lastWav.url);
  });
  combos.clear();
  ui.combosGrid.innerHTML = "";
  lastConnectedSignature = null;
  updateComboCount();
  updateButtonStates();
  updateDirtyState();
  ui.noCombosHint.hidden = false;
  setGlobalStatus("Idle", "idle");
}

function updateComboCount() {
  ui.comboCount.textContent = combos.size > 0 ? `${combos.size} active` : "";
}

function updateButtonStates() {
  const activeStates = ["connected", "receiving", "done"];
  const anyActive = [...combos.values()].some(
    (s) => s.ws && s.ws.readyState === WebSocket.OPEN && activeStates.includes(s.status),
  );
  ui.btnSpeak.disabled = !anyActive;
  const flushApplicable = anyActive && [...combos.values()].some((s) => s.flushPending);
  ui.btnFlush.disabled = !flushApplicable;
}

function createComboState(voice, combo) {
  const card = buildCard(voice, combo);
  return {
    id: combo.id,
    voice,
    encoding: combo.encoding,
    sample_rate: combo.sample_rate,
    ws: null,
    status: "connecting",
    card,
    el: extractCardElements(card),
    buffer: [],
    totalBytes: 0,
    flushPending: false,
    lastWav: null,
  };
}

function buildCard(voice, combo) {
  const card = document.createElement("div");
  card.className = "combo-card";
  card.dataset.comboId = combo.id;
  card.innerHTML = `
    <div class="combo-header">
      <div>
        <div class="combo-title">${combo.encoding} @ ${combo.sample_rate} Hz</div>
        <div class="combo-sub">${escapeHtml(voice)}</div>
      </div>
      <span class="status-pill status-connecting js-status">Connecting</span>
    </div>
    <div class="metric-grid">
      <div class="label">TTFB</div><div class="value js-ttfb">—</div>
      <div class="label">Time to 32KB</div><div class="value js-time32">—</div>
      <div class="label">Bytes</div><div class="value js-bytes">0</div>
      <div class="label">Data rate</div><div class="value js-rate">—</div>
    </div>
    <div class="request-id-row">
      <span class="label">Request ID</span>
      <span class="value mono js-request-id" title="Click to copy">—</span>
    </div>
    <div class="progress-row">
      <div class="progress-label"><span>Progress to 32KB</span><span class="js-pct">0%</span></div>
      <div class="progress-track"><div class="progress-fill js-progress-fill"></div></div>
    </div>
    <div class="progress-row">
      <div class="progress-label"><span>Buffer</span><span class="js-buffer-label">0 KB</span></div>
      <div class="buffer-track"><div class="buffer-fill js-buffer-fill"></div></div>
    </div>
    <div class="playback-row" hidden>
      <button class="play-btn">▶ Play</button>
      <a class="download" download>Download WAV</a>
    </div>
    <div class="error-line js-error" hidden></div>
  `;
  return card;
}

function extractCardElements(card) {
  return {
    status: card.querySelector(".js-status"),
    ttfb: card.querySelector(".js-ttfb"),
    time32: card.querySelector(".js-time32"),
    bytes: card.querySelector(".js-bytes"),
    rate: card.querySelector(".js-rate"),
    progressFill: card.querySelector(".js-progress-fill"),
    pct: card.querySelector(".js-pct"),
    bufferFill: card.querySelector(".js-buffer-fill"),
    bufferLabel: card.querySelector(".js-buffer-label"),
    playbackRow: card.querySelector(".playback-row"),
    playBtn: card.querySelector(".play-btn"),
    download: card.querySelector(".download"),
    error: card.querySelector(".js-error"),
    requestId: card.querySelector(".js-request-id"),
  };
}

function setComboStatus(state, statusKey, displayText) {
  state.status = statusKey;
  state.el.status.textContent = displayText;
  state.el.status.className = `status-pill status-${statusKey} js-status`;
}

function setComboError(state, message) {
  state.el.error.hidden = false;
  state.el.error.textContent = message;
}

function escapeHtml(str) {
  return str.replace(/[&<>"']/g, (ch) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch],
  );
}

function openSocket(state) {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const qs = new URLSearchParams({
    model: state.voice,
    encoding: state.encoding,
    sample_rate: String(state.sample_rate),
  });
  const url = `${proto}//${location.host}/ws/tts?${qs.toString()}`;
  const ws = new WebSocket(url);
  ws.binaryType = "arraybuffer";
  state.ws = ws;
  setComboStatus(state, "connecting", "Connecting");

  ws.addEventListener("message", (ev) => {
    if (typeof ev.data === "string") {
      try {
        handleControl(state, JSON.parse(ev.data));
      } catch (err) {
        console.error("Bad JSON from backend:", err);
      }
    } else {
      handleBinary(state, ev.data);
    }
  });

  ws.addEventListener("close", () => {
    if (state.status !== "error") {
      setComboStatus(state, "idle", "Closed");
    }
    state.ws = null;
    updateButtonStates();
  });

  ws.addEventListener("error", () => {
    setComboStatus(state, "error", "Error");
    setComboError(state, "WebSocket error");
    updateButtonStates();
  });
}

function handleBinary(state, arrayBuffer) {
  const chunk = new Uint8Array(arrayBuffer);
  state.buffer.push(chunk);
  state.totalBytes += chunk.byteLength;
  state.el.bytes.textContent = state.totalBytes.toLocaleString();

  const pct = Math.min(100, (state.totalBytes / TARGET_BYTES) * 100);
  state.el.progressFill.style.width = pct.toFixed(1) + "%";
  state.el.pct.textContent = pct.toFixed(0) + "%";

  // Buffer bar saturates at 2× the target so bursts beyond 32KB still visible.
  const bufPct = Math.min(100, (state.totalBytes / (TARGET_BYTES * 2)) * 100);
  state.el.bufferFill.style.width = bufPct.toFixed(1) + "%";
  state.el.bufferLabel.textContent = (state.totalBytes / 1024).toFixed(1) + " KB";
}

function handleControl(state, msg) {
  switch (msg.type) {
    case "connected":
      setComboStatus(state, "connected", "Ready");
      updateButtonStates();
      break;

    case "speak_sent":
      setComboStatus(state, "receiving", "Receiving");
      updateButtonStates();
      break;

    case "flush_sent":
      // UI already reflects optimistic state from flushAll().
      break;

    case "first_byte": {
      const v = msg.ttfb_from_first_speak_ms;
      if (typeof v === "number") {
        state.el.ttfb.textContent = `${v.toFixed(1)} ms`;
        state.el.ttfb.classList.add("highlight");
      }
      break;
    }

    case "target_reached":
      if (typeof msg.elapsed_ms === "number") {
        state.el.time32.textContent = `${msg.elapsed_ms.toFixed(1)} ms`;
        state.el.time32.classList.add("highlight");
      }
      break;

    case "flushed":
      finalizeCycle(state, msg.summary || {});
      state.flushPending = false;
      setComboStatus(state, "done", "Done");
      updateButtonStates();
      break;

    case "cleared":
      resetCycle(state);
      break;

    case "metadata":
      if (msg.request_id) {
        state.el.requestId.textContent = msg.request_id;
        state.el.requestId.classList.add("is-set");
        state.el.requestId.onclick = () => copyToClipboard(msg.request_id, state.el.requestId);
      }
      break;

    case "warning":
      setComboError(state, msg.description || "Warning");
      break;

    case "error":
      setComboStatus(state, "error", "Error");
      setComboError(state, msg.description || "Error");
      state.flushPending = false;
      updateButtonStates();
      break;
  }
}

function resetCycle(state) {
  state.buffer = [];
  state.totalBytes = 0;
  state.el.ttfb.textContent = "—";
  state.el.ttfb.classList.remove("highlight");
  state.el.time32.textContent = "—";
  state.el.time32.classList.remove("highlight");
  state.el.bytes.textContent = "0";
  state.el.rate.textContent = "—";
  state.el.progressFill.style.width = "0%";
  state.el.pct.textContent = "0%";
  state.el.bufferFill.style.width = "0%";
  state.el.bufferLabel.textContent = "0 KB";
  state.el.error.hidden = true;
  state.el.playbackRow.hidden = true;
  if (state.lastWav?.url) {
    URL.revokeObjectURL(state.lastWav.url);
  }
  state.lastWav = null;
}

function finalizeCycle(state, summary) {
  const combined = concatChunks(state.buffer, state.totalBytes);
  if (combined.byteLength === 0) return;

  let wavBlob;
  try {
    wavBlob = wrapWav(combined, state.encoding, state.sample_rate);
  } catch (err) {
    setComboError(state, `WAV encoding failed: ${err.message}`);
    return;
  }
  const url = URL.createObjectURL(wavBlob);
  state.el.download.href = url;
  state.el.download.download = `${state.voice}_${state.encoding}_${state.sample_rate}.wav`;

  let audioBuffer = null;
  try {
    audioBuffer = decodeToAudioBuffer(combined, state.encoding, state.sample_rate);
  } catch (err) {
    console.warn("decodeToAudioBuffer failed", err);
  }

  state.lastWav = { blob: wavBlob, url, audioBuffer };
  state.el.playbackRow.hidden = false;
  state.el.playBtn.onclick = () => {
    if (state.lastWav?.audioBuffer) playAudioBuffer(state.lastWav.audioBuffer);
  };

  if (typeof summary.data_rate_kbps === "number") {
    state.el.rate.textContent = `${summary.data_rate_kbps.toFixed(1)} KB/s`;
  }
  if (typeof summary.time_to_32kb_ms === "number") {
    state.el.time32.textContent = `${summary.time_to_32kb_ms.toFixed(1)} ms`;
    state.el.time32.classList.add("highlight");
  }

  // Auto-play only when exactly one combo is active this session.
  if (combos.size === 1 && audioBuffer) {
    playAudioBuffer(audioBuffer);
  }
}

function concatChunks(chunks, total) {
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

function playAudioBuffer(audioBuffer) {
  if (!audioCtx) return;
  const source = audioCtx.createBufferSource();
  source.buffer = audioBuffer;
  source.connect(audioCtx.destination);
  source.start();
}

// --------------------------------------------------------- speak / flush

function speakAll() {
  const text = ui.textInput.value;
  if (!text) return;

  // A "new cycle" begins when no combo currently has a pending flush.
  const newCycle = ![...combos.values()].some((s) => s.flushPending);
  if (newCycle) {
    combos.forEach((s) => {
      if (s.status !== "error") resetCycle(s);
    });
  }

  const chunked = ui.chunkToggle.checked;
  if (!chunked) {
    broadcast({ action: "speak", text });
  } else {
    const delay = Math.max(0, parseInt(ui.chunkDelay.value, 10) || 0);
    const parts = text.match(/\S+\s*/g) || [];
    sendChunks(parts, delay);
  }

  combos.forEach((s) => {
    if (s.status !== "error") s.flushPending = true;
  });
  updateButtonStates();
}

async function sendChunks(parts, delay) {
  for (let i = 0; i < parts.length; i++) {
    broadcast({ action: "speak", text: parts[i] });
    if (i < parts.length - 1 && delay > 0) await sleep(delay);
  }
}

function flushAll() {
  broadcast({ action: "flush" });
  combos.forEach((s) => {
    s.flushPending = false;
  });
  updateButtonStates();
}

function broadcast(msg) {
  const payload = JSON.stringify(msg);
  combos.forEach((state) => {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      try {
        state.ws.send(payload);
      } catch (err) {
        console.warn("Failed to send to combo", state.id, err);
      }
    }
  });
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

// ------------------------------------------------------- WAV / codecs

function wrapWav(bytes, encoding, sampleRate) {
  const numChannels = 1;
  let fmtTag;
  let bitsPerSample;
  if (encoding === "linear16") {
    fmtTag = 1;
    bitsPerSample = 16;
  } else if (encoding === "mulaw") {
    fmtTag = 7;
    bitsPerSample = 8;
  } else if (encoding === "alaw") {
    fmtTag = 6;
    bitsPerSample = 8;
  } else {
    throw new Error(`Unknown encoding: ${encoding}`);
  }
  const blockAlign = numChannels * (bitsPerSample / 8);
  const byteRate = sampleRate * blockAlign;
  const dataSize = bytes.byteLength;
  const headerSize = 44;
  const buffer = new ArrayBuffer(headerSize + dataSize);
  const view = new DataView(buffer);
  writeString(view, 0, "RIFF");
  view.setUint32(4, 36 + dataSize, true);
  writeString(view, 8, "WAVE");
  writeString(view, 12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, fmtTag, true);
  view.setUint16(22, numChannels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, byteRate, true);
  view.setUint16(32, blockAlign, true);
  view.setUint16(34, bitsPerSample, true);
  writeString(view, 36, "data");
  view.setUint32(40, dataSize, true);
  new Uint8Array(buffer, 44).set(bytes);
  return new Blob([buffer], { type: "audio/wav" });
}

function writeString(view, offset, str) {
  for (let i = 0; i < str.length; i++) view.setUint8(offset + i, str.charCodeAt(i));
}

function decodeToAudioBuffer(bytes, encoding, sampleRate) {
  if (!audioCtx) {
    throw new Error("AudioContext not initialized");
  }
  let float32;
  if (encoding === "linear16") {
    const sampleCount = Math.floor(bytes.byteLength / 2);
    const pcm16 = new Int16Array(bytes.buffer, bytes.byteOffset, sampleCount);
    float32 = new Float32Array(sampleCount);
    for (let i = 0; i < sampleCount; i++) float32[i] = pcm16[i] / 32768;
  } else if (encoding === "mulaw") {
    float32 = new Float32Array(bytes.byteLength);
    for (let i = 0; i < bytes.byteLength; i++) float32[i] = mulawDecode(bytes[i]) / 32768;
  } else if (encoding === "alaw") {
    float32 = new Float32Array(bytes.byteLength);
    for (let i = 0; i < bytes.byteLength; i++) float32[i] = alawDecode(bytes[i]) / 32768;
  } else {
    throw new Error(`Unknown encoding: ${encoding}`);
  }
  const audioBuffer = audioCtx.createBuffer(1, float32.length, sampleRate);
  audioBuffer.copyToChannel(float32, 0);
  return audioBuffer;
}

function mulawDecode(byte) {
  byte = ~byte & 0xff;
  const sign = byte & 0x80;
  const exponent = (byte >> 4) & 0x07;
  const mantissa = byte & 0x0f;
  let sample = ((mantissa << 3) + 0x84) << exponent;
  sample -= 0x84;
  return sign ? -sample : sample;
}

function alawDecode(byte) {
  byte ^= 0x55;
  const sign = byte & 0x80;
  const exponent = (byte >> 4) & 0x07;
  const mantissa = byte & 0x0f;
  let sample;
  if (exponent === 0) {
    sample = (mantissa << 4) + 8;
  } else {
    sample = ((mantissa << 4) + 0x108) << (exponent - 1);
  }
  return sign ? -sample : sample;
}

// ---------------------------------------------------------------- misc

function setGlobalStatus(text, cls) {
  ui.globalStatus.textContent = text;
  ui.globalStatus.className = `status-pill status-${cls}`;
}

function copyToClipboard(text, el) {
  const flash = () => {
    if (!el) return;
    const prev = el.textContent;
    el.textContent = "Copied!";
    setTimeout(() => {
      el.textContent = prev;
    }, 900);
  };
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(text).then(flash).catch(() => {});
  }
}

init().catch((err) => {
  console.error(err);
  document.body.innerHTML =
    `<pre style="color:#f85149;padding:24px;font-family:monospace;">${err.stack || err}</pre>`;
});
