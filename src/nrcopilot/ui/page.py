"""The single-page UI, served as one self-contained HTML document.

**Why hand-written HTML, CSS and vanilla JavaScript.** A build step means npm,
a lockfile, a node toolchain in the Docker image and a second CI pipeline — all
to render one page. It also means the UI cannot be served in an environment with
no package registry, which is exactly where an operator tool needs to run. So
the page is authored directly and served by the same process that serves the
API: clone, run, open a browser.

The layout is driven by what an engineer actually does with a failure:

* the **release selector** first, as a row of icons, because everything below it
  is interpreted differently depending on the release — this is the control the
  design brief singles out;
* the **layer health strip** (RRC → SDAP → PDCP → RLC → MAC → PHY) because the
  first question is always *which layer broke*;
* the **timeline**, because the second question is *in what order*;
* the **evidence panel**, numbered to match the citations in the answer, because
  an unciteable diagnosis is an opinion.
"""

from __future__ import annotations

import json

from nrcopilot.cem.releases import selector_payload
from nrcopilot.common.config import AppConfig, get_config

_CSS = """
:root{
  --bg:#0B1220; --panel:#111C2E; --panel-2:#16233A; --line:#22334E;
  --text:#E6EDF7; --muted:#8FA3BF; --dim:#5F7align;
  --accent:#38BDF8; --accent-2:#818CF8;
  --ok:#34D399; --warn:#FBBF24; --bad:#F87171; --unknown:#64748B;
  --radius:10px; --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
body{
  margin:0;background:var(--bg);color:var(--text);
  font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
}
a{color:var(--accent)}
header{
  padding:18px 26px;border-bottom:1px solid var(--line);
  background:linear-gradient(180deg,#101B2D,#0B1220);
  display:flex;align-items:center;gap:16px;flex-wrap:wrap;
}
header h1{margin:0;font-size:18px;letter-spacing:.2px;font-weight:650}
header .sub{color:var(--muted);font-size:13px}
.badge{
  margin-left:auto;display:flex;gap:8px;align-items:center;
  font-size:12px;color:var(--muted);
}
.dot{width:8px;height:8px;border-radius:50%;background:var(--unknown)}
.dot.ok{background:var(--ok)} .dot.degraded{background:var(--warn)} .dot.bad{background:var(--bad)}

main{display:grid;grid-template-columns:360px 1fr;gap:0;min-height:calc(100vh - 62px)}
@media(max-width:1080px){main{grid-template-columns:1fr}}
aside{border-right:1px solid var(--line);padding:20px;overflow-y:auto}
section.output{padding:22px 26px;overflow-y:auto}

h2{font-size:12px;text-transform:uppercase;letter-spacing:.09em;color:var(--muted);
   margin:24px 0 10px;font-weight:600}
h2:first-child{margin-top:0}

/* ---------- release selector ---------- */
.releases{display:flex;gap:8px;flex-wrap:wrap}
.rel{
  flex:1 1 58px;min-width:58px;cursor:pointer;border:1px solid var(--line);
  background:var(--panel);border-radius:var(--radius);padding:9px 6px;text-align:center;
  transition:border-color .13s,background .13s,transform .08s;position:relative;
}
.rel:hover{border-color:var(--accent);transform:translateY(-1px)}
.rel[aria-pressed="true"]{border-color:var(--accent);background:var(--panel-2);
  box-shadow:0 0 0 1px var(--accent) inset}
.rel .ico{font-size:20px;display:block;line-height:1.1}
.rel .nm{font-size:11px;color:var(--muted);margin-top:2px}
.rel[aria-pressed="true"] .nm{color:var(--text)}
.rel-note{font-size:12px;color:var(--muted);margin-top:9px;min-height:32px}

input,select,textarea,button{font:inherit;color:inherit}
input,select,textarea{
  width:100%;background:var(--panel);border:1px solid var(--line);
  border-radius:8px;padding:9px 11px;
}
textarea{resize:vertical;min-height:76px}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--accent)}
.row{display:flex;gap:8px}
.row>*{flex:1}
label{display:block;font-size:12px;color:var(--muted);margin:11px 0 5px}

button{
  cursor:pointer;background:var(--accent);color:#06131F;border:none;
  border-radius:8px;padding:10px 14px;font-weight:640;
}
button:hover{filter:brightness(1.08)}
button:disabled{opacity:.5;cursor:not-allowed;filter:none}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--text);font-weight:500}
button.ghost:hover{border-color:var(--accent);filter:none}
.btns{display:flex;gap:8px;margin-top:14px}

/* ---------- panels ---------- */
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);
      padding:16px 18px;margin-bottom:14px}
.card h3{margin:0 0 10px;font-size:14px;font-weight:640}

.verdict{display:flex;align-items:flex-start;gap:14px;flex-wrap:wrap}
.verdict .cause{font-size:19px;font-weight:660;letter-spacing:-.2px}
.verdict .meta{color:var(--muted);font-size:13px;margin-top:3px}
.chip{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11.5px;
      border:1px solid var(--line);background:var(--panel-2);color:var(--muted)}
.chip.sev-CRITICAL{color:var(--bad);border-color:var(--bad)}
.chip.sev-HIGH{color:var(--warn);border-color:var(--warn)}
.chip.sev-MEDIUM{color:var(--warn)}
.chip.sev-INFO{color:var(--ok);border-color:var(--ok)}

/* ---------- layer strip ---------- */
.strip{display:flex;gap:6px;flex-wrap:wrap;margin-top:4px}
.layer{
  flex:1 1 90px;text-align:center;border:1px solid var(--line);border-radius:8px;
  padding:9px 4px;background:var(--panel-2);position:relative;
}
.layer .nm{font-size:11px;color:var(--muted);letter-spacing:.05em}
.layer .mk{font-size:19px;line-height:1.25;margin-top:1px}
.layer.OK .mk{color:var(--ok)} .layer.DEGRADED .mk{color:var(--warn)}
.layer.FAILED .mk{color:var(--bad)} .layer.UNKNOWN .mk{color:var(--unknown)}
.layer.origin{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset}
.layer .og{position:absolute;top:-8px;left:50%;transform:translateX(-50%);
  font-size:9px;letter-spacing:.08em;background:var(--accent);color:#06131F;
  padding:1px 6px;border-radius:999px;font-weight:700}
.arrow{color:var(--muted);align-self:center;font-size:12px}

/* ---------- answer ---------- */
.answer{white-space:normal;line-height:1.62}
.answer strong{color:var(--accent)}
.answer h4{margin:16px 0 6px;font-size:13px;color:var(--accent);
  text-transform:uppercase;letter-spacing:.07em}
.answer ol,.answer ul{margin:6px 0;padding-left:22px}
.answer li{margin:3px 0}
.cite{color:var(--accent-2);cursor:pointer;font-weight:600}
.cite:hover{text-decoration:underline}

/* ---------- evidence ---------- */
.ev{display:flex;gap:11px;padding:9px 0;border-bottom:1px solid var(--line)}
.ev:last-child{border-bottom:none}
.ev .n{flex:0 0 24px;height:24px;border-radius:6px;background:var(--panel-2);
  border:1px solid var(--line);display:grid;place-items:center;font-size:11.5px;
  font-family:var(--mono);color:var(--accent-2)}
.ev.hl{background:var(--panel-2);border-radius:8px;padding-left:8px;padding-right:8px}
.ev .k{font-size:10.5px;text-transform:uppercase;letter-spacing:.07em;color:var(--muted)}
.ev .d{font-size:13.5px}
.ev .sr{font-size:11.5px;color:var(--accent);font-family:var(--mono)}

/* ---------- timeline ---------- */
.tl{font-family:var(--mono);font-size:12px;max-height:340px;overflow-y:auto}
.tl .r{display:grid;grid-template-columns:92px 56px 1fr;gap:9px;padding:3px 6px;
  border-radius:5px}
.tl .r:hover{background:var(--panel-2)}
.tl .t{color:var(--muted)}
.tl .l{color:var(--accent-2)}
.tl .r.sev-CRITICAL .m,.tl .r.sev-HIGH .m{color:var(--bad)}
.tl .r.sev-MEDIUM .m{color:var(--warn)}

/* ---------- conformance ---------- */
.steps{display:flex;flex-direction:column;gap:7px}
.step{display:grid;grid-template-columns:24px 1fr auto;gap:11px;align-items:start;
  padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--panel-2)}
.step .i{font-size:15px;text-align:center}
.step.ok .i{color:var(--ok)} .step.missing .i{color:var(--bad)}
.step.late .i{color:var(--warn)} .step.out_of_order .i{color:var(--warn)}
.step.not_applicable{opacity:.5}
.step .nm{font-weight:600;font-size:13.5px}
.step .dt{font-size:12.5px;color:var(--muted);margin-top:2px}
.step .sp{font-family:var(--mono);font-size:11px;color:var(--accent);white-space:nowrap}

.muted{color:var(--muted)}
.small{font-size:12.5px}
.err{border-color:var(--bad);color:var(--bad)}
.warnbox{border:1px solid var(--warn);color:var(--warn);border-radius:8px;
  padding:10px 13px;font-size:13px;margin-bottom:12px;background:rgba(251,191,36,.06)}
.spinner{display:inline-block;width:13px;height:13px;border:2px solid var(--line);
  border-top-color:var(--accent);border-radius:50%;animation:spin .7s linear infinite;
  vertical-align:-2px;margin-right:7px}
@keyframes spin{to{transform:rotate(360deg)}}
.empty{text-align:center;padding:64px 24px;color:var(--muted)}
.empty .big{font-size:34px;margin-bottom:12px;opacity:.65}
.tabs{display:flex;gap:6px;margin-bottom:14px;border-bottom:1px solid var(--line)}
.tab{padding:8px 14px;cursor:pointer;font-size:13px;color:var(--muted);
  border-bottom:2px solid transparent;margin-bottom:-1px}
.tab[aria-selected="true"]{color:var(--text);border-bottom-color:var(--accent)}
table.kv{width:100%;border-collapse:collapse;font-size:13px}
table.kv td{padding:4px 0;border-bottom:1px solid var(--line)}
table.kv td:first-child{color:var(--muted);width:44%}
"""

_JS = r"""
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = (s) => String(s ?? '').replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

const state = { release: DEFAULT_RELEASE, uploadId: null, result: null, tab: 'diagnosis' };

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' }, ...opts,
  });
  const text = await res.text();
  let data;
  try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
  if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
  return data;
}

/* ---------- release selector ---------- */
function renderReleases() {
  const host = $('#releases');
  host.innerHTML = RELEASES.map(r => `
    <div class="rel" role="button" tabindex="0" aria-pressed="${r.value === state.release}"
         data-rel="${esc(r.value)}" title="${esc(r.marketing_name)} — frozen ${esc(r.frozen)}">
      <span class="ico" style="color:${esc(r.colour)}">${esc(r.icon)}</span>
      <span class="nm">${esc(r.short)}</span>
    </div>`).join('');

  const pick = (el) => {
    state.release = el.dataset.rel;
    $$('.rel', host).forEach(n => n.setAttribute('aria-pressed', String(n === el)));
    releaseNote();
  };
  $$('.rel', host).forEach(el => {
    el.addEventListener('click', () => pick(el));
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(el); }
    });
  });
  releaseNote();
}

function releaseNote() {
  const r = RELEASES.find(x => x.value === state.release);
  $('#relNote').textContent = r ? `${r.marketing_name} · frozen ${r.frozen}. ${r.summary}` : '';
}

/* ---------- health ---------- */
async function refreshHealth() {
  try {
    const h = await api('/api/v1/health');
    const cls = h.status === 'ok' ? 'ok' : 'degraded';
    $('#healthDot').className = `dot ${cls}`;
    const off = Object.entries(h.components).filter(([, v]) => !v).map(([k]) => k);
    $('#healthTxt').textContent = off.length
      ? `${h.status} · ${off.join(', ')} unavailable`
      : `${h.status} · ${h.llm.active}`;
  } catch {
    $('#healthDot').className = 'dot bad';
    $('#healthTxt').textContent = 'unreachable';
  }
}

/* ---------- ingestion ---------- */
async function loadSample() {
  busy(true, 'Generating and parsing a sample capture…');
  try {
    const d = await api(`/api/v1/sample?release=${encodeURIComponent(state.release)}`, { method: 'POST' });
    state.uploadId = d.upload_id;
    showUpload(d);
  } catch (e) { showError(e.message); } finally { busy(false); }
}

async function uploadFiles() {
  const input = $('#files');
  if (!input.files.length) { showError('Choose one or more log files first.'); return; }
  const fd = new FormData();
  [...input.files].forEach(f => fd.append('files', f));
  busy(true, `Parsing ${input.files.length} file(s)…`);
  try {
    const res = await fetch(`/api/v1/upload?release=${encodeURIComponent(state.release)}`,
                            { method: 'POST', body: fd });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || 'Upload failed');
    state.uploadId = d.upload_id;
    showUpload(d);
  } catch (e) { showError(e.message); } finally { busy(false); }
}

function showUpload(d) {
  const r = d.report;
  $('#uploadInfo').innerHTML = `
    <table class="kv">
      <tr><td>Upload</td><td><code>${esc(d.upload_id)}</code></td></tr>
      <tr><td>Events parsed</td><td>${r.n_events.toLocaleString()}</td></tr>
      <tr><td>Sessions</td><td>${r.n_sessions}</td></tr>
      <tr><td>UEs / cells</td><td>${r.n_ues} / ${r.n_cells}</td></tr>
      <tr><td>Vendors</td><td>${esc((r.vendors || []).join(', ') || '—')}</td></tr>
      <tr><td>Release detected</td><td>${esc(d.release_detected)}</td></tr>
      <tr><td>Lines parsed</td><td>${r.parsed_lines.toLocaleString()} / ${r.total_lines.toLocaleString()}</td></tr>
    </table>
    ${r.warning ? `<div class="warnbox" style="margin-top:10px">${esc(r.warning)}</div>` : ''}`;

  const sel = $('#session');
  sel.innerHTML = '<option value="">Most severe failing session</option>' +
    (d.sessions || []).map(s => `<option value="${esc(s.session_id)}">${esc(s.session_id)} · ${esc(s.ue_id)} · ${esc(s.procedure)} · ${esc(s.outcome)}</option>`).join('');
  $('#askBtn').disabled = false;
  $('#featBtn').disabled = false;
}

/* ---------- analysis ---------- */
async function analyze() {
  const q = $('#question').value.trim();
  if (q.length < 3) { showError('Ask a question first.'); return; }
  busy(true, 'Running the analysis pipeline…');
  try {
    state.result = await api('/api/v1/analyze', {
      method: 'POST',
      body: JSON.stringify({
        question: q, upload_id: state.uploadId, release: state.release,
        session_id: $('#session').value || null,
        ue_id: $('#ue').value.trim() || null,
        cell_id: $('#cell').value.trim() || null,
      }),
    });
    state.tab = 'diagnosis';
    renderResult();
  } catch (e) { showError(e.message); } finally { busy(false); }
}

async function runFeature() {
  busy(true, 'Checking procedure conformance…');
  try {
    const d = await api('/api/v1/feature', {
      method: 'POST',
      body: JSON.stringify({
        procedure: $('#procedure').value, upload_id: state.uploadId,
        release: state.release, session_id: $('#session').value || null,
        ue_id: $('#ue').value.trim() || null,
      }),
    });
    renderFeature(d);
  } catch (e) { showError(e.message); } finally { busy(false); }
}

/* ---------- rendering ---------- */
const STACK = ['RRC', 'SDAP', 'PDCP', 'RLC', 'MAC', 'PHY'];
const MARK = { OK: '✓', DEGRADED: '⚠', FAILED: '✗', UNKNOWN: '·' };

function layerStrip(r) {
  const by = {};
  (r.layer_status || []).forEach(s => { by[s.layer] = s; });
  const origin = r.correlation ? r.correlation.origin_layer : null;
  return `<div class="strip">${STACK.map((L, i) => {
    const s = by[L] || { health: 'UNKNOWN' };
    const isOrigin = origin === L;
    return `${i ? '<span class="arrow">→</span>' : ''}
      <div class="layer ${esc(s.health)} ${isOrigin ? 'origin' : ''}"
           title="${esc((s.findings || []).join(' · ') || s.health)}">
        ${isOrigin ? '<span class="og">ORIGIN</span>' : ''}
        <div class="nm">${L}</div><div class="mk">${MARK[s.health] || '·'}</div>
      </div>`;
  }).join('')}</div>`;
}

function markdownish(text) {
  return esc(text)
    .replace(/\*\*(.+?)\*\*/g, (_, m) => (/^[A-Z][a-z]/.test(m) && m.length < 40)
        ? `<h4>${m}</h4>` : `<strong>${m}</strong>`)
    .replace(/\[(\d{1,3})\]/g, '<span class="cite" data-ev="$1">[$1]</span>')
    .replace(/^(\d+)\.\s(.+)$/gm, '<li value="$1">$2</li>')
    .replace(/(<li[\s\S]*?<\/li>\n?)+/g, m => `<ol>${m}</ol>`)
    .replace(/\n{2,}/g, '</p><p>')
    .replace(/\n/g, '<br>');
}

function renderResult() {
  const r = state.result;
  if (!r) return;
  const grounded = r.grounding && r.grounding.grounded;
  const out = $('#out');

  out.innerHTML = `
    <div class="tabs" id="tabs">
      <div class="tab" data-tab="diagnosis" aria-selected="${state.tab === 'diagnosis'}">Diagnosis</div>
      <div class="tab" data-tab="timeline" aria-selected="${state.tab === 'timeline'}">Timeline</div>
      <div class="tab" data-tab="trace" aria-selected="${state.tab === 'trace'}">Pipeline trace</div>
    </div>
    <div id="tabBody"></div>`;

  $$('#tabs .tab').forEach(t => t.addEventListener('click', () => {
    state.tab = t.dataset.tab;
    $$('#tabs .tab').forEach(x => x.setAttribute('aria-selected', String(x === t)));
    renderTab();
  }));
  renderTab();

  function renderTab() {
    const body = $('#tabBody');
    if (state.tab === 'timeline') { body.innerHTML = timelineCard(r); return; }
    if (state.tab === 'trace') { body.innerHTML = traceCard(r); return; }

    body.innerHTML = `
      ${grounded === false ? `<div class="warnbox">This answer could not be fully
        verified against its evidence: ${esc((r.grounding.reasons || []).join('; '))}.
        Treat it as a starting point rather than a conclusion.</div>` : ''}
      <div class="card">
        <div class="verdict">
          <div>
            <div class="cause">${esc(String(r.root_cause).replace(/_/g, ' '))}</div>
            <div class="meta">${esc(r.root_cause_text || '')}</div>
          </div>
          <div style="margin-left:auto;text-align:right">
            <span class="chip sev-${esc(r.severity)}">${esc(r.severity)}</span>
            <div class="meta" style="margin-top:6px">confidence ${Math.round((r.confidence || 0) * 100)}%</div>
          </div>
        </div>
        <div style="margin-top:15px">${layerStrip(r)}</div>
        <div class="small muted" style="margin-top:13px">
          Release ${esc(r.release)} (${esc(r.release_source)}) ·
          evidence ${r.evidence_available ? 'YES' : 'NO'} ·
          spec reference ${r.spec_reference_available ? 'YES' : 'NO'} ·
          ${Math.round(r.latency_ms)} ms · ${esc(r.llm_provider)}
          ${r.anomaly_score != null ? ` · anomaly ${r.anomaly_score.toFixed(2)}` : ''}
        </div>
      </div>

      <div class="card answer"><p>${markdownish(r.explanation || '')}</p></div>

      <div class="card">
        <h3>Evidence</h3>
        ${(r.evidence || []).map(e => `
          <div class="ev" id="ev-${e.index}">
            <div class="n">${e.index}</div>
            <div>
              <div class="k">${esc(e.kind)}${e.layer ? ' · ' + esc(e.layer) : ''}</div>
              <div class="d">${esc(e.detail)}</div>
              ${e.spec_ref ? `<div class="sr">${esc(e.spec_ref)}</div>` : ''}
            </div>
          </div>`).join('') || '<div class="muted small">No evidence was extracted.</div>'}
      </div>

      ${(r.recommended_actions || []).length ? `<div class="card">
        <h3>Recommended actions</h3>
        <ol>${r.recommended_actions.map(a => `<li>${esc(a)}</li>`).join('')}</ol>
      </div>` : ''}

      ${(r.spec_refs || []).length ? `<div class="card">
        <h3>3GPP references</h3>
        <div class="small">${r.spec_refs.map(s => `<code>${esc(s)}</code>`).join(' · ')}</div>
      </div>` : ''}`;

    // Clicking a [n] citation scrolls to and highlights that evidence row.
    $$('.cite', body).forEach(c => c.addEventListener('click', () => {
      const el = $(`#ev-${c.dataset.ev}`);
      if (!el) return;
      $$('.ev').forEach(x => x.classList.remove('hl'));
      el.classList.add('hl');
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }));
  }
}

function timelineCard(r) {
  const rows = (r.timeline || []);
  if (!rows.length) return '<div class="card muted">No timeline available.</div>';
  return `<div class="card"><h3>Event timeline</h3><div class="tl">${rows.map(t => `
    <div class="r sev-${esc(t.severity || 'INFO')}">
      <span class="t">${esc(t.time || '')}</span>
      <span class="l">${esc(t.layer || '')}</span>
      <span class="m">${esc(t.message || '')}</span>
    </div>`).join('')}</div></div>`;
}

function traceCard(r) {
  const steps = (r.trace && r.trace.steps) || [];
  if (!steps.length) return '<div class="card muted">No trace recorded.</div>';
  return `<div class="card"><h3>Pipeline trace — ${r.trace.total_ms} ms total</h3>
    <table class="kv">${steps.map(s => {
      const extra = Object.entries(s).filter(([k]) => !['step', 'elapsed_ms'].includes(k))
        .map(([k, v]) => `${k}=${esc(String(v))}`).join(', ');
      return `<tr><td>${esc(s.step)}</td><td>${s.elapsed_ms} ms${extra ? ` <span class="muted small">· ${extra}</span>` : ''}</td></tr>`;
    }).join('')}</table></div>`;
}

function renderFeature(d) {
  $('#out').innerHTML = `
    <div class="card">
      <div class="verdict">
        <div>
          <div class="cause">${esc(d.procedure.replace(/_/g, ' '))}</div>
          <div class="meta">${d.conformant ? 'Conformant' : 'Not conformant'} ·
            ${Math.round(d.completion * 100)}% of required steps observed</div>
        </div>
        <div style="margin-left:auto"><span class="chip sev-${esc(d.severity)}">${esc(d.severity)}</span></div>
      </div>
    </div>
    <div class="card">
      <h3>Message sequence — ${esc(d.release)}</h3>
      <div class="steps">${d.steps.map(s => `
        <div class="step ${esc(s.status)}">
          <div class="i">${esc(s.icon)}</div>
          <div><div class="nm">${esc(s.name)}</div><div class="dt">${esc(s.detail || '')}</div></div>
          <div class="sp">${esc(s.spec_ref)}</div>
        </div>`).join('')}</div>
    </div>
    ${d.issues.length ? `<div class="card"><h3>Issues</h3>
      <ul>${d.issues.map(i => `<li>${esc(i)}</li>`).join('')}</ul></div>` : ''}
    ${d.observations.length ? `<div class="card"><h3>Observations</h3>
      <ul>${d.observations.map(o => `<li>${esc(o)}</li>`).join('')}</ul></div>` : ''}`;
}

/* ---------- chrome ---------- */
function busy(on, msg) {
  $('#askBtn').disabled = on || !state.uploadId;
  $('#featBtn').disabled = on || !state.uploadId;
  if (on) $('#out').innerHTML = `<div class="empty"><span class="spinner"></span>${esc(msg || 'Working…')}</div>`;
}
function showError(msg) {
  $('#out').innerHTML = `<div class="card err"><h3>Something went wrong</h3><div>${esc(msg)}</div></div>`;
}

/* ---------- boot ---------- */
renderReleases();
refreshHealth();
setInterval(refreshHealth, 30000);
$('#sampleBtn').addEventListener('click', loadSample);
$('#uploadBtn').addEventListener('click', uploadFiles);
$('#askBtn').addEventListener('click', analyze);
$('#featBtn').addEventListener('click', runFeature);
$('#question').addEventListener('keydown', (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') analyze();
});
$$('.example').forEach(el => el.addEventListener('click', () => {
  $('#question').value = el.textContent.trim();
}));
"""


def render_page(cfg: AppConfig | None = None) -> str:
    """Render the whole SPA as one HTML document."""
    cfg = cfg or get_config()
    # ensure_ascii=False keeps the release glyphs readable in the source; the
    # document declares UTF-8, so they render directly.
    releases = json.dumps(selector_payload(), ensure_ascii=False)
    default = json.dumps(cfg.default_release)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>nr-copilot — 5G NR troubleshooting</title>
<style>{_CSS}</style>
</head>
<body>
<header>
  <h1>nr-copilot</h1>
  <span class="sub">5G NR AI troubleshooting — release-aware, evidence-backed</span>
  <span class="badge"><span class="dot" id="healthDot"></span><span id="healthTxt">checking…</span></span>
</header>

<main>
<aside>
  <h2>3GPP release</h2>
  <div class="releases" id="releases"></div>
  <div class="rel-note" id="relNote"></div>

  <h2>Logs</h2>
  <label for="files">gNB / UE logs (.log .txt), KPI exports (.csv .json),
    binary traces (.bin), or an archive (.zip .7z .tar.gz .gz)</label>
  <input type="file" id="files" multiple
         accept=".log,.txt,.csv,.tsv,.json,.jsonl,.ndjson,.trace,.out,.evt,.bin,.dat,.raw,.dump,.gz,.bz2,.xz,.zip,.7z,.tar,.tgz,.tar.gz,.tar.bz2,.tar.xz">
  <div class="btns">
    <button id="uploadBtn">Upload</button>
    <button id="sampleBtn" class="ghost">Load sample</button>
  </div>
  <div id="uploadInfo" class="small" style="margin-top:13px"></div>

  <h2>Scope</h2>
  <label for="session">Session</label>
  <select id="session"><option value="">Upload logs first</option></select>
  <div class="row">
    <div><label for="ue">UE</label><input id="ue" placeholder="any"></div>
    <div><label for="cell">Cell</label><input id="cell" placeholder="any"></div>
  </div>

  <h2>Ask</h2>
  <textarea id="question" placeholder="Why did UE registration fail?"></textarea>
  <div class="small muted" style="margin-top:7px">
    <span class="example" style="cursor:pointer;text-decoration:underline dotted">Why did UE registration fail?</span><br>
    <span class="example" style="cursor:pointer;text-decoration:underline dotted">What caused the handover failure?</span><br>
    <span class="example" style="cursor:pointer;text-decoration:underline dotted">Why is throughput low when the radio looks healthy?</span>
  </div>
  <div class="btns"><button id="askBtn" disabled>Analyse</button></div>

  <h2>Feature analyzer</h2>
  <label for="procedure">Procedure conformance</label>
  <select id="procedure">
    <option value="RANDOM_ACCESS">Random access</option>
    <option value="RRC_SETUP">RRC setup</option>
    <option value="HANDOVER">Handover</option>
    <option value="BEARER_SETUP">Bearer setup</option>
    <option value="RRC_REESTABLISHMENT">RRC re-establishment</option>
  </select>
  <div class="btns"><button id="featBtn" class="ghost" disabled>Analyse feature</button></div>
</aside>

<section class="output" id="out">
  <div class="empty">
    <div class="big">📡</div>
    <div><strong>Upload a log set, or load the sample, to begin.</strong></div>
    <div class="small" style="margin-top:9px;max-width:460px;margin-inline:auto">
      Every answer names the layer the fault originated at, cites the log lines
      that support it, and quotes the 3GPP clause for the release you selected.
    </div>
  </div>
</section>
</main>

<script>
const RELEASES = {releases};
const DEFAULT_RELEASE = {default};
{_JS}
</script>
</body>
</html>"""
