#!/usr/bin/env python3
"""Local Meeting Copilot — Real-time meeting notes, Q&A talking points, and summaries powered by local Qwen 4."""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = os.environ.get("MEETING_HOST", "0.0.0.0")
PORT = int(os.environ.get("MEETING_PORT", "3995"))
UPSTREAM = os.environ.get("MEETING_UPSTREAM", "http://127.0.0.1:3982")
HUB_SPEED = os.environ.get("MEETING_HUB_SPEED", "http://127.0.0.1:11434/api/speed")
MODEL_ALIAS = os.environ.get("MEETING_MODEL", "Qwen4-35B-A3B-Uncensored-AD-Q4_K_M")
AGY_BIN = os.environ.get("AGY_BIN", str(Path.home() / ".local/bin/agy"))
GEMINI_MODELS = {
    "gemini-fast": "Gemini Hydrogen (Low)",
    "gemini-med": "Gemini Hydrogen (Medium)",
    "gemini-helium": "Gemini Helium (Low)",
}
NOTES_DIR = Path(os.environ.get("MEETING_NOTES_DIR", str(Path.home() / "agent-workspace/meeting-notes")))
NOTES_DIR.mkdir(parents=True, exist_ok=True)

MODE_PROMPTS = {
    "answer": (
        "You are a concise, executive-level Meeting Copilot. Give the user sharp, confident talking points "
        "they can say aloud RIGHT NOW in a group call. Start with a 1-sentence direct answer, followed by "
        "2-4 crisp bullet points grounded in the user's context/projects. Keep it scannable and under 120 words."
    ),
    "deep": (
        "You are a senior Staff Engineer / Lead advisor. Provide a clear, technically accurate explanation "
        "with concrete trade-offs, architecture details, risks, and short code/example if relevant. Keep it well structured."
    ),
    "followup": (
        "Suggest exactly 3 smart, high-impact clarifying or strategic questions the user can ask in the meeting "
        "to demonstrate ownership, risk awareness, and leadership. One short line + 1-line rationale each."
    ),
    "risk": (
        "Draft a calm, diplomatic, senior-level response that calls out scope/timeline/technical risks constructively "
        "and proposes a concrete mitigation + next step. Under 100 words, ready to say aloud."
    ),
    "summary": (
        "Summarize the meeting transcript into clean Markdown ready to share in Slack/email:\n"
        "## TL;DR\n## Key Decisions\n## Action Items (Owner — Deliverable — Due)\n## Open Risks / Questions"
    ),
}


HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#080c14">
<title>Meeting Copilot · Local Qwen 4</title>
<style>
  :root {
    --bg: #080c14; --panel: #0f1624; --card: #151e30; --card2: #1b273e;
    --border: rgba(148, 163, 184, 0.16); --text: #f1f5f9; --muted: #94a3b8;
    --accent: #38bdf8; --ok: #22c55e; --warn: #f59e0b; --bad: #ef4444; --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; height: 100%; height: 100dvh;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  }
  .app { display: flex; flex-direction: column; height: 100dvh; }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px 16px; background: var(--panel); border-bottom: 1px solid var(--border); flex-shrink: 0;
  }
  .brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .brand h1 { margin: 0; font-size: 15.5px; font-weight: 700; white-space: nowrap; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--warn); box-shadow: 0 0 8px var(--warn); flex-shrink: 0; }
  .dot.ok { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
  .dot.busy { background: var(--accent); box-shadow: 0 0 8px var(--accent); }
  .dot.err { background: var(--bad); box-shadow: 0 0 8px var(--bad); }
  .status-sub { font-size: 11.5px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .hdr-actions { display: flex; align-items: center; gap: 7px; flex-shrink: 0; }
  .pill {
    font-size: 11.5px; font-weight: 700; padding: 4px 9px; border-radius: 999px;
    background: rgba(56,189,248,0.12); color: var(--accent); border: 1px solid rgba(56,189,248,0.28);
    font-variant-numeric: tabular-nums;
  }
  .pill.warn { color: var(--warn); background: rgba(245,158,11,0.12); border-color: rgba(245,158,11,0.3); }
  button {
    font-family: inherit; cursor: pointer; border-radius: 9px; font-weight: 600;
    border: 1px solid var(--border); background: var(--card); color: var(--text); padding: 6px 11px; font-size: 12px;
    transition: background .12s, border-color .12s;
  }
  button:hover { background: var(--card2); border-color: rgba(148,163,184,0.32); }
  button.primary { background: #2563eb; border-color: #2563eb; color: #fff; }
  button.primary:hover { background: #1d4ed8; }
  button.rec { background: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.45); color: #fca5a5; }
  button.rec.on { background: var(--bad); border-color: var(--bad); color: #fff; animation: pulse 1.5s infinite; }
  button.green { background: rgba(34,197,94,0.15); border-color: rgba(34,197,94,0.38); color: #86efac; }
  @keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.78} }

  .banner {
    display: none; padding: 7px 16px; background: rgba(245,158,11,0.12);
    border-bottom: 1px solid rgba(245,158,11,0.3); color: #fde68a; font-size: 12px;
  }
  .grid {
    flex: 1; display: grid; grid-template-columns: 380px 1fr; gap: 0; min-height: 0;
  }
  @media (max-width: 860px) {
    .grid { grid-template-columns: 1fr; grid-template-rows: 42% 58%; }
  }
  .col {
    display: flex; flex-direction: column; min-height: 0; overflow: hidden;
  }
  .col-left { border-right: 1px solid var(--border); background: #0b111d; }
  .section-hdr {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 9px 12px; border-bottom: 1px solid var(--border); font-size: 12px; font-weight: 700; color: var(--muted);
    background: rgba(15,22,36,0.7); flex-shrink: 0;
  }
  .controls-row {
    display: flex; flex-wrap: wrap; align-items: center; gap: 6px; padding: 8px 12px;
    border-bottom: 1px solid var(--border); background: var(--panel); flex-shrink: 0;
  }
  .toggle {
    display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; color: var(--muted); margin-left: auto; cursor: pointer;
  }
  .transcript {
    flex: 1; overflow-y: auto; padding: 10px 12px; display: flex; flex-direction: column; gap: 8px;
  }
  .tline {
    padding: 7px 10px; border-radius: 10px; background: var(--card); border: 1px solid var(--border);
    font-size: 13px; line-height: 1.42;
  }
  .tline.question { border-color: rgba(56,189,248,0.45); background: rgba(56,189,248,0.08); }
  .tline .meta { display: flex; justify-content: space-between; font-size: 10.5px; color: var(--muted); margin-bottom: 3px; }
  .interim { font-size: 12.5px; color: var(--accent); font-style: italic; padding: 4px 12px; min-height: 22px; flex-shrink: 0; }
  .ctx-box {
    border-top: 1px solid var(--border); padding: 8px 12px; background: var(--panel); flex-shrink: 0;
  }
  details summary { cursor: pointer; font-size: 12px; font-weight: 700; color: var(--accent); user-select: none; }
  .ctx-box textarea {
    width: 100%; margin-top: 7px; height: 92px; resize: vertical;
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 9px; padding: 8px 10px; font-size: 12px; font-family: inherit;
  }

  .answers {
    flex: 1; overflow-y: auto; padding: 12px 14px; display: flex; flex-direction: column; gap: 11px;
  }
  .empty {
    margin: auto; max-width: 520px; text-align: center; color: var(--muted); padding: 20px;
  }
  .empty h2 { color: var(--text); margin: 0 0 8px; font-size: 19px; }
  .empty p { font-size: 13px; line-height: 1.5; margin: 0; }
  .acard {
    background: var(--card); border: 1px solid var(--border); border-radius: 13px; overflow: hidden;
  }
  .acard-hdr {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 7px 12px; background: rgba(15,22,36,0.78); border-bottom: 1px solid var(--border);
    font-size: 11.5px;
  }
  .badge {
    font-weight: 700; padding: 2px 7px; border-radius: 999px; font-size: 10.5px;
    background: rgba(167,139,250,0.16); color: var(--purple); border: 1px solid rgba(167,139,250,0.35);
  }
  .badge.answer { background: rgba(34,197,94,0.16); color: #86efac; border-color: rgba(34,197,94,0.35); }
  .badge.risk { background: rgba(245,158,11,0.16); color: #fde68a; border-color: rgba(245,158,11,0.35); }
  .badge.summary { background: rgba(56,189,248,0.16); color: var(--accent); border-color: rgba(56,189,248,0.35); }
  .aq { color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
  .acard-body {
    padding: 12px 14px; font-size: 14.5px; line-height: 1.55; white-space: pre-wrap; word-wrap: break-word;
  }
  .acard-body code {
    background: rgba(148,163,184,0.16); padding: 1px 5px; border-radius: 5px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px;
  }
  .acard-body pre {
    background: #070b14; border: 1px solid var(--border); border-radius: 9px; padding: 10px 12px;
    overflow-x: auto; font-size: 12px; margin: 8px 0; white-space: pre;
  }
  .acard-foot {
    display: flex; align-items: center; justify-content: space-between; padding: 6px 12px;
    border-top: 1px solid var(--border); font-size: 11px; color: var(--muted);
  }

  .composer {
    border-top: 1px solid var(--border); background: var(--panel); padding: 10px 14px; flex-shrink: 0;
  }
  .quick-btns { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
  .input-row { display: flex; gap: 8px; align-items: flex-end; }
  .input-row textarea {
    flex: 1; min-height: 44px; max-height: 120px; resize: none;
    background: var(--card); color: var(--text); border: 1px solid var(--border);
    border-radius: 12px; padding: 10px 12px; font-size: 14.5px; font-family: inherit; outline: none;
  }
  .input-row textarea:focus { border-color: var(--accent); }
  .input-row button { height: 44px; padding: 0 16px; }
  .cursor { display: inline-block; width: 7px; height: 13px; background: var(--accent); margin-left: 2px; vertical-align: middle; animation: blink 1s infinite; }
  @keyframes blink { 0%,49%{opacity:1} 50%,100%{opacity:0} }
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="brand">
      <span class="dot" id="dot"></span>
      <div>
        <h1>Meeting Copilot</h1>
        <div class="status-sub" id="statusSub">Connecting to local Qwen 4…</div>
      </div>
    </div>
    <div class="hdr-actions">
      <select id="engineSel" style="background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:9px;padding:5px 8px;font-size:11.5px;font-weight:600;">
        <option value="gemini-fast" selected>Gemini Hydrogen (Fast)</option>
        <option value="gemini-med">Gemini Hydrogen (Med)</option>
        <option value="gemini-helium">Gemini Helium (Low)</option>
        <option value="local">Local Qwen 4</option>
      </select>
      <span class="pill" id="speedPill">Gemini Ready</span>
      <button id="saveBtn">Save Notes</button>
      <button id="clearBtn">New Call</button>
    </div>
  </header>

  <div class="banner" id="warnBanner"></div>

  <div class="grid">
    <section class="col col-left">
      <div class="section-hdr">
        <span>LIVE TRANSCRIPT</span>
        <span id="lineCount">0 lines</span>
      </div>
      <div class="controls-row">
        <button class="rec" id="micBtn">● Start Mic</button>
        <button id="addLineBtn">+ Add Note</button>
        <label class="toggle" title="Auto-answer when a question is spoken">
          <input type="checkbox" id="autoAns" checked> Auto-answer ?
        </label>
      </div>
      <div class="transcript" id="transcript"></div>
      <div class="interim" id="interim"></div>
      <div class="ctx-box">
        <details id="ctxDetails">
          <summary>Your Role, Projects &amp; Meeting Context (grounds every answer)</summary>
          <textarea id="ctxInput" placeholder="e.g., Role: Senior Security Engineer. Current Q4 project: API gateway migration (95% done, launch Friday). Manager cares about reliability, timeline, and measurable impact. Key metrics: p99 latency -40%, 0 P1 incidents."></textarea>
        </details>
      </div>
    </section>

    <section class="col">
      <div class="section-hdr">
        <span>TALKING POINTS &amp; ANSWERS</span>
        <span id="ansCount">Ready</span>
      </div>
      <div class="answers" id="answers">
        <div class="empty" id="emptyState">
          <h2>Run your meetings with clarity</h2>
          <p>Start the mic (or paste a question from your call) to get crisp, grounded talking points powered 100% locally by your <b>Qwen 4</b>.<br><br>Use the buttons below for instant <b>Answer Now</b>, <b>Deep Dive</b>, <b>Smart Follow-ups</b>, <b>Risk Pushback</b>, or a share-ready <b>Meeting Summary</b>.</p>
        </div>
      </div>
      <div class="composer">
        <div class="quick-btns">
          <button class="green" data-mode="answer">⚡ Answer Now</button>
          <button data-mode="deep">🔍 Deep Dive</button>
          <button data-mode="followup">💡 3 Smart Questions</button>
          <button data-mode="risk">🛡 Call Out Risk</button>
          <button data-mode="summary">📝 Summarize Call</button>
        </div>
        <div class="input-row">
          <textarea id="qInput" rows="1" placeholder="Type or paste a question asked in the meeting…"></textarea>
          <button class="primary" id="askBtn">Answer</button>
        </div>
      </div>
    </section>
  </div>
</div>

<script>
const S = {
  transcript: JSON.parse(localStorage.getItem('mc_transcript') || '[]'),
  answers: JSON.parse(localStorage.getItem('mc_answers') || '[]'),
  rec: null,
  listening: false,
  busy: false,
  controller: null,
  lastAutoQ: '',
};

const dotEl = document.getElementById('dot');
const statusSub = document.getElementById('statusSub');
const speedPill = document.getElementById('speedPill');
const warnBanner = document.getElementById('warnBanner');
const engineSel = document.getElementById('engineSel');
engineSel.value = localStorage.getItem('mc_engine') || 'gemini-fast';
engineSel.addEventListener('change', () => { localStorage.setItem('mc_engine', engineSel.value); checkHealth(); });
const micBtn = document.getElementById('micBtn');
const autoAns = document.getElementById('autoAns');
const transcriptEl = document.getElementById('transcript');
const interimEl = document.getElementById('interim');
const lineCount = document.getElementById('lineCount');
const ctxInput = document.getElementById('ctxInput');
const answersEl = document.getElementById('answers');
const emptyState = document.getElementById('emptyState');
const ansCount = document.getElementById('ansCount');
const qInput = document.getElementById('qInput');
const askBtn = document.getElementById('askBtn');

ctxInput.value = localStorage.getItem('mc_context') || '';
ctxInput.addEventListener('input', () => localStorage.setItem('mc_context', ctxInput.value));

function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtMd(text) {
  const parts = String(text).split(/(```[\w-]*\n[\s\S]*?(?:```|$))/g);
  return parts.map(p => {
    if (p.startsWith('```')) {
      const m = p.match(/^```[\w-]*\n([\s\S]*?)(```)?$/);
      return `<pre>${esc(m ? m[1] : p)}</pre>`;
    }
    return esc(p)
      .replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>')
      .replace(/`([^`\n]+)`/g, '<code>$1</code>');
  }).join('');
}
function isQuestion(s) {
  const t = s.trim().toLowerCase();
  if (t.length < 10) return false;
  if (t.includes('?')) return true;
  return /^(what|how|why|when|where|who|which|can we|could you|do we|are we|is there|would you|what's|tell us|walk us|status on)\b/.test(t);
}
function persist() {
  try {
    localStorage.setItem('mc_transcript', JSON.stringify(S.transcript.slice(-120)));
    localStorage.setItem('mc_answers', JSON.stringify(S.answers.slice(-40)));
  } catch {}
}
function renderTranscript() {
  lineCount.textContent = `${S.transcript.length} line${S.transcript.length === 1 ? '' : 's'}`;
  transcriptEl.innerHTML = S.transcript.map((item, i) => `
    <div class="tline ${item.q ? 'question' : ''}">
      <div class="meta"><span>${esc(item.ts)}</span><button style="padding:1px 6px;font-size:10px" onclick="askFromLine(${i})">Answer</button></div>
      <div>${esc(item.text)}</div>
    </div>
  `).join('');
  transcriptEl.scrollTop = transcriptEl.scrollHeight;
}
window.askFromLine = function(i) {
  const item = S.transcript[i];
  if (item) ask('answer', item.text);
};
function addLine(text, speaker = 'Call') {
  const t = text.trim();
  if (!t) return;
  const q = isQuestion(t);
  const ts = `${new Date().toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'})} · ${speaker}`;
  S.transcript.push({ ts, text: t, q });
  persist();
  renderTranscript();
  if (q && autoAns.checked && !S.busy && t !== S.lastAutoQ) {
    S.lastAutoQ = t;
    ask('answer', t);
  }
}

function renderSavedAnswers() {
  if (!S.answers.length) return;
  if (emptyState) emptyState.style.display = 'none';
  answersEl.innerHTML = S.answers.map((a, i) => `
    <div class="acard">
      <div class="acard-hdr">
        <span class="badge ${esc(a.mode)}">${esc(labelFor(a.mode))}</span>
        <span class="aq" title="${esc(a.question)}">${esc(a.question)}</span>
        <button style="padding:2px 7px;font-size:10.5px" onclick="copyAns(${i}, this)">Copy</button>
      </div>
      <div class="acard-body">${fmtMd(a.answer)}</div>
      <div class="acard-foot"><span>${esc(a.ts)}</span><span>${esc(a.stats || '')}</span></div>
    </div>
  `).join('');
  ansCount.textContent = `${S.answers.length} card${S.answers.length === 1 ? '' : 's'}`;
  answersEl.scrollTop = answersEl.scrollHeight;
}
window.copyAns = function(i, btn) {
  navigator.clipboard?.writeText(S.answers[i]?.answer || '').then(() => {
    btn.textContent = 'Copied'; setTimeout(() => btn.textContent = 'Copy', 1200);
  }).catch(() => {});
};
function labelFor(m) {
  return { answer: 'Answer Now', deep: 'Deep Dive', followup: 'Smart Questions', risk: 'Risk Callout', summary: 'Meeting Summary' }[m] || m;
}

async function checkHealth() {
  const eng = engineSel.value;
  if (eng !== 'local') {
    try {
      const r = await fetch('/api/health', { cache: 'no-store' });
      const d = await r.json();
      if (d.gemini_ok) {
        dotEl.className = 'dot ok';
        statusSub.textContent = `Gemini Subscription Ready (${engineSel.options[engineSel.selectedIndex].text}) · Zero GPU conflict`;
        if (!S.busy) speedPill.textContent = 'Gemini Fast';
        warnBanner.style.display = 'none';
      } else {
        dotEl.className = 'dot err';
        statusSub.textContent = 'agy CLI not found — switch to Local Qwen 4';
      }
    } catch { dotEl.className = 'dot err'; statusSub.textContent = 'Reconnecting…'; }
    return;
  }
  try {
    const r = await fetch('/api/health', { cache: 'no-store' });
    const d = await r.json();
    if (d.status === 'ok') {
      dotEl.className = 'dot ' + (d.busy ? 'busy' : 'ok');
      const ctxK = Math.round((d.context || 0) / 1024);
      statusSub.textContent = `${d.busy ? 'Generating…' : 'Local Qwen 4 Ready'} · ${ctxK}K ctx · GPU ${d.gpu_temp_c || '?'}°C`;
      if (!S.busy && d.last_tok_s > 0) speedPill.textContent = `${d.last_tok_s.toFixed(1)} tok/s`;
      if (d.queue_depth > 0 || d.bg_docker_active) {
        warnBanner.style.display = 'block';
        warnBanner.textContent = `Heads-up: GPU slot currently busy (${d.queue_depth || 0} queued${d.bg_docker_active ? ', artex/docker active' : ''}). Switch to Gemini for instant answers.`;
      } else {
        warnBanner.style.display = 'none';
      }
    } else {
      dotEl.className = 'dot err';
      statusSub.textContent = 'Qwen 4 offline — switch to Gemini or start Qwen 4';
    }
  } catch {
    dotEl.className = 'dot err';
    statusSub.textContent = 'Reconnecting…';
  }
}

async function ask(mode, explicitQ = '') {
  if (S.busy) {
    if (S.controller) S.controller.abort();
    return;
  }
  const typed = (explicitQ || qInput.value).trim();
  const latestLine = S.transcript.length ? S.transcript[S.transcript.length - 1].text : '';
  const question = typed || (mode === 'summary' ? 'Summarize the entire meeting transcript so far.' : latestLine);
  if (!question && mode !== 'followup') {
    qInput.focus();
    return;
  }
  if (!explicitQ) { qInput.value = ''; qInput.style.height = 'auto'; }
  if (emptyState) emptyState.style.display = 'none';

  const card = document.createElement('div'); card.className = 'acard';
  const hdr = document.createElement('div'); hdr.className = 'acard-hdr';
  const ts = new Date().toLocaleTimeString([], {hour:'2-digit', minute:'2-digit'});
  hdr.innerHTML = `<span class="badge ${esc(mode)}">${esc(labelFor(mode))}</span><span class="aq" title="${esc(question)}">${esc(question || 'Current call context')}</span><button style="padding:2px 7px;font-size:10.5px">Copy</button>`;
  const body = document.createElement('div'); body.className = 'acard-body'; body.innerHTML = '<span class="cursor"></span>';
  const foot = document.createElement('div'); foot.className = 'acard-foot'; foot.innerHTML = `<span>${esc(ts)}</span><span>generating…</span>`;
  card.appendChild(hdr); card.appendChild(body); card.appendChild(foot);
  answersEl.appendChild(card); answersEl.scrollTop = answersEl.scrollHeight;

  S.busy = true;
  askBtn.textContent = 'Stop';
  S.controller = new AbortController();
  let text = '', stats = '', timings = null, t0 = performance.now(), tFirst = null;
  hdr.querySelector('button').onclick = (e) => {
    navigator.clipboard?.writeText(text).then(() => { e.target.textContent = 'Copied'; setTimeout(() => e.target.textContent = 'Copy', 1200); }).catch(() => {});
  };

  try {
    const resp = await fetch('/api/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal: S.controller.signal,
      body: JSON.stringify({
        mode,
        engine: engineSel.value,
        question,
        context: ctxInput.value,
        transcript: S.transcript.slice(-25).map(x => `[${x.ts}] ${x.text}`).join('\n'),
      }),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);
    const reader = resp.body.getReader(), dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const lines = buf.split('\n'); buf = lines.pop() || '';
      for (const raw of lines) {
        const line = raw.trim();
        if (!line.startsWith('data:')) continue;
        const d = line.slice(5).trim();
        if (d === '[DONE]') continue;
        let o; try { o = JSON.parse(d); } catch { continue; }
        if (o.error) throw new Error(o.error);
        if (o.timings) timings = o.timings;
        const delta = o.choices?.[0]?.delta?.content;
        if (delta) {
          if (tFirst === null) tFirst = performance.now();
          text += delta;
          body.innerHTML = fmtMd(text) + '<span class="cursor"></span>';
          answersEl.scrollTop = answersEl.scrollHeight;
          const eg = (performance.now() - tFirst) / 1000;
          if (eg > 0.25) speedPill.textContent = `${(text.length / 3.8 / eg).toFixed(1)} tok/s`;
        }
      }
    }
    body.innerHTML = fmtMd(text || '(empty response)');
    const ttft = timings?.prompt_ms ?? (tFirst ? tFirst - t0 : 0);
    const tps = timings?.predicted_per_second || 0;
    if (tps > 0) speedPill.textContent = `${tps.toFixed(1)} tok/s`;
    stats = `${tps > 0 ? tps.toFixed(1) + ' tok/s · ' : ''}TTFT ${ttft >= 1000 ? (ttft/1000).toFixed(1)+'s' : Math.round(ttft)+'ms'}`;
    foot.lastElementChild.textContent = stats;
    S.answers.push({ mode, question, answer: text, ts, stats });
    persist();
    ansCount.textContent = `${S.answers.length} card${S.answers.length === 1 ? '' : 's'}`;
  } catch (err) {
    if (err.name === 'AbortError') {
      body.innerHTML = fmtMd(text + '\n[stopped]');
      foot.lastElementChild.textContent = 'stopped';
    } else {
      body.innerHTML = `<span style="color:var(--bad)">Error: ${esc(err.message)}</span>`;
      foot.lastElementChild.textContent = 'error';
    }
  } finally {
    S.busy = false;
    S.controller = null;
    askBtn.textContent = 'Answer';
    checkHealth();
  }
}

function toggleMic() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    alert('Your browser does not support Web Speech API. Use Chrome/Chromium for live mic transcription, or type/paste lines manually.');
    return;
  }
  if (S.listening && S.rec) {
    S.listening = false;
    S.rec.stop();
    micBtn.classList.remove('on');
    micBtn.textContent = '● Start Mic';
    interimEl.textContent = '';
    return;
  }
  const rec = new SR();
  rec.continuous = true;
  rec.interimResults = true;
  rec.lang = 'en-US';
  rec.onresult = (e) => {
    let interim = '';
    for (let i = e.resultIndex; i < e.results.length; i++) {
      const tr = e.results[i][0].transcript;
      if (e.results[i].isFinal) addLine(tr, 'Mic');
      else interim += tr;
    }
    interimEl.textContent = interim;
  };
  rec.onerror = (e) => {
    if (e.error !== 'no-speech' && e.error !== 'aborted') {
      interimEl.textContent = `Mic note: ${e.error}`;
    }
  };
  rec.onend = () => {
    if (S.listening) { try { rec.start(); } catch {} }
  };
  S.rec = rec;
  S.listening = true;
  rec.start();
  micBtn.classList.add('on');
  micBtn.textContent = '■ Listening…';
}

micBtn.addEventListener('click', toggleMic);
document.getElementById('addLineBtn').addEventListener('click', () => {
  const v = prompt('Add a transcript line or meeting note:');
  if (v) addLine(v, 'Note');
});
document.querySelectorAll('.quick-btns button').forEach(b => {
  b.addEventListener('click', () => ask(b.dataset.mode));
});
askBtn.addEventListener('click', () => ask('answer'));
qInput.addEventListener('input', () => {
  qInput.style.height = 'auto';
  qInput.style.height = Math.min(qInput.scrollHeight, 120) + 'px';
});
qInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask('answer'); }
});
document.getElementById('clearBtn').addEventListener('click', () => {
  if (!confirm('Start a new meeting? Current transcript & cards will be cleared.')) return;
  S.transcript = []; S.answers = []; S.lastAutoQ = '';
  persist();
  renderTranscript();
  answersEl.innerHTML = '';
  if (emptyState) { emptyState.style.display = ''; answersEl.appendChild(emptyState); }
  ansCount.textContent = 'Ready';
});
document.getElementById('saveBtn').addEventListener('click', async () => {
  const resp = await fetch('/api/save', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ context: ctxInput.value, transcript: S.transcript, answers: S.answers }),
  });
  const d = await resp.json();
  if (d.ok) alert(`Saved locally to:\n${d.path}`);
  else alert(`Save failed: ${d.error || 'unknown'}`);
});

renderTranscript();
renderSavedAnswers();
checkHealth();
setInterval(checkHealth, 6000);
</script>
</body>
</html>
"""


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, data, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if data:
            self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/health":
            out = {
                "status": "offline",
                "queue_depth": 0,
                "bg_docker_active": False,
                "gemini_ok": os.path.isfile(AGY_BIN) and os.access(AGY_BIN, os.X_OK),
                "gemini_models": GEMINI_MODELS,
            }
            try:
                with urllib.request.urlopen(UPSTREAM + "/health", timeout=2.5) as r:
                    out.update(json.loads(r.read().decode()))
            except Exception as e:
                out["error"] = str(e)
            try:
                with urllib.request.urlopen(HUB_SPEED, timeout=1.5) as r:
                    sp = json.loads(r.read().decode())
                    out["queue_depth"] = int(sp.get("queue_depth") or 0)
                    out["bg_docker_active"] = any(
                        a.get("kind") == "background/docker" for a in (sp.get("active_requests") or [])
                    )
            except Exception:
                pass
            self._send(200, json.dumps(out).encode(), "application/json")
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b""

        if path == "/api/save":
            try:
                obj = json.loads(body.decode("utf-8"))
                stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                fpath = NOTES_DIR / f"meeting-{stamp}.md"
                lines = [f"# Meeting Notes — {datetime.now().strftime('%Y-%m-%d %H:%M')}", ""]
                if (obj.get("context") or "").strip():
                    lines += ["## Context", obj["context"].strip(), ""]
                lines.append("## Talking Points & Q&A")
                for a in obj.get("answers") or []:
                    lines += [f"### [{a.get('mode','answer').upper()}] {a.get('question','')}", a.get("answer", ""), ""]
                lines.append("## Transcript")
                for t in obj.get("transcript") or []:
                    lines.append(f"- **{t.get('ts','')}**: {t.get('text','')}")
                fpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
                self._send(200, json.dumps({"ok": True, "path": str(fpath)}).encode(), "application/json")
            except Exception as e:
                self._send(500, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json")
            return

        if path == "/api/ask":
            try:
                obj = json.loads(body.decode("utf-8"))
            except Exception as e:
                self._send(400, json.dumps({"error": f"bad json: {e}"}).encode(), "application/json")
                return
            mode = obj.get("mode", "answer")
            engine = obj.get("engine", "gemini-fast")
            sys_prompt = MODE_PROMPTS.get(mode, MODE_PROMPTS["answer"])
            ctx = (obj.get("context") or "").strip()
            if ctx:
                sys_prompt += f"\n\nUser role, projects, and meeting context:\n{ctx}"
            transcript = (obj.get("transcript") or "").strip()
            question = (obj.get("question") or "").strip()
            user_msg = ""
            if transcript:
                user_msg += f"Recent meeting transcript:\n{transcript}\n\n"
            user_msg += f"Request: {question or 'Provide the best next talking points based on the transcript.'}"

            # Route via user's logged-in Gemini subscription (agy CLI) — zero API key, zero GPU VRAM!
            if engine in GEMINI_MODELS:
                model_name = GEMINI_MODELS[engine]
                full_prompt = f"{sys_prompt}\n\nDo not run tools or edit files. Answer directly in text.\n\n{user_msg}"
                t0 = time.perf_counter()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    proc = subprocess.Popen(
                        [
                            AGY_BIN, "--print", full_prompt,
                            "--model", model_name,
                            "--output-format", "text",
                            "--disable-slash-commands",
                            "--print-timeout", "60s",
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        bufsize=0,
                    )
                    first_ms = None
                    total_chars = 0
                    try:
                        while True:
                            chunk = proc.stdout.read1(256) if hasattr(proc.stdout, "read1") else proc.stdout.read(256)
                            if not chunk:
                                break
                            txt = chunk.decode("utf-8", errors="replace")
                            if not txt:
                                continue
                            if first_ms is None:
                                first_ms = (time.perf_counter() - t0) * 1000.0
                            total_chars += len(txt)
                            pkt = {"choices": [{"index": 0, "delta": {"content": txt}}]}
                            self.wfile.write(f"data: {json.dumps(pkt)}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        rc = proc.wait(timeout=10)
                        if rc != 0 and total_chars == 0:
                            err_txt = proc.stderr.read().decode("utf-8", errors="replace").strip() or f"agy exited {rc}"
                            pkt = {"error": err_txt}
                            self.wfile.write(f"data: {json.dumps(pkt)}\n\n".encode("utf-8"))
                        dt_s = max(0.1, time.perf_counter() - t0)
                        approx_tok = max(1, round(total_chars / 3.8))
                        gen_s = max(0.1, dt_s - ((first_ms or 0.0) / 1000.0))
                        done_pkt = {
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "timings": {
                                "prompt_ms": round(first_ms or dt_s * 1000.0, 1),
                                "predicted_n": approx_tok,
                                "predicted_per_second": round(approx_tok / gen_s, 1),
                            },
                        }
                        self.wfile.write(f"data: {json.dumps(done_pkt)}\n\n".encode("utf-8"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, TimeoutError):
                        proc.terminate()
                except Exception as e:
                    try:
                        self.wfile.write(f"data: {json.dumps({'error': str(e)})}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except Exception:
                        pass
                return

            max_tok = 900 if mode in ("deep", "summary") else 320
            payload = json.dumps({
                "model": MODEL_ALIAS,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_msg},
                ],
                "max_tokens": max_tok,
                "reasoning_effort": "off",
                "stream": True,
            }).encode("utf-8")
            req = urllib.request.Request(
                UPSTREAM + "/v1/chat/completions",
                data=payload,
                headers={"Content-Type": "application/json", "X-Priority": "interactive"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    while True:
                        chunk = r.readline()
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except urllib.error.HTTPError as e:
                self._send(e.code, e.read(), "application/json")
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass
            except Exception as e:
                self._send(502, json.dumps({"error": str(e)}).encode(), "application/json")
            return

        self._send(404, b"not found", "text/plain")


def main():
    srv = QuietServer((HOST, PORT), Handler)
    print(f"[meeting-copilot] listening on http://{HOST}:{PORT} -> {UPSTREAM}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
