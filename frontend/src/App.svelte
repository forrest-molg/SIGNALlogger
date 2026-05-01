<script>
  import { onMount, onDestroy } from "svelte";

  const API = "";
  const BUILD = "2026-05-01-C";

  // ── State ─────────────────────────────────────────────────────
  let wizard = { step: "IDLE", found_serials: [], scopes: [] };
  let running = false;
  let streams = [];
  let uptime_s = 0;
  let storageQueue = 0;
  let wizardError = "";
  let wizardWorking = false;

  // Per-serial name/type inputs: { [serial]: { name, type } }
  let assignments = {};

  // event log
  let eventLog = [];
  let prevRestartCounts = {};
  let prevStates = {};

  let pollInterval = null;

  function fmtUptime(s) {
    if (s < 60) return `${Math.round(s)}s`;
    if (s < 3600) return `${Math.floor(s/60)}m ${Math.round(s%60)}s`;
    return `${Math.floor(s/3600)}h ${Math.floor((s%3600)/60)}m`;
  }

  function pushEvent(name, message, kind) {
    const now = new Date().toLocaleTimeString();
    eventLog = [{ time: now, name, message, kind }, ...eventLog].slice(0, 200);
  }

  function applyStatus(data) {
    running = data.running ?? false;
    uptime_s = data.uptime_s ?? 0;
    storageQueue = data.storage_queue ?? 0;
    streams = data.streams ?? [];
    if (data.wizard_step !== undefined && !wizardWorking) {
      wizard = {
        step: data.wizard_step,
        found_serials: data.wizard_found_serials ?? wizard.found_serials,
        scopes: data.wizard_scopes ?? wizard.scopes,
      };
    }
    for (const st of streams) {
      const key = st.stream_name;
      const prevR = prevRestartCounts[key] ?? 0;
      const prevS = prevStates[key] ?? "";
      if (st.restart_count > prevR) pushEvent(key, `Restarted (×${st.restart_count})`, "restart");
      if (prevS === "ACTIVE" && st.state === "ERROR") pushEvent(key, `Error: ${st.last_error ?? "unknown"}`, "error");
      if (prevS === "ERROR"  && st.state === "ACTIVE") pushEvent(key, "Recovered", "recover");
      prevRestartCounts[key] = st.restart_count ?? 0;
      prevStates[key] = st.state ?? "";
    }
  }

  async function fetchStatus() {
    if (wizardWorking) return;
    try {
      const r = await fetch(`${API}/api/status`);
      if (r.ok) applyStatus(await r.json());
    } catch {}
  }

  function initAssignments(serials) {
    const init = {};
    for (const s of serials) {
      init[s] = assignments[s] ?? { name: "", type: "CAN" };
    }
    assignments = init;
  }

  onMount(() => {
    fetchStatus();
    // Auto-scan on load if not already configured
    fetch(`${API}/api/wizard/state`).then(r => r.json()).then(data => {
      wizard = { step: data.step, found_serials: data.found_serials ?? [], scopes: data.scopes ?? [] };
      if (data.step === "IDLE") {
        wizardScan();   // kick off scan automatically
      } else if (data.step === "FOUND") {
        initAssignments(data.found_serials ?? []);  // restore assignment rows
      }
    }).catch(() => {});
    pollInterval = setInterval(fetchStatus, 1500);
  });

  onDestroy(() => clearInterval(pollInterval));

  // ── Wizard actions ─────────────────────────────────────────────

  async function wizardScan() {
    wizardError = "";
    wizardWorking = true;
    wizard = { ...wizard, step: "SCANNING" };
    const controller = new AbortController();
    const abortTimer = setTimeout(() => controller.abort(), 15000);
    try {
      const r = await fetch(`${API}/api/wizard/scan`, { method: "POST", signal: controller.signal });
      clearTimeout(abortTimer);
      const data = await r.json();
      if (!r.ok) { wizardError = data.detail ?? "Scan failed"; wizard = { ...wizard, step: "IDLE" }; wizardWorking = false; return; }
      wizard = { step: data.step, found_serials: data.found_serials ?? [], scopes: wizard.scopes };
      // Initialise blank assignment rows for each found serial
      initAssignments(data.found_serials ?? []);
    } catch (e) {
      clearTimeout(abortTimer);
      wizardError = e.name === "AbortError"
        ? "Scan timed out after 15 s. Unplug and replug the scopes, then try again."
        : String(e);
      wizard = { ...wizard, step: "IDLE" };
    }
    wizardWorking = false;
  }

  async function wizardConfigure() {
    for (const serial of wizard.found_serials) {
      if (!assignments[serial]?.name?.trim()) {
        wizardError = `Enter a name for scope ${serial}`;
        return;
      }
    }
    wizardError = "";
    wizardWorking = true;
    try {
      const body = wizard.found_serials.map(serial => ({
        serial,
        stream_name: assignments[serial].name.trim(),
        signal_type: assignments[serial].type,
      }));
      const r = await fetch(`${API}/api/wizard/configure`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await r.json();
      if (!r.ok) { wizardError = data.detail ?? "Configure failed"; wizardWorking = false; return; }
      wizard = { step: "CONFIGURED", found_serials: wizard.found_serials, scopes: data.scopes ?? [] };
    } catch (e) { wizardError = String(e); }
    wizardWorking = false;
  }

  async function wizardReset() {
    wizardError = "";
    wizardWorking = true;
    try {
      const r = await fetch(`${API}/api/wizard/reset`, { method: "POST" });
      const data = await r.json();
      if (!r.ok) { wizardError = data.detail ?? "Reset failed"; wizardWorking = false; return; }
      wizard = { step: "IDLE", found_serials: [], scopes: [] };
      assignments = {};
      streams = []; eventLog = []; prevRestartCounts = {}; prevStates = {};
      wizardScan();  // immediately re-scan
    } catch (e) { wizardError = String(e); }
    wizardWorking = false;
  }

  // ── Capture control ────────────────────────────────────────────

  let dbTestResult = "";
  let dbTestWorking = false;

  async function testDbConnection() {
    dbTestResult = "";
    dbTestWorking = true;
    try {
      const r = await fetch(`${API}/api/geekom/test`);
      const d = await r.json();
      if (d.ok) {
        dbTestResult = `✓ OK (${d.latency_ms} ms) — ${d.health_url}`;
      } else {
        dbTestResult = `✗ ${d.error ?? `HTTP ${d.http_status}`} — ${d.health_url}`;
      }
    } catch (e) {
      dbTestResult = `✗ ${String(e)}`;
    }
    dbTestWorking = false;
  }

  async function startCapture() {
    try {
      const r = await fetch(`${API}/api/capture/start`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}),
      });
      if (r.ok) applyStatus(await r.json());
    } catch {}
  }

  async function stopCapture() {
    try {
      const r = await fetch(`${API}/api/capture/stop`, { method: "POST" });
      if (r.ok) applyStatus(await r.json());
    } catch {}
  }

  function stateColor(state) {
    if (state === "ACTIVE")  return "#22c55e";
    if (state === "ERROR")   return "#ef4444";
    if (state === "OFFLINE") return "#6b7280";
    return "#94a3b8";
  }

  $: showWizard = wizard.step !== "CONFIGURED" && !running;
</script>

<div class="app">
  <header>
    <div class="brand">
      <span class="brand-icon">⚡</span>
      <span class="brand-name">SIGNAL-logger</span>
    </div>
    <div class="header-right">
      {#if wizard.step === "CONFIGURED"}
        <div class="capture-controls">
          {#if running}
            <button class="btn-stop" on:click={stopCapture}>■ Stop</button>
            <span class="uptime">⏱ {fmtUptime(uptime_s)}</span>
          {:else}
            <button class="btn-start" on:click={startCapture}>▶ Start Capture</button>
          {/if}
          <button class="btn-ghost" on:click={testDbConnection} disabled={dbTestWorking} title="Test SIGNALdb connection">
            {dbTestWorking ? "Testing…" : "🔗 Test DB"}
          </button>
          {#if dbTestResult}
            <span class="db-test-result" class:ok={dbTestResult.startsWith("✓")}>{dbTestResult}</span>
          {/if}
          <button class="btn-ghost" on:click={wizardReset} disabled={running}>⚙ Reconfigure</button>
        </div>
      {/if}
      <a class="btn-signalui" href="http://100.113.84.82:3010" target="_blank" rel="noopener">📊 SIGNAL-ui</a>
    </div>
  </header>

  <main>
    <!-- ── Wizard ─────────────────────────────────────────── -->
    {#if showWizard}
      <div class="wizard-panel">
        <h2>PicoScope Setup</h2>
        <div class="build-stamp">build {BUILD} &middot; state: {wizard.step}</div>

        {#if wizardError}
          <div class="alert-error">{wizardError}</div>
        {/if}

        {#if wizard.step === "SCANNING"}
          <div class="scan-status">
            <span class="spinner"></span>
            Scanning USB for PicoScopes… <span class="scan-note">(up to 8 s)</span>
          </div>

        {:else if wizard.step === "IDLE"}
          <p class="wizard-sub">No PicoScopes detected. Plug in your scope(s) and click Scan.</p>
          <button class="btn-primary" on:click={wizardScan} disabled={wizardWorking}>
            🔍 Scan for PicoScopes
          </button>

        {:else if wizard.step === "FOUND"}
          <p class="wizard-sub">
            Found {wizard.found_serials.length} scope{wizard.found_serials.length > 1 ? "s" : ""}.
            Assign a name and signal type to each, then click Confirm.
          </p>
          <div class="assign-table">
            <div class="assign-header">
              <span>Serial</span><span>Stream name</span><span>Type</span>
            </div>
            {#each wizard.found_serials as serial}
              <div class="assign-row">
                <span class="serial-cell">{serial}</span>
                <input
                  class="name-input"
                  placeholder="e.g. Engine CAN"
                  maxlength="48"
                  bind:value={assignments[serial].name}
                />
                <select bind:value={assignments[serial].type}>
                  <option value="CAN">CAN</option>
                  <option value="AUX">AUX</option>
                </select>
              </div>
            {/each}
          </div>
          <div class="wizard-actions">
            <button class="btn-ghost" on:click={wizardScan} disabled={wizardWorking}>↺ Re-scan</button>
            <button class="btn-success" on:click={wizardConfigure} disabled={wizardWorking}>
              {wizardWorking ? "Saving…" : `✓ Confirm ${wizard.found_serials.length} scope${wizard.found_serials.length > 1 ? "s" : ""}`}
            </button>
          </div>
        {/if}
      </div>
    {/if}

    <!-- ── Stream monitor ─────────────────────────────────── -->
    {#if wizard.step === "CONFIGURED"}
      <div class="streams-grid">
        {#each streams as st}
          <div class="stream-card" style="border-color: {stateColor(st.state)}22">
            <div class="stream-header">
              <span class="stream-dot" style="background:{stateColor(st.state)}"></span>
              <span class="stream-name">{st.stream_name}</span>
              <span class="type-badge" class:aux={st.signal_type === "AUX"}>{st.signal_type}</span>
              {#if st.restart_count > 0}
                <span class="restart-badge">↺ ×{st.restart_count}</span>
              {/if}
              <span class="state-label" style="color:{stateColor(st.state)}">{st.state}</span>
            </div>
            <div class="stream-stats">
              <div class="stat"><span>Windows</span><strong>{st.windows_captured.toLocaleString()}</strong></div>
              <div class="stat"><span>Samples</span><strong>{st.samples_captured.toLocaleString()}</strong></div>
              <div class="stat"><span>Serial</span><strong>{st.device_serial}</strong></div>
            </div>
            {#if st.last_error}
              <div class="stream-error">{st.last_error}</div>
            {/if}
          </div>
        {/each}

        {#if streams.length === 0 && running}
          <div class="no-streams">Waiting for stream data…</div>
        {:else if streams.length === 0}
          <div class="no-streams">No streams configured. Click ▶ Start Capture.</div>
        {/if}
      </div>

      <!-- storage queue indicator -->
      {#if storageQueue > 0}
        <div class="queue-pill">Queue: {storageQueue}</div>
      {/if}

      <!-- event log -->
      {#if eventLog.length > 0}
        <div class="event-log-panel">
          <div class="event-log-title">Event Log</div>
          <div class="event-log-list">
            {#each eventLog as ev}
              <div class="event-row event-{ev.kind}">
                <span class="event-time">{ev.time}</span>
                <span class="event-bus">{ev.name}</span>
                <span class="event-msg">{ev.message}</span>
              </div>
            {/each}
          </div>
        </div>
      {/if}
    {/if}
  </main>
</div>

<style>
  :global(body) { margin:0; background:#0f172a; color:#e2e8f0; font-family:system-ui,sans-serif; }
  .app { min-height:100vh; display:flex; flex-direction:column; }

  header {
    display:flex; align-items:center; justify-content:space-between;
    padding:.75rem 1.5rem; background:#1e293b; border-bottom:1px solid #334155;
  }
  .brand { display:flex; align-items:center; gap:.5rem; font-size:1.2rem; font-weight:700; }
  .brand-icon { font-size:1.4rem; }
  .brand-name { color:#f8fafc; }

  .header-right { display:flex; align-items:center; gap:.75rem; }
  .capture-controls { display:flex; align-items:center; gap:.75rem; flex-wrap:wrap; }
  .db-test-result { font-size:.75rem; color:#f87171; max-width:280px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .db-test-result.ok { color:#22c55e; }
  .btn-signalui {
    padding:.4rem .9rem; border-radius:.4rem; background:#0f766e; color:#ccfbf1;
    text-decoration:none; font-size:.82rem; font-weight:600; white-space:nowrap;
  }
  .btn-signalui:hover { background:#0d6561; }
  .btn-start,.btn-stop,.btn-ghost,.btn-primary,.btn-success {
    padding:.45rem 1rem; border-radius:.4rem; border:none; cursor:pointer;
    font-size:.85rem; font-weight:600;
  }
  .btn-start { background:#22c55e; color:#fff; }
  .btn-stop  { background:#ef4444; color:#fff; }
  .btn-ghost { background:transparent; border:1px solid #475569; color:#cbd5e1; }
  .btn-ghost:disabled { opacity:.4; cursor:default; }
  .btn-primary { background:#3b82f6; color:#fff; }
  .btn-primary:disabled { opacity:.5; cursor:default; }
  .btn-success { background:#22c55e; color:#fff; }
  .btn-success:disabled { opacity:.5; cursor:default; }
  .uptime { color:#94a3b8; font-size:.85rem; }

  main { padding:1.5rem; flex:1; }

  /* Wizard */
  .wizard-panel {
    max-width:560px; margin:0 auto; background:#1e293b;
    border-radius:.6rem; padding:2rem; border:1px solid #334155;
  }
  .wizard-panel h2 { margin:0 0 .5rem; font-size:1.3rem; }
  .wizard-sub { color:#94a3b8; margin:0 0 1.5rem; font-size:.9rem; }
  .alert-error {
    background:#450a0a; color:#fca5a5; border:1px solid #7f1d1d;
    border-radius:.4rem; padding:.5rem .75rem; margin-bottom:1rem; font-size:.85rem;
  }
  .scope-list { display:flex; flex-direction:column; gap:.5rem; margin-bottom:1.2rem; }
  .scope-chip {
    display:flex; align-items:center; gap:.6rem;
    background:#0f172a; border-radius:.4rem; padding:.5rem .75rem;
    border:1px solid #334155;
  }
  .scope-slot { font-size:.75rem; color:#64748b; width:1.5rem; }
  .type-badge {
    font-size:.7rem; font-weight:700; padding:.1rem .4rem;
    border-radius:.25rem; background:#1d4ed8; color:#bfdbfe;
  }
  .type-badge.aux { background:#9a3412; color:#fed7aa; }
  .build-stamp { font-size:0.7rem; color:#475569; margin-bottom:0.75rem; letter-spacing:0.03em; }
  .scan-note { color:#64748b; font-style:italic; }
  .scan-status {
    display:flex; align-items:center; gap:.75rem;
    color:#94a3b8; font-size:.9rem; margin:.75rem 0;
  }
  .spinner {
    display:inline-block; width:16px; height:16px; border-radius:50%;
    border:2px solid #334155; border-top-color:#3b82f6;
    animation:spin .8s linear infinite; flex-shrink:0;
  }
  @keyframes spin { to { transform:rotate(360deg); } }

  /* Assign table */
  .assign-table { display:flex; flex-direction:column; gap:0; margin:.75rem 0 1rem; border:1px solid #334155; border-radius:.5rem; overflow:hidden; }
  .assign-header {
    display:grid; grid-template-columns:10rem 1fr 6rem;
    gap:.75rem; padding:.5rem .75rem;
    background:#0f172a; color:#64748b; font-size:.75rem; font-weight:600; text-transform:uppercase; letter-spacing:.04em;
  }
  .assign-row {
    display:grid; grid-template-columns:10rem 1fr 6rem;
    gap:.75rem; padding:.5rem .75rem; align-items:center;
    border-top:1px solid #1e293b;
  }
  .assign-row:first-of-type { border-top:1px solid #334155; }
  .serial-cell { font-family:monospace; font-size:.82rem; color:#94a3b8; }
  .name-input, .assign-row select {
    background:#0f172a; border:1px solid #475569; border-radius:.35rem;
    padding:.35rem .5rem; color:#f1f5f9; font-size:.85rem; width:100%; box-sizing:border-box;
  }
  .name-input:focus, .assign-row select:focus { outline:1px solid #3b82f6; border-color:#3b82f6; }
  .wizard-actions { display:flex; gap:.75rem; justify-content:flex-end; }

  /* Stream monitor */
  .streams-grid { display:flex; flex-wrap:wrap; gap:1rem; }
  .stream-card {
    flex:1 1 260px; background:#1e293b;
    border-radius:.6rem; border:1px solid transparent;
    padding:1rem; min-width:240px;
  }
  .stream-header {
    display:flex; align-items:center; gap:.5rem; margin-bottom:.75rem;
  }
  .stream-dot { width:10px; height:10px; border-radius:50%; flex-shrink:0; }
  .stream-name { font-weight:600; flex:1; }
  .state-label { font-size:.75rem; font-weight:700; margin-left:auto; }
  .restart-badge {
    font-size:.7rem; background:#92400e; color:#fde68a;
    padding:.1rem .4rem; border-radius:.25rem; font-weight:700;
  }
  .stream-stats { display:flex; gap:1rem; }
  .stat { display:flex; flex-direction:column; font-size:.78rem; gap:.1rem; }
  .stat span { color:#64748b; }
  .stat strong { color:#f1f5f9; font-size:.85rem; }
  .stream-error { color:#f87171; font-size:.78rem; margin-top:.5rem; }
  .no-streams { color:#64748b; font-style:italic; margin:.5rem; }
  .queue-pill {
    display:inline-block; margin-top:.75rem;
    background:#1e293b; border:1px solid #475569;
    border-radius:1rem; padding:.2rem .75rem;
    font-size:.78rem; color:#94a3b8;
  }

  /* Event log */
  .event-log-panel {
    margin-top:1.5rem; background:#1e293b;
    border-radius:.6rem; border:1px solid #334155; padding:1rem;
  }
  .event-log-title { font-weight:600; font-size:.9rem; margin-bottom:.6rem; color:#94a3b8; }
  .event-log-list { display:flex; flex-direction:column; gap:.2rem; max-height:220px; overflow-y:auto; }
  .event-row {
    display:flex; gap:.75rem; font-size:.8rem;
    border-left:3px solid #334155; padding:.2rem .5rem;
  }
  .event-time { color:#475569; width:5rem; flex-shrink:0; }
  .event-bus  { font-weight:600; width:10rem; flex-shrink:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .event-msg  { color:#cbd5e1; }
  .event-restart { border-color:#d97706; }
  .event-error   { border-color:#ef4444; }
  .event-recover { border-color:#22c55e; }
</style>
