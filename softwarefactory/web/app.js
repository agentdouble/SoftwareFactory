const $ = (selector) => document.querySelector(selector);
const names = {coordinator: 'Coordinateur', worker: 'Worker', reviewer: 'Vérificateur', diagnostician: 'Diagnostic', 'design-reviewer': 'Revue design', 'bug-hunter': 'Chasseur de bugs', 'qa-auditor': 'Audit QA'};
const glyphs = {coordinator: '◇', worker: '›_', reviewer: '✓', diagnostician: '?', 'design-reviewer': '◉', 'bug-hunter': '!', 'qa-auditor': '◎'};
const labels = {
  queued: 'En file', running: 'En cours', clarify: 'Question en attente', retry: 'Nouvel essai',
  verified: 'Vérifiée', failed: 'Échec', approved: 'Approuvée', pr_opened: 'PR ouverte', merged: 'Fusionnée',
  interrupted: 'Interrompue', working: 'Actif', done: 'Terminé', error: 'En échec', stopped: 'Interrompu'
};
const clock = new Intl.DateTimeFormat('fr-FR', {hour: '2-digit', minute: '2-digit', second: '2-digit'});
let lastJobs = '', lastJob = '', charts = [], timer, requestNumber = 0;
const expanded = new Set();

function element(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
function badge(state, cls) {
  const node = element('span', cls, labels[state] || state);
  node.dataset.state = state;
  return node;
}
function hour(stamp) {
  return clock.format(new Date(stamp));
}
function duration(ms) {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return seconds + ' s';
  return Math.floor(seconds / 60) + ' min ' + String(seconds % 60).padStart(2, '0') + ' s';
}

function makeRun(run) {
  const box = element('section', 'run');
  const head = element('div', 'run-head');
  head.append(element('strong', '', 'Tentative ' + run.attempt), element('time', '', hour(run.start)));
  box.append(head);
  const chart = {start: Date.parse(run.start), lines: []};
  charts.push(chart);
  for (const agent of run.agents) {
    const row = element(agent.instructions ? 'button' : 'div', 'agent');
    row.dataset.role = agent.role;
    const name = element('div', 'agent-name');
    const icon = element('span', 'glyph', glyphs[agent.role]);
    icon.setAttribute('aria-hidden', 'true');
    const copy = element('div', 'agent-text');
    copy.append(element('div', 'agent-title', agent.task || names[agent.role]));
    const meta = [];
    if (agent.task) meta.push(names[agent.role]);
    if (agent.pid) meta.push('PID ' + agent.pid);
    if (agent.depends.length) meta.push('Après ' + agent.depends.join(', '));
    if (meta.length) copy.append(element('div', 'role-label', meta.join(' · ')));
    name.append(icon, copy);
    const timing = element('div', 'agent-timing');
    const track = element('div', 'track');
    const bar = element('span', agent.state === 'working' ? 'bar live' : 'bar');
    const time = element('span', 'tick');
    track.append(bar);
    timing.append(track, time);
    row.append(name, timing, badge(agent.state, 'status'));
    box.append(row);
    if (agent.instructions) {
      const key = 'mission-' + run.seq + '-' + agent.task;
      const mission = element('p', 'mission', agent.instructions);
      mission.id = key;
      mission.hidden = !expanded.has(key);
      row.type = 'button';
      row.setAttribute('aria-controls', key);
      row.setAttribute('aria-expanded', String(!mission.hidden));
      row.addEventListener('click', () => {
        mission.hidden = !mission.hidden;
        if (mission.hidden) expanded.delete(key);
        else expanded.add(key);
        row.setAttribute('aria-expanded', String(!mission.hidden));
      });
      box.append(mission);
    }
    chart.lines.push({agent, bar, time});
  }
  if (!run.agents.length) box.append(element('p', 'none', 'Aucun agent lancé durant cette tentative.'));
  return box;
}

function updateCharts() {
  const now = Date.now();
  for (const chart of charts) {
    const ends = chart.lines.map(({agent}) => Date.parse(agent.end) ||
      (agent.state === 'working' ? now : Date.parse(agent.start)) || chart.start);
    const span = Math.max(1, ...ends.map(end => end - chart.start));
    chart.lines.forEach(({agent, bar, time}, index) => {
      const start = Date.parse(agent.start);
      const left = Math.max(0, Math.min(99, 100 * ((start || ends[index]) - chart.start) / span));
      bar.style.left = left + '%';
      bar.style.width = Math.min(100 - left, start ? Math.max(0, 100 * (ends[index] - start) / span) : 0) + '%';
      const label = start && (agent.end || agent.state === 'working') ? duration(ends[index] - start) :
        agent.end ? hour(agent.end) : 'Durée inconnue';
      if (time.textContent !== label) time.textContent = label;
    });
  }
}

function render(data) {
  const selected = location.hash.slice(1);
  const optionsKey = JSON.stringify(data.jobs);
  if (optionsKey !== lastJobs) {
    lastJobs = optionsKey;
    const options = [new Option('Suivre la demande active', '')];
    for (const job of data.jobs) {
      options.push(new Option(job.project + ' · ' + job.title + ' · ' + job.id.slice(0, 8), job.id));
    }
    $('#job-picker').replaceChildren(...options);
  }
  $('#job-picker').value = selected;
  const job = data.job;
  $('#workspace').hidden = !job;
  $('#notice').hidden = Boolean(job);
  if (!job) $('#notice').textContent = 'Aucune demande enregistrée. Les prochaines apparaîtront ici.';
  const key = JSON.stringify(job);
  if (key !== lastJob) {
    lastJob = key;
    charts = [];
    $('#request-info').replaceChildren();
    if (job) {
      const line = element('div', 'job-line');
      line.append(element('span', 'project', job.project), element('span', 'tag', job.id.slice(0, 8)), badge(job.state, 'tag'));
      $('#request-info').append(line, element('p', 'brief', job.request));
      const focused = document.activeElement.getAttribute('aria-controls');
      $('#runs').replaceChildren(...[...job.runs].reverse().map(makeRun));
      if (focused) document.querySelector('[aria-controls="' + CSS.escape(focused) + '"]')?.focus({preventScroll:true});
      if (!job.runs.length) $('#runs').append(element('p', 'none', 'En attente du premier lancement.'));
      const active = job.runs.flatMap(run => run.agents).filter(agent => agent.state === 'working').length;
      $('#working').textContent = active + (active > 1 ? ' actifs' : ' actif');
      $('#working').classList.toggle('active', active > 0);
      const rows = job.journal.map(event => {
        const row = element('div', 'log-row');
        row.dataset.kind = event.kind;
        const message = event.text.length > 165 ? event.text.slice(0, 162) + '…' : event.text;
        row.append(element('time', 'log-time', hour(event.time)), element('p', '', message));
        if (message !== event.text) row.title = event.text;
        return row;
      });
      $('#journal').replaceChildren(...rows);
      const detail = job.question || job.feedback;
      $('#feedback').hidden = !detail;
      $('#feedback summary').textContent = job.question ? 'Question du coordinateur' : 'Diagnostic de la demande';
      $('#feedback pre').textContent = detail;
    }
  }
  updateCharts();
}

let serviceLoaded = null, serviceBusy = false;

function renderService(service) {
  const btn = $('#service-toggle');
  if (!btn || !service) return;
  serviceLoaded = Boolean(service.loaded);
  btn.hidden = false;
  btn.disabled = serviceBusy;
  btn.dataset.action = serviceLoaded ? 'stop' : 'launch';
  btn.textContent = serviceBusy ? '…' : (serviceLoaded ? 'Stop' : 'Launch');
}

async function refreshService() {
  try {
    const response = await fetch('/api/service', {cache: 'no-store'});
    if (!response.ok) return;
    renderService(await response.json());
  } catch {}
}

async function toggleService() {
  if (serviceBusy || serviceLoaded === null) return;
  serviceBusy = true;
  renderService({loaded: serviceLoaded});
  const endpoint = serviceLoaded ? '/api/service/stop' : '/api/service/launch';
  try {
    const response = await fetch(endpoint, {method: 'POST', cache: 'no-store'});
    if (response.ok) renderService(await response.json());
  } finally {
    serviceBusy = false;
    await refreshService();
  }
}

async function refresh() {
  clearTimeout(timer);
  const version = ++requestNumber;
  const id = location.hash.slice(1);
  try {
    const response = await fetch('/api/watch' + (id ? '?job=' + encodeURIComponent(id) : ''), {cache: 'no-store'});
    if (version !== requestNumber) return;
    if (response.status === 404 && id) {
      history.replaceState(null, '', location.pathname);
      return refresh();
    }
    if (!response.ok) throw Error();
    const data = await response.json();
    if (version !== requestNumber) return;
    render(data);
    refreshService();
    $('#connection').textContent = 'En direct';
    $('#connection').dataset.up = 'true';
  } catch {
    if (version !== requestNumber) return;
    $('#connection').textContent = 'Connexion interrompue';
    $('#connection').dataset.up = 'false';
  } finally {
    if (version === requestNumber) timer = setTimeout(refresh, document.hidden ? 4000 : 1000);
  }
}
$('#service-toggle')?.addEventListener('click', toggleService);
$('#job-picker').addEventListener('change', event => { location.hash = event.target.value; });
window.addEventListener('hashchange', refresh);
document.addEventListener('visibilitychange', refresh);
refresh();
