(function () {
  'use strict';
  const { createApp, reactive, computed, ref, watch, onMounted, onBeforeUnmount, nextTick } = Vue;
  const rawBridge = window.Bridge;
  const scopedCommand = (cmd) => /^(wb|local|mobile)\./.test(cmd) || ['app.openFolder', 'app.openMobileHelp'].includes(cmd);
  const B = { ...rawBridge,
    async call(cmd, args = {}) {
      const id = scopedCommand(cmd) ? (args.workbenchId || store.selectedWorkbench) : null;
      const epoch = store.accountEpoch;
      if (id && store.workbenchItems.length && !store.workbenchItems.some((item) => item.id === id)) throw new Error('此账号没有对应工作室权限。');
      const result = await rawBridge.call(cmd, id ? { ...args, workbenchId: id } : args);
      if (id && epoch !== store.accountEpoch) throw new Error('账号已切换，请重新操作。');
      if (result && result.status && id) { store.contexts[id].local = result.status; result.workbenchId = id; }
      return result;
    },
    send(cmd, args) { B.call(cmd, args).catch(() => {}); }
  };

  // ---------------------------------------------------------------- helpers
  const METHOD_LABELS = {
    read_file: '读取文件', write_file: '写入文件', edit_file: '修改文件', search_files: '搜索文件',
    list_directory: '查看目录', list_dir: '查看目录', make_directory: '新建文件夹', move_file: '移动文件',
    read_image: '查看图片', get_context: '读取环境信息', desktop: '桌面操作', desktop_release: '结束桌面操作',
    start_process: '启动程序', write_stdin: '向程序输入', read_output: '读取程序输出', execute_command: '运行命令',
    start_task: '启动任务', check_status: '查看任务', kill_process: '结束进程', fs_open_write: '上传文件',
    fs_write: '上传文件', fs_commit: '完成上传', fs_abort: '取消上传', fs_read: '下载文件', fs_stat: '查看文件信息'
  };
  const methodLabel = (m) => METHOD_LABELS[m] || m || '操作';
  const taskStatus = (value) => ({ running: '运行中', succeeded: '已完成', completed: '已完成', done: '已完成', cancelled: '已停止', stopped: '已停止', terminated: '已停止', failed: '失败', error: '失败', timed_out: '已超时', unknown: '待核实', not_running: '未运行' })[value] || (value ? '状态：' + value : '暂无状态');
  function relTime(ms, now) {
    if (!ms) return '';
    const s = Math.max(0, Math.round((now - ms) / 1000));
    if (s < 45) return '刚刚';
    if (s < 3600) return Math.round(s / 60) + ' 分钟前';
    const d = new Date(ms), t = new Date(now);
    const hm = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
    if (d.toDateString() === t.toDateString()) return hm;
    return (d.getMonth() + 1) + '月' + d.getDate() + '日 ' + hm;
  }
  const mmss = (sec) => Math.floor(sec / 60) + ':' + String(sec % 60).padStart(2, '0');
  const authMode = (local) => local && ['hybrid', 'off'].includes(local.authMode) ? local.authMode : 'totp';
  const greeting = (now) => { const h = new Date(now).getHours(); return h < 5 ? '夜深了' : h < 11 ? '早上好' : h < 13 ? '中午好' : h < 18 ? '下午好' : '晚上好'; };
  const markHtml = (id) => id === 't3' ? window.MARKS.t3 : window.MARKS.orca;

  // Server telemetry formatting. Bandwidth is shown in bits, memory and disk in bytes.
  const finite = (v) => typeof v === 'number' && isFinite(v);
  const pct = (used, total) => total > 0 && finite(used) ? Math.max(0, Math.min(100, used / total * 100)) : 0;
  const trim0 = (text) => text.replace(/\.0+$/, '');
  function bytesParts(b) {
    if (!finite(b) || b < 0) return ['—', ''];
    const gb = b / 1073741824;
    if (gb >= 100) return [String(Math.round(gb)), 'GB'];
    if (gb >= 1) return [trim0(gb.toFixed(1)), 'GB'];
    return [String(Math.round(b / 1048576)), 'MB'];
  }
  const fmtBytes = (b) => bytesParts(b).join(' ');
  function rateParts(bytesPerSec) {
    const bits = Math.max(0, bytesPerSec || 0) * 8;
    if (bits >= 1e9) return [trim0((bits / 1e9).toFixed(2)), 'Gbps'];
    if (bits >= 1e6) return [trim0((bits / 1e6).toFixed(bits >= 1e8 ? 0 : 1)), 'Mbps'];
    if (bits >= 1e3) return [String(Math.round(bits / 1e3)), 'Kbps'];
    return [String(Math.round(bits)), 'bps'];
  }
  const fmtRate = (bytesPerSec) => rateParts(bytesPerSec).join(' ');
  const fmtBits = (bits) => fmtRate(bits / 8);
  function fmtUptime(sec) {
    if (!finite(sec) || sec <= 0) return '';
    const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600);
    if (d >= 1) return d + ' 天' + (d < 10 && h ? ' ' + h + ' 小时' : '');
    return h >= 1 ? h + ' 小时' : Math.max(1, Math.round(sec / 60)) + ' 分钟';
  }
  const level = (value, warn, bad) => value >= bad ? 'bad' : value >= warn ? 'warn' : 'ok';
  const worst = (...levels) => levels.includes('bad') ? 'bad' : levels.includes('warn') ? 'warn' : 'ok';
  const average = (values) => { const v = values.filter(finite); return v.length ? v.reduce((a, b) => a + b, 0) / v.length : 0; };
  function serverView(s, now, signedIn) {
    const x = s.sample;
    const view = { state: s.state, visible: signedIn && s.state !== 'forbidden' && s.state !== 'signedOut', hasData: !!x, stale: false };
    if (!x) return view;
    view.stale = s.state === 'error' || now - s.fetchedAt > 45000;
    const c = x.cpu || {}, m = x.memory || {}, d = x.disk || {}, n = x.network || {}, h = x.host || {};
    const cpuPct = finite(c.percent) ? c.percent : 0;
    view.cpu = { pct: cpuPct, level: level(cpuPct, 70, 90), cores: c.cores || 0, load1: finite(c.load1) ? c.load1 : null,
      load5: finite(c.load5) ? c.load5 : null, load15: finite(c.load15) ? c.load15 : null, avg: average(s.history.cpu) };
    const total = m.totalBytes || 0;
    const available = finite(m.availableBytes) ? m.availableBytes : Math.max(0, total - (m.usedBytes || 0));
    const used = finite(m.usedBytes) ? m.usedBytes : Math.max(0, total - available);
    const cache = Math.max(0, Math.min(m.cachedBytes || 0, available));
    view.mem = { total, used, available, cache, free: Math.max(0, available - cache), pct: pct(used, total), cachePct: pct(cache, total), level: level(pct(used, total), 80, 92) };
    view.disk = { total: d.totalBytes || 0, used: d.usedBytes || 0, pct: pct(d.usedBytes, d.totalBytes), level: level(pct(d.usedBytes, d.totalBytes), 85, 95) };
    view.swap = { total: m.swapTotalBytes || 0, used: m.swapUsedBytes || 0, pct: pct(m.swapUsedBytes, m.swapTotalBytes), level: level(pct(m.swapUsedBytes, m.swapTotalBytes), 50, 80) };
    const tx = n.txBytesPerSec || 0, rx = n.rxBytesPerSec || 0, txCap = n.txCapacityBitsPerSec || 0;
    const txPct = txCap ? Math.min(100, tx * 8 / txCap * 100) : null;
    const peakTx = Math.max(tx, ...s.history.tx.filter(finite));
    view.net = { tx, rx, txCap, rxCap: n.rxCapacityBitsPerSec || 0, txPct, peakTx,
      barPct: txPct !== null ? txPct : (peakTx ? tx / peakTx * 100 : 0), level: txPct === null ? 'ok' : level(txPct, 80, 95) };
    view.load = { level: view.cpu.cores && view.cpu.load1 !== null ? level(view.cpu.load1 / view.cpu.cores * 100, 80, 120) : 'ok',
      pct: view.cpu.cores && view.cpu.load1 !== null ? Math.min(100, view.cpu.load1 / view.cpu.cores * 100) : 0 };
    view.host = { name: h.name || '', uptime: fmtUptime(h.uptimeSec) };
    // Optional proxy protection monitoring. "local_ready" only means the local
    // components are up; egress and kernel protection are not verified by the server.
    const pp = x.proxyProtection;
    view.proxy = !pp ? null : {
      enabled: !!pp.enabled,
      cls: pp.state === 'local_ready' ? '' : pp.state === 'degraded' ? 'bad' : 'unknown',
      title: pp.state === 'local_ready' ? '本地组件就绪' : pp.state === 'degraded' ? '保护组件异常' : '状态暂不可用',
      note: pp.state === 'local_ready' ? '出口和内核保护未验证' : pp.state === 'degraded' ? '有组件或监听没有就绪' : '',
      checked: !pp.checkedAt ? '尚未检查' : (Math.max(0, Math.round((now - pp.checkedAt) / 1000)) < 60
        ? Math.max(0, Math.round((now - pp.checkedAt) / 1000)) + ' 秒前检查' : Math.round((now - pp.checkedAt) / 60000) + ' 分钟前检查')
    };
    const lv = worst(view.cpu.level, view.mem.level, view.net.level);
    view.verdict = { level: lv, text: lv === 'bad'
      ? (view.mem.level === 'bad' ? '内存紧张，先别开大任务' : view.cpu.level === 'bad' ? 'CPU 已满载，新任务会排队' : '出带宽已占满，网页会变慢')
      : lv === 'warn' ? (view.cpu.level === 'ok' && view.mem.level === 'ok' ? '出带宽偏高，下载会变慢' : '负载偏高，大任务会变慢')
      : '资源充足，可以运行新任务' };
    view.rtt = s.rttMs ? Math.round(s.rttMs) + ' ms' : '';
    const age = Math.max(0, Math.round((now - s.fetchedAt) / 1000));
    view.updated = age < 2 ? '刚刚更新' : age < 60 ? age + ' 秒前更新' : Math.round(age / 60) + ' 分钟前更新';
    return view;
  }

  // ---------------------------------------------------------------- state
  const freshWorkbench = () => ({
    runtime: { phase: 'Idle', remaining: 0, canDisconnect: false },
    wb: { busy: false, loaded: false, ready: false, navigating: false, crashed: false, canBack: false, canForward: false, title: '', error: '', notice: '' },
    local: null, pcPresence: null, mobile: { qr: '', expiresAt: 0, claimed: false }, busy: {}, wbManualDisconnect: false,
    snap: { image: '', bg: '', skin: '', w: 0, h: 0, dpr: 1, stale: true }
  });
  const store = reactive({
    accountEpoch: 0, selectedWorkbench: 'orca', workbenchItems: [], contexts: { orca: freshWorkbench(), t3: freshWorkbench() },
    ready: false,
    closing: false,
    page: 'home',
    account: { signedIn: false, busy: false, configured: false, serverUrl: '', serverEditable: true, username: '', role: '', displayName: '', instanceId: '', error: '', remember: false, canViewInstanceInventory: false, canManageAccounts: false, canCreateIsolatedInstance: false },
    app: { version: '', buildId: '', configured: false, problem: '', host: '', canRegister: false, devMode: false, dataRoot: '', backendRoot: '' },
    settings: { closeAction: 'tray', autoOpenWorkbench: false, preloadWorkbench: true, autoConnectLocal: false, startWithWindows: false, autoCheckUpdates: true, sidebarCollapsed: false, theme: savedTheme() },
    profile: { loaded: false, displayName: '', avatar: '', updatedAt: null },
    proxyPref: null,
    window: { maximized: false, active: true },
    get runtime() { return this.contexts[this.selectedWorkbench].runtime; }, set runtime(value) { this.contexts[this.selectedWorkbench].runtime = value; },
    get wb() { return this.contexts[this.selectedWorkbench].wb; }, set wb(value) { this.contexts[this.selectedWorkbench].wb = value; },
    get wbManualDisconnect() { return this.contexts[this.selectedWorkbench].wbManualDisconnect; }, set wbManualDisconnect(value) { this.contexts[this.selectedWorkbench].wbManualDisconnect = value; },
    legacy: { running: false, serviceBusy: false },
    get local() { return this.contexts[this.selectedWorkbench].local; }, set local(value) { this.contexts[this.selectedWorkbench].local = value; },
    update: { enabled: false, state: 'disabled', message: '', current: '', available: '', notes: '', progress: 0, lastChecked: 0 },
    get mobile() { return this.contexts[this.selectedWorkbench].mobile; }, set mobile(value) { this.contexts[this.selectedWorkbench].mobile = value; },
    get busy() { return this.contexts[this.selectedWorkbench].busy; }, set busy(value) { this.contexts[this.selectedWorkbench].busy = value; },
    notice: null,
    modal: null,
    overlayPreview: '',
    server: freshServer(),
    inventory: { loading: false, data: null, error: '', view: 'instances' },
    creation: freshCreation(),
    accounts: freshAccounts(),
    now: Date.now()
  });
  function freshServer() { return { state: 'idle', sample: null, history: { cpu: [], mem: [], rx: [], tx: [] }, lastT: 0, rttMs: 0, fetchedAt: 0, failures: 0, error: '' }; }
  function freshAccounts() { return { loading: false, loaded: false, error: '', accounts: [], invites: [], instances: [], audit: [], busy: {}, lastSecret: null }; }

  // Inventory & account management are account-wide. Never attach the selected workbench to these calls.
  const canManageAccounts = computed(() => store.account.signedIn && store.account.canManageAccounts === true);
  const canViewInventory = computed(() => store.account.signedIn && (store.account.canViewInstanceInventory === true || store.account.canManageAccounts === true));
  const canCreateIsolated = computed(() => canViewInventory.value && (store.inventory.data?.canCreateIsolatedInstance === true || store.account.canCreateIsolatedInstance === true) && !store.closing);
  let inventoryGeneration = 0, accountsGeneration = 0;
  function clearAccounts() {
    accountsGeneration++;
    store.accounts = freshAccounts();
  }
  function clearInventory() {
    inventoryGeneration++;
    Object.assign(store.inventory, { loading: false, data: null, error: '', view: 'instances' });
    clearCreation();
    clearAccounts();
    if (store.page === 'instances') store.page = 'home';
  }
  async function refreshAccounts() {
    if (!canManageAccounts.value || store.accounts.loading) return;
    const generation = ++accountsGeneration, epoch = store.accountEpoch;
    store.accounts.loading = true; store.accounts.error = '';
    const current = () => generation === accountsGeneration && epoch === store.accountEpoch && canManageAccounts.value;
    try {
      const reply = await B.call('accounts.list');
      if (current()) {
        store.accounts.accounts = Array.isArray(reply?.accounts) ? reply.accounts : [];
        store.accounts.invites = Array.isArray(reply?.invites) ? reply.invites : [];
        store.accounts.instances = Array.isArray(reply?.instances) ? reply.instances : [];
        store.accounts.audit = Array.isArray(reply?.audit) ? reply.audit : [];
        store.accounts.loaded = true;
      }
    } catch (error) {
      if (current()) store.accounts.error = (error && error.message) || '读取账号列表失败，请稍后重试。';
    } finally { if (current()) store.accounts.loading = false; }
  }
  function inventoryData(value) {
    if (!value || !['instances', 'agents', 'devices'].every((key) => Array.isArray(value[key]))) throw new Error('工作室清单格式不完整，请稍后刷新。');
    const text = (v) => typeof v === 'string' ? v : '';
    const rows = (values) => values.filter((v) => v && typeof v.id === 'string' && v.id);
    return {
      updatedAt: finite(value.updatedAt) && value.updatedAt > 0 ? value.updatedAt : 0,
      canCreateIsolatedInstance: value.canCreateIsolatedInstance === true,
      instances: rows(value.instances).map((v) => ({ id: v.id, name: text(v.name) || v.id, kind: text(v.kind), isolation: text(v.isolation), managed: v.managed === true, serviceState: text(v.serviceState) })),
      agents: rows(value.agents).map((v) => ({ id: v.id, name: text(v.name) || v.id, provider: text(v.provider), instanceIds: Array.isArray(v.instanceIds) ? [...new Set(v.instanceIds.filter((id) => typeof id === 'string'))] : [] })),
      devices: rows(value.devices).map((v) => ({ id: v.id, name: text(v.name) || v.id, connections: Array.isArray(v.connections) ? v.connections.filter((c) => c && typeof c.instanceId === 'string').map((c) => ({ instanceId: c.instanceId, online: c.online === true ? true : c.online === false ? false : null })) : [] }))
    };
  }
  async function refreshInventory() {
    if (!canViewInventory.value || store.inventory.loading) return;
    const generation = ++inventoryGeneration, epoch = store.accountEpoch;
    store.inventory.loading = true; store.inventory.error = '';
    const current = () => generation === inventoryGeneration && epoch === store.accountEpoch && canViewInventory.value;
    try {
      const reply = await B.call('instance.inventory');
      if (current()) {
        store.inventory.data = inventoryData(reply);
        if (canCreateIsolated.value) {
          if (store.page === 'instances') refreshCreationJobs();
        } else clearCreation();
      }
    } catch (error) {
      if (current()) {
        store.inventory.data = null;
        store.inventory.error = error && error.message || '实例清单读取失败，请重试。';
        hideCreationForm();
      }
    } finally { if (current()) store.inventory.loading = false; }
  }

  // Creation state lives only in this window and belongs to the active account.
  const creationChecks = [
    ['diskHeadroom', '可用磁盘至少 20 GiB'], ['memoryHeadroom', '可用内存至少达到实例内存上限'],
    ['templateFiles', '运行模板齐备'], ['exitGuard', '出口防护正常'],
    ['egressSocket', '隔离出口可用'], ['accountGateway', '登录入口正常']
  ];
  const creationStates = {
    pending_confirmation: ['等待提交确认', 'amber', 0], queued: ['已排队', 'blue', 1],
    running: ['正在创建', 'blue', 2], succeeded: ['已创建', 'green', 3], failed: ['创建失败', 'red', 3],
    destroyed: ['已销毁', 'gray', 3]
  };
  function freshCreation() { return { form: null, jobs: [], loading: false, error: '', nextPoll: 0, lifecycleBusy: {} }; }
  function clearCreation() { hideCreationForm(); store.creation = freshCreation(); }
  function hideCreationForm() {
    const form = store.creation.form;
    if (!form) return;
    form.password = ''; form.showPassword = false; form.passwordLocked = false; form.open = false;
    if (!form.requestId) store.creation.form = null;
  }
  function openCreationForm() {
    if (!canCreateIsolated.value) return;
    if (!store.creation.form) store.creation.form = { name: '', kind: 'orca', password: '', showPassword: false, passwordLocked: false, preview: null, busy: '', error: '', requestId: '', operationId: '', open: true };
    else store.creation.form.open = true;
    nextTick(() => document.getElementById?.('creation-name')?.focus());
  }
  const creationCall = (action, params) => B.call('instance.creation', { action, params });
  const currentCreation = (creation, epoch) => canCreateIsolated.value && store.accountEpoch === epoch && store.creation === creation;
  const allCreationChecksPass = (preview) => !!preview && creationChecks.every(([key]) => preview.existingTemplateChecks?.[key] === true);
  const jobActive = (job) => (creationStates[job.state]?.[2] ?? 3) < 3;
  const randomHex = (size) => Array.from(window.crypto.getRandomValues(new Uint8Array(size)), (value) => value.toString(16).padStart(2, '0')).join('');
  function validCreationText(text, minimum, maximum, password = false) {
    const chars = Array.from(text);
    return chars.length >= minimum && chars.length <= maximum && chars.every((char) => char === ' ' || !(password ? /[\p{C}\p{Z}]/u : /[\p{C}\p{Zl}\p{Zp}]/u).test(char));
  }
  function setJob(creation, job) {
    if (!job || !Object.hasOwn(creationStates, job.state) || !/^[0-9a-f]{32}$/.test(job.operationId)) throw new Error('服务器返回的创建进度无法识别。');
    const index = creation.jobs.findIndex((row) => row.operationId === job.operationId);
    if (index < 0) creation.jobs.unshift(job);
    else if (creationStates[job.state][2] > creationStates[creation.jobs[index].state][2] || job.state === creation.jobs[index].state) creation.jobs[index] = job;
    const form = creation.form;
    if (form?.requestId && (form.operationId === job.operationId || (!form.operationId && form.preview?.name === job.name))) {
      form.operationId = job.operationId;
      if (job.state !== 'pending_confirmation') { form.password = ''; creation.form = null; }
    }
  }
  async function refreshCreationJobs(operationId) {
    const target = store.creation, epoch = store.accountEpoch;
    if (!canCreateIsolated.value || target.loading || target.form?.busy === 'create') return;
    const initial = new Set(target.jobs.map((job) => job.operationId));
    const completed = new Set(target.jobs.filter((job) => job.state === 'succeeded').map((job) => job.operationId));
    let refreshList = false;
    target.loading = true;
    target.error = '';
    try {
      const reply = await creationCall(operationId ? 'status' : 'recent', operationId ? { operationId } : {});
      if (!currentCreation(target, epoch)) return;
      if (operationId) setJob(target, reply);
      else {
        if (!Array.isArray(reply?.jobs)) throw new Error('服务器返回的创建记录无法识别。');
        for (const job of reply.jobs) setJob(target, job);
        const returned = new Set(reply.jobs.map((job) => job.operationId));
        const indexed = new Map(target.jobs.map((job) => [job.operationId, job]));
        const justSubmitted = target.jobs.filter((job) => !initial.has(job.operationId) && !returned.has(job.operationId));
        target.jobs = [...justSubmitted, ...Array.from(returned, (id) => indexed.get(id))].slice(0, 20);
      }
      refreshList = target.jobs.some((job) => job.state === 'succeeded' && !completed.has(job.operationId) &&
        !store.inventory.data?.instances.some((instance) => instance.id === job.instanceId || instance.id === job.username));
    } catch (error) {
      if (currentCreation(target, epoch)) target.error = error.message || '暂时无法读取创建进度。';
    } finally {
      if (store.creation === target) { target.loading = false; target.nextPoll = Date.now() + (target.error ? 15000 : 6000); }
    }
    if (refreshList && currentCreation(target, epoch)) refreshInventory();
  }
  function pollCreationJobs() {
    if (store.page !== 'instances' || document.visibilityState !== 'visible') return;
    const target = store.creation;
    if (Date.now() >= target.nextPoll && (target.jobs.some(jobActive) || target.form?.requestId)) refreshCreationJobs();
  }
  async function previewCreation() {
    const target = store.creation, form = target.form, epoch = store.accountEpoch;
    if (!canCreateIsolated.value || !form?.open || form.busy || form.requestId) return;
    const name = form.name.normalize('NFC').trim();
    const kind = form.kind === 't3' ? 't3' : 'orca';
    if (!validCreationText(name, 1, 64)) { form.error = '请输入 1 至 64 个可显示字符作为工作室名称。'; return; }
    form.error = ''; form.busy = 'preview'; form.preview = null;
    try {
      const reply = await creationCall('preview', { name, kind });
      if (currentCreation(target, epoch) && target.form === form) {
        if (reply?.name !== name || !creationChecks.every(([key]) => typeof reply.existingTemplateChecks?.[key] === 'boolean')) throw new Error('服务器返回的预览无法识别。');
        form.preview = { ...reply, kind: reply.kind === 't3' ? 't3' : kind };
      }
    } catch (error) { if (currentCreation(target, epoch) && target.form === form) form.error = error.message || '暂时无法预览创建配置。'; }
    finally { if (target.form === form) form.busy = ''; }
  }
  function generateCreationPassword() {
    const form = store.creation.form;
    if (!canCreateIsolated.value || !form?.open || !allCreationChecksPass(form.preview) || form.busy || form.requestId) return;
    try { form.password = randomHex(18); form.error = ''; }
    catch (error) { form.error = '本机暂时无法生成密码，可自行输入。'; }
  }
  function discardCreationForm() {
    if (store.creation.form?.busy) return;
    hideCreationForm(); store.creation.form = null;
  }
  function editCreationName() {
    const form = store.creation.form;
    if (!form || form.requestId || form.busy) return;
    Object.assign(form, { preview: null, password: '', showPassword: false, error: '' });
    nextTick(() => document.getElementById?.('creation-name')?.focus());
  }
  async function copyCreationPassword() {
    const target = store.creation, form = target.form, epoch = store.accountEpoch;
    if (!canCreateIsolated.value || !form?.open || !form.password) return;
    try {
      await navigator.clipboard.writeText(form.password);
      if (currentCreation(target, epoch) && form.open) notify('已复制新工作室密码。', 'success', 2600);
    } catch (error) {
      if (currentCreation(target, epoch) && form.open) form.error = '无法复制密码，可短暂显示后手动记录。';
    }
  }
  async function submitCreation() {
    const target = store.creation, form = target.form, epoch = store.accountEpoch;
    if (!canCreateIsolated.value || !form?.open || form.busy || !allCreationChecksPass(form.preview)) return;
    if (!validCreationText(form.password, 12, 128, true)) { form.error = '请输入 12 至 128 个可显示字符作为密码。'; return; }
    form.error = ''; form.busy = 'create';
    try {
      if (!form.requestId) form.requestId = randomHex(16);
      form.passwordLocked = true;
      const kind = form.preview.kind === 't3' ? 't3' : 'orca';
      const job = await creationCall('create', { name: form.preview.name, kind, requestId: form.requestId, password: form.password });
      if (currentCreation(target, epoch)) {
        if (job?.name !== form.preview.name) throw new Error('服务器返回了意外的创建结果，请刷新进度。');
        setJob(target, job);
        if (job.state === 'succeeded') refreshInventory();
      }
    } catch (error) {
      if (currentCreation(target, epoch) && target.form === form) form.error = error.message || '提交结果未确认，请刷新进度或重试同一请求。';
    } finally {
      if (target.form === form) form.busy = '';
      if (currentCreation(target, epoch)) target.nextPoll = Date.now() + 6000;
    }
  }
  async function runLifecycleAction(row, action) {
    if (!canCreateIsolated.value || !row?.managed) return;
    const labels = { start: '启动', stop: '停止', restart: '重启', destroy: '销毁' };
    if (action === 'stop') {
      const ok = await confirmDialog({ title: '停止工作室「' + row.name + '」？', confirm: '停止', danger: true,
        text: '将停止此隔离工作室的服务进程，正在运行的云端任务会被中断。数据卷保留，随时可以重新启动。' });
      if (!ok) return;
    } else if (action === 'destroy') {
      const ok = await confirmDialog({ title: '永久销毁工作室「' + row.name + '」？', confirm: '确认销毁', danger: true,
        text: '将停止服务、移除反向代理与登录账号，并永久删除该隔离工作室的数据卷。此操作不可恢复！' });
      if (!ok) return;
    }
    const key = row.id + ':' + action;
    if (store.creation.lifecycleBusy[key]) return;
    store.creation.lifecycleBusy[key] = true;
    try {
      await creationCall(action, { instanceId: row.id });
      notify('已执行「' + row.name + '」' + (labels[action] || action) + '。', 'success', 3600);
      await refreshInventory();
      if (action === 'destroy') refreshCreationJobs();
    } catch (error) {
      fail(error);
    } finally {
      store.creation.lifecycleBusy[key] = false;
    }
  }

  // ---------------------------------------------------------------- skins
  // Native settings hold the choice; localStorage lets theme-boot.js paint the right
  // colours before the app has loaded.
  function savedTheme() {
    try { return new URLSearchParams(location.search).get('theme') || localStorage.getItem('orca.theme') || 'light'; }
    catch (error) { return 'light'; }
  }
  const darkQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  const systemDark = ref(!!(darkQuery && darkQuery.matches));
  if (darkQuery && darkQuery.addEventListener) darkQuery.addEventListener('change', (event) => { systemDark.value = event.matches; });
  const effectiveTheme = computed(() => {
    const t = store.settings.theme;
    return t === 'system' ? (systemDark.value ? 'dark' : 'light') : (t === 'dark' || t === 'deep' ? t : 'light');
  });
  const themeCanvas = computed(() => ({ dark: 'rgb(31, 30, 29)', deep: 'rgb(10, 18, 38)', light: 'rgb(236, 240, 247)' })[effectiveTheme.value]);
  function snapshotMatchesTheme(value, theme) {
    if (!value || value.skin !== theme) return false;
    const m = /^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9.]+))?\s*\)$/.exec(value.bg || '');
    if (!m || m.slice(1, 4).some((x) => +x > 255) || (m[4] && +m[4] < .99)) return false;
    return ((.2126 * +m[1] + .7152 * +m[2] + .0722 * +m[3]) / 255 < .45) === (theme !== 'light');
  }
  watch(effectiveTheme, (t) => document.documentElement.setAttribute('data-theme', t), { immediate: true });
  watch(() => store.settings.theme, (t) => { try { localStorage.setItem('orca.theme', t || 'light'); } catch (error) { } });
  const SKINS = [
    { id: 'light', name: '浅色', desc: '雾白与 Orca 蓝，白天清爽' },
    { id: 'dark', name: '暖灰', desc: '暖调深灰，夜里看着舒服' },
    { id: 'deep', name: '深海', desc: '深蓝底色，和云端面板连成一片' },
    { id: 'system', name: '跟随系统', desc: 'Windows 用深色时切到暖灰' }
  ];

  // Showing the proxy protection row is a per-server choice kept on this PC.
  const proxyKey = () => 'orca.proxyPanel.' + (store.app.host || 'default');
  function loadProxyPref() {
    try { const v = localStorage.getItem(proxyKey()); store.proxyPref = v === '1' ? true : v === '0' ? false : null; }
    catch (error) { store.proxyPref = null; }
  }
  function setProxyPref(show) {
    store.proxyPref = !!show;
    try { localStorage.setItem(proxyKey(), show ? '1' : '0'); } catch (error) { }
  }

  // ---------------------------------------------------------------- account profile
  function applyProfile(reply) {
    if (!reply) return;
    Object.assign(store.profile, { loaded: true, displayName: reply.displayName || '', avatar: reply.avatarDataUrl || '', updatedAt: reply.updatedAt || null });
  }
  async function loadProfile() {
    if (!store.account.signedIn) return;
    try { applyProfile(await B.call('account.profile')); } catch (error) { /* older server: keep the login name */ }
  }
  watch(() => store.account.signedIn, (signedIn) => {
    if (signedIn) loadProfile();
    else Object.assign(store.profile, { loaded: false, displayName: '', avatar: '', updatedAt: null });
  });
  const profileName = () => store.profile.displayName || store.account.displayName || '工作室账号';
  const customName = () => (store.profile.updatedAt && store.profile.displayName) || '';

  let noticeTimer = 0;
  function notify(text, tone, ms) {
    if (!text) return;
    clearTimeout(noticeTimer);
    store.notice = { text, tone: tone || 'info' };
    noticeTimer = setTimeout(() => { store.notice = null; }, ms || 5200);
  }
  const fail = (error) => notify((error && error.message) || String(error), 'error', 8000);

  async function run(key, task, success) {
    const busy = store.busy;
    if (busy[key]) return null;
    busy[key] = true;
    try {
      const result = await task();
      if (result && result.status) store.contexts[result.workbenchId || store.selectedWorkbench].local = result.status;
      const message = success || (result && result.message);
      if (message) notify(message, 'success');
      return result || {};
    } catch (error) { fail(error); return null; }
    finally { busy[key] = false; }
  }

  // ---------------------------------------------------------------- view models
  const model = reactive({
    deviceName: computed(() => (store.local && store.local.deviceName) || store.app.machine || '这台电脑'),
    localView: computed(() => {
      const l = store.local;
      if (!store.app.configured) return { kind: 'unconfigured', label: '未配置', tone: 'gray', dot: '' };
      if (!l) return { kind: 'loading', label: '正在读取', tone: 'gray', dot: 'busy' };
      if (l.blocked) return { kind: 'blocked', reason: l.reason, message: l.message, tone: 'amber', dot: 'warn',
        label: l.reason === 'legacy' ? '旧版占用中' : l.reason === 'busy' ? '被其他窗口占用' : '暂不可用' };
      if (!l.paired) return { kind: 'unregistered', label: '尚未登记', tone: 'gray', dot: '' };
      if (!l.totp && authMode(l) === 'totp') return { kind: 'unbound', label: '未绑定验证器', tone: 'amber', dot: 'warn' };
      if (l.state === 'connected') return { kind: 'connected', label: '已连接', tone: 'green', dot: 'on' };
      if (l.state === 'connecting' || l.state === 'reconnecting') return { kind: 'connecting', label: '正在连接', tone: 'blue', dot: 'busy' };
      if (l.state === 'error') return { kind: 'error', label: '连接失败', tone: 'red', dot: 'err' };
      return { kind: 'disconnected', label: '未连接', tone: 'gray', dot: '' };
    }),
    authView: computed(() => {
      const l = store.local, v = model.localView;
      if (v.kind === 'unconfigured' || v.kind === 'loading' || v.kind === 'blocked')
        return { tone: 'gray', icon: 'shield', tag: '不可用', title: '暂时无法授权', text: v.kind === 'loading' ? '正在读取本机工具状态…' : (v.message || store.app.problem || '本机工具可用后，这里会显示授权状态。') };
      if (v.kind === 'unregistered') return { tone: 'gray', icon: 'shield', tag: '未登记', title: '还没有登记这台电脑', text: '登记后可以选择手机验证码、本机快捷放行或免验证。' };
      if (v.kind === 'unbound') return { tone: 'amber', icon: 'key', tag: '待绑定', title: '还没有绑定手机验证器', text: '绑定验证器，或在授权方式中选择“本机放行＋验证码”。' };
      if (v.kind === 'connecting' && l.authorizationSource) return { tone: 'blue', icon: 'shield', tag: '授权保留', title: '正在重连，原授权保留', text: '连接恢复后，同一 AI 进程可以继续使用，无需重复提供验证码。' };
      if (l.controlPaused) return { tone: 'amber', icon: 'lock', tag: '已暂停', title: '当前授权已结束', text: authMode(l) === 'off' ? '免验证模式已暂停。点“恢复免验证”后，AI 才能再次使用。' : authMode(l) === 'hybrid' ? '本机放行已关闭。可重新开启，或用手机验证码授权。' : '把验证器上新的验证码告诉 AI，即可重新授权。' };
      switch (l.control) {
        case 'authorized': return { tone: 'green', icon: 'shield', tag: '已授权', title: '已授权给 ' + (l.agent || 'AI 助手'), text: (l.authorizationSource === 'local' ? '通过本机快捷放行授权。' : l.authorizationSource === 'off' ? '当前为免验证模式。' : '已通过手机验证码授权。') + '同一 AI 进程临时重连会保留授权；结束配对可收回。' };
        case 'waiting':
          if (authMode(l) === 'off') return { tone: 'amber', icon: 'shield', tag: '免验证', title: '等待 AI 使用', text: '已关闭身份验证。能连接到本机工具的 AI 可以直接使用这台电脑。' };
          if (authMode(l) === 'hybrid' && l.localAccessEnabled) return { tone: 'blue', icon: 'shield', tag: '本机已放行', title: '等待 AI 领取授权', text: '下一位请求使用本机的 AI 会直接获准。领取后授权固定给该助手，其他助手不能接管。' };
          return { tone: 'amber', icon: 'key', tag: l.totp ? '等待验证码' : '等待放行', title: l.totp ? '等待验证码' : '尚未放行', text: l.totp ? '把手机验证器上当前的 6 位验证码告诉 AI。验证码刷新后约 90 秒内仍然有效。' : '开启本机快捷放行即可使用；绑定验证器后，也可以在远处用手机验证码授权。' };
        case 'locked': return { tone: 'red', icon: 'lock', tag: '已锁定', title: '验证暂时锁定', text: '连续输错 5 次。请 5 分钟后再试，并核对电脑和手机的时间是否一致。' };
        default: return { tone: 'gray', icon: 'shield', tag: '未连接', title: '本机工具未连接', text: '连接本机工具后，AI 按所选方式请求授权。' };
      }
    }),
    wbView: computed(() => {
      const p = store.runtime.phase;
      const map = {
        Opened: ['已打开', 'green', 'on'], Idle: ['未连接', 'gray', ''], Connecting: ['正在连接', 'blue', 'busy'], Connected: ['已连接', 'green', 'on'],
        Disconnecting: ['正在断开', 'blue', 'busy'], Disconnected: ['已断开', 'gray', ''],
        Uncertain: ['连接未确认，' + store.runtime.remaining + ' 秒后到期', 'amber', 'warn'],
        Expired: ['连接已过期', 'amber', 'warn'], ExpiredUnconfirmed: ['连接可能已过期', 'amber', 'warn'],
        Superseded: ['已由另一个窗口接管', 'amber', 'warn']
      };
      const syncing = p === 'Connected' && store.wb.loaded && !store.wb.ready;
      const v = syncing ? ['正在同步', 'blue', 'busy'] : (map[p] || map.Idle);
      return { label: v[0], tone: v[1], dot: v[2], connected: p === 'Connected' || p === 'Opened',
        busy: store.wb.busy || p === 'Connecting' || p === 'Disconnecting',
        needsReconnect: ['Uncertain', 'Expired', 'ExpiredUnconfirmed', 'Superseded'].includes(p) };
    }),
    activity: computed(() => {
      const l = store.local;
      if (!l || l.blocked) return [];
      return (l.activities || []).concat(l.recent || []);
    }),
    setupStep: computed(() => {
      const l = store.local;
      if (!store.app.configured || !l || l.blocked) return 0;
      if (!l.paired) return 1;
      if (!l.totp && authMode(l) === 'totp') return 2;
      return 0;
    }),
    authMode: computed(() => authMode(store.local)),
    server: computed(() => serverView(store.server, store.now, store.account.signedIn)),
    authBusy: computed(() => !!(store.busy.authMode || store.busy.localAccess || store.busy.resetControl || (store.local && store.local.busy))),
    persistentNotice: computed(() => {
      if (!store.account.signedIn) return null;
      if (!store.app.configured && store.ready) return { text: store.app.problem, tone: 'error' };
      if (store.legacy.running) return { text: '旧版启动器还在运行，本机工具暂由它使用', tone: 'warn', action: '查看', go: 'local' };
      if (store.update.state === 'available') return { text: '发现新版本 ' + store.update.available, tone: 'info', action: '去更新', go: 'settings' };
      if (store.update.state === 'ready') return { text: '新版本已下载，重启后完成更新', tone: 'info', action: '重启', restart: true };
      return null;
    })
  });

  // ---------------------------------------------------------------- last look of the workbench
  // Native code saves a picture of the workbench while it is in use. It is shown
  // instantly while the live page loads hidden, so opening never flashes white.
  const snap = reactive(Object.fromEntries(['image', 'bg', 'skin', 'w', 'h', 'dpr', 'stale'].map((key) => [key, null])));
  for (const key of ['image', 'bg', 'skin', 'w', 'h', 'dpr', 'stale']) Object.defineProperty(snap, key, {
    get() { return store.contexts[store.selectedWorkbench].snap[key]; },
    set(value) { store.contexts[store.selectedWorkbench].snap[key] = value; }, configurable: true
  });
  async function loadSnapshot() {
    const id = store.selectedWorkbench, target = store.contexts[id].snap;
    if (!B.native || !target.stale || !store.account.signedIn) return;
    target.stale = false;
    try {
      const s = await B.call('wb.snapshot', { workbenchId: id });
      Object.assign(target, { image: s.image || '', bg: s.bg || '', skin: s.skin || '', w: s.w || 0, h: s.h || 0, dpr: s.dpr || 1 });
    } catch (error) { target.stale = true; }
  }
  B.on('snapshot', (d) => { store.contexts[(d && d.workbenchId) || 'orca'].snap.stale = true; });

  // ---------------------------------------------------------------- local tools polling
  let polling = false, tick = 0;
  async function refreshLocal(force) {
    if (polling || !store.ready || store.closing || !store.account.signedIn) return;
    if (!force && document.visibilityState !== 'visible') return;
    polling = true;
    try {
      const ids = store.workbenchItems.length ? store.workbenchItems.map((item) => item.id) : ['orca'];
      await Promise.all(ids.map(async (id) => {
        try { const status = await B.call('local.status', { workbenchId: id }); if (status) store.contexts[id].local = status; } catch (error) { }
      }));
    }
    catch (error) { /* keep the last known state */ }
    finally { polling = false; }
  }
  setInterval(() => {
    store.now = Date.now();
    tick++;
    const fast = store.page === 'home' || store.page === 'local';
    if (fast ? tick % 2 === 0 : tick % 5 === 0) refreshLocal(false);
    pollServer(false);
    pollCreationJobs();
    for (const ctx of Object.values(store.contexts)) if (ctx.mobile.qr && ctx.mobile.expiresAt <= store.now) { ctx.mobile.qr = ''; ctx.mobile.expiresAt = 0; }
  }, 1000);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') { refreshLocal(true); pollServer(true); } });

  // ---------------------------------------------------------------- server telemetry polling
  // Native code fetches GET /_access/server-status with the account's access token.
  // Every 3 s while the home page (with the full panel) is open, every 10 s for the
  // title-bar readout, nothing while the window is hidden.
  const SERVER_POINTS = 150;
  let serverInFlight = false, serverNext = 0;
  function pushPoint(list, value) { list.push(finite(value) ? value : null); if (list.length > SERVER_POINTS) list.splice(0, list.length - SERVER_POINTS); }
  async function pollServer(force) {
    if (serverInFlight || !store.ready || store.closing || !store.account.signedIn) return;
    if (document.visibilityState !== 'visible' || (!force && Date.now() < serverNext)) return;
    const s = store.server;
    const full = !s.lastT || Date.now() - s.fetchedAt > 120000;
    if (!s.sample && s.state === 'idle') s.state = 'loading';
    serverInFlight = true;
    try {
      const reply = await B.call('server.status', full ? { history: 'full' } : { since: s.lastT });
      if (s === store.server) applyServer(reply, full);
    }
    catch (error) { if (s === store.server) { s.state = 'error'; s.error = error.message || ''; s.failures++; } }
    finally {
      serverInFlight = false;
      const base = s.state === 'unsupported' ? 60000 : s.state === 'forbidden' ? 300000 : store.page === 'home' ? 3000 : 10000;
      serverNext = Date.now() + (s.state === 'error' ? Math.min(30000, base * Math.pow(2, Math.min(s.failures, 3))) : base);
    }
  }
  function applyServer(reply, full) {
    const s = store.server;
    if (!reply || !reply.state) return;
    // 401: keep showing the last data while credentials refresh; with no data yet,
    // show the "not available yet" outline rather than an error.
    if (reply.state === 'unauthorized') { if (s.sample) { s.state = 'error'; s.failures++; } else s.state = 'unsupported'; return; }
    if (reply.state === 'unregistered') { Object.assign(s, { state: 'unregistered', sample: null, lastT: 0, history: { cpu: [], mem: [], rx: [], tx: [] } }); return; }
    s.state = reply.state; s.error = reply.error || '';
    if (reply.state === 'error') { s.failures++; return; }
    if (reply.state !== 'ok' || !reply.sample) { Object.assign(s, { sample: null, lastT: 0, history: { cpu: [], mem: [], rx: [], tx: [] } }); return; }
    const x = reply.sample, h = reply.history;
    if (full) { s.history = { cpu: [], mem: [], rx: [], tx: [] }; s.lastT = 0; }
    if (h && Array.isArray(h.points) && h.points.length) {
      for (const p of h.points) {
        if (!Array.isArray(p) || p.length < 5 || !(p[0] > s.lastT)) continue;
        pushPoint(s.history.cpu, p[1]); pushPoint(s.history.mem, p[2]); pushPoint(s.history.rx, p[3]); pushPoint(s.history.tx, p[4]);
        s.lastT = p[0];
      }
    } else if (!s.sample || x.sampledAt !== s.sample.sampledAt) {
      pushPoint(s.history.cpu, x.cpu && x.cpu.percent); pushPoint(s.history.mem, x.memory && x.memory.usedBytes);
      pushPoint(s.history.rx, x.network && x.network.rxBytesPerSec); pushPoint(s.history.tx, x.network && x.network.txBytesPerSec);
      s.lastT = Math.max(s.lastT, x.sampledAt || 0);
    }
    s.sample = x; s.rttMs = reply.rttMs || 0; s.fetchedAt = Date.now(); s.failures = 0;
  }

  // ---------------------------------------------------------------- modal (with workbench overlay)
  let overlayActive = false;
  let overlayTarget = null, modalGeneration = 0;
  let overlayQueue = Promise.resolve();
  function setNativeOverlay(on, workbenchId) {
    const task = overlayQueue.then(() => B.call('wb.overlay', { on, workbenchId }));
    overlayQueue = task.catch(() => {});
    return task;
  }
  async function paintModalPreview() {
    await nextTick();
    const preview = document.querySelector('.wb-preview');
    if (preview && preview.decode) await preview.decode().catch(() => {});
    // Vue's DOM update alone is not a compositor frame. Keep the native view
    // in front until the shell has submitted the replacement image and dialog.
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }
  async function openModal(modal) {
    const generation = ++modalGeneration, epoch = store.accountEpoch;
    const workbenchId = store.selectedWorkbench;
    if (B.native && store.page === 'workbench' && store.wb.loaded && !overlayActive) {
      try {
        // Prepare a still frame without changing native visibility or z-order.
        const reply = await B.call('wb.overlay', { on: true, prepare: true, workbenchId });
        if (generation !== modalGeneration || epoch !== store.accountEpoch || workbenchId !== store.selectedWorkbench) return;
        store.overlayPreview = (reply && reply.preview) || '';
        store.modal = modal;
        await paintModalPreview();
        if (generation !== modalGeneration || epoch !== store.accountEpoch || workbenchId !== store.selectedWorkbench) return;
        overlayActive = true;
        overlayTarget = workbenchId;
        await setNativeOverlay(true, workbenchId);
      } catch (error) { /* the dialog still works */ }
    }
    if (generation === modalGeneration && epoch === store.accountEpoch) store.modal = modal;
  }
  function closeModal() {
    const generation = ++modalGeneration;
    if (store.modal && store.modal.kind === 'totp') {
      store.modal.manualKey = ''; store.modal.qr = ''; store.modal.code = '';
    }
    store.modal = null;
    if (!overlayActive) { store.overlayPreview = ''; return; }
    overlayActive = false;
    const workbenchId = overlayTarget; overlayTarget = null;
    setNativeOverlay(false, workbenchId).catch(() => {}).finally(() => {
      if (generation === modalGeneration) store.overlayPreview = '';
    });
  }
  function confirmDialog(options) {
    return new Promise((resolve) => {
      openModal({ kind: 'confirm', title: options.title, text: options.text, confirm: options.confirm || '确定', danger: !!options.danger,
        resolve: (value) => { closeModal(); resolve(value); } });
    });
  }

  // ---------------------------------------------------------------- actions
  function go(page) {
    if (page === 'instances' && !canViewInventory.value) return;
    if (!page || store.page === page) return;
    if (store.page === 'instances') hideCreationForm();
    store.page = page;
    if (page === 'home' || page === 'local') refreshLocal(true);
    if (page === 'home') { serverNext = 0; pollServer(false); }
  }
  async function copyText(text, message) {
    if (!text) return;
    try { await navigator.clipboard.writeText(text); }
    catch (error) {
      const area = Object.assign(document.createElement('textarea'), { value: text });
      document.body.appendChild(area); area.select(); document.execCommand('copy'); area.remove();
    }
    notify(message || '已复制。', 'success', 2600);
  }

  const actions = {
    async chooseWorkbench(id, page = 'workbench') {
      if (!store.workbenchItems.some((item) => item.id === id)) return;
      if (id !== store.selectedWorkbench) {
        B.send('wb.layout', { visible: false, workbenchId: store.selectedWorkbench });
        closeModal(); store.selectedWorkbench = id; store.overlayPreview = '';
      }
      const entering = store.page !== page;
      go(page); await nextTick(); loadSnapshot();
      if (page === 'workbench' && (entering || (!store.wb.error && !store.wbManualDisconnect)) &&
          !store.wb.loaded && !store.wb.busy && store.runtime.phase !== 'Connecting')
        await actions.openWorkbench(false);
    },
    async setServerUrl(url) {
      store.account.error = '';
      try {
        await B.call('account.setServerUrl', { serverUrl: (url || '').trim() });
        notify('已保存云端工作室服务器地址。', 'success', 3200);
        return true;
      } catch (error) {
        store.account.error = error.message || '服务器地址无效。';
        return false;
      }
    },
    async login(username, password, remember) {
      store.account.error = '';
      try { await B.call('account.login', { username: username.trim(), password, remember: !!remember }); }
      catch (error) { store.account.error = error.message || '登录未完成，请重试。'; }
    },
    async registerAccount(inviteCode, username, displayName, password, remember) {
      store.account.error = '';
      try {
        await B.call('account.register', {
          inviteCode: (inviteCode || '').trim(),
          username: (username || '').trim(),
          displayName: (displayName || '').trim(),
          password,
          remember: !!remember
        });
      } catch (error) {
        store.account.error = error.message || '注册未完成，请核对邀请码与账号信息。';
      }
    },
    async changeOwnPassword(currentPassword, newPassword) {
      return await B.call('account.changePassword', { currentPassword, newPassword });
    },
    async logout() {
      closeModal();
      await run('logout', () => B.call('account.logout'));
    },
    go,
    copyText,
    openProfile() {
      openModal({ kind: 'profile', name: profileName(), newAvatar: undefined, crop: null, saving: false, error: '' });
    },
    async saveProfile() {
      const m = store.modal;
      if (!m || m.kind !== 'profile' || m.saving) return;
      const name = (m.name || '').trim();
      const nameChanged = name !== profileName();
      const avatarChanged = m.newAvatar !== undefined;
      if (!nameChanged && !avatarChanged) { closeModal(); return; }
      if (nameChanged && (!name || Array.from(name).length > 64)) { m.error = '昵称需要 1～64 个字。'; return; }
      m.saving = true; m.error = '';
      try {
        applyProfile(await B.call('account.saveProfile', { setName: nameChanged, displayName: name, setAvatar: avatarChanged, avatarDataUrl: avatarChanged ? m.newAvatar : null }));
        closeModal();
        notify('资料已保存。', 'success', 3000);
      } catch (error) { m.error = error.message || '资料没有保存，请稍后再试。'; }
      finally { m.saving = false; }
    },
    setProxyPref,
    async showServer() {
      go('home'); await nextTick();
      const panel = document.getElementById('server-panel');
      if (panel) panel.scrollIntoView({ behavior: 'smooth', block: 'center' });
    },
    minimize: () => B.send('window.minimize'),
    toggleMaximize: () => B.send('window.toggleMaximize'),
    close: () => B.send('window.close'),

    async openWorkbench(reset) {
      store.wbManualDisconnect = false;
      if (store.page !== 'workbench') go('workbench');
      await run('wbOpen', () => B.call('wb.open', { reset: !!reset }));
    },
    async repairWorkbench() {
      const ok = await confirmDialog({ title: '重新配对工作台？', confirm: '重新配对',
        text: '工作台提示“未配对”或一直连不上时使用。这会为这台电脑重新生成工作台配对并重新加载页面，手机和云端任务不受影响。' });
      if (ok) await actions.openWorkbench(true);
    },
    async disconnectWorkbench() {
      const ok = await confirmDialog({ title: '断开工作台？', confirm: '断开', danger: true,
        text: '只断开这台电脑上的工作台页面。手机、其他设备和云端正在运行的任务会继续。' });
      if (!ok) return;
      store.wbManualDisconnect = true;
      await run('wbDisconnect', () => B.call('wb.disconnect'));
    },
    wbNav: (command) => B.send('wb.' + command),

    register: (name) => run('register', () => B.call('local.register', { name: (name || '').trim() })),
    async bindAuthenticator(workbenchId = store.selectedWorkbench) {
      if (typeof workbenchId !== 'string') workbenchId = store.selectedWorkbench;
      const reply = await run('totpSetup', () => B.call('local.totpSetup', { workbenchId }));
      if (!reply || !reply.qr) return;
      openModal({ kind: 'totp', workbenchId, qr: reply.qr, label: reply.label, manualKey: reply.manualKey || '', issuer: reply.issuer || 'Orca',
        algorithm: reply.algorithm || 'SHA1', digits: reply.digits || 6, period: reply.period || 30, manual: false, code: '', error: '', submitting: false });
    },
    async confirmTotp() {
      const m = store.modal;
      if (!m || m.kind !== 'totp' || m.submitting) return;
      const code = (m.code || '').replace(/\s+/g, '');
      if (!/^\d{6}$/.test(code)) { m.error = '请输入验证器上当前的 6 位数字。'; return; }
      m.submitting = true; m.error = '';
      try {
        const reply = await B.call('local.totpConfirm', { code, workbenchId: m.workbenchId || store.selectedWorkbench });
        if (reply && reply.status) store.contexts[m.workbenchId || store.selectedWorkbench].local = reply.status;
        closeModal();
        notify(reply.message, 'success', 9000);
      } catch (error) { m.error = error.message; m.code = ''; }
      finally { m.submitting = false; }
    },
    connectLocal: () => run('localConnect', () => B.call('local.connect')),
    async disconnectLocal() {
      const ok = await confirmDialog({ title: '断开本机工具？', confirm: '断开', danger: true,
        text: 'AI 将不能再使用这台电脑，正在运行的本机任务会停止，本机快捷放行也会关闭。设备登记和验证器绑定会保留。' });
      if (ok) await run('localDisconnect', () => B.call('local.disconnect'));
    },
    async resetControl() {
      const ok = await confirmDialog({ title: '结束配对？', confirm: '结束配对',
        text: '结束当前 AI 的授权，并停止本机任务和桌面操作。本机快捷放行会关闭，免验证模式会暂停。通道保持连接，手机验证码仍可重新授权。' });
      if (ok) await run('resetControl', () => B.call('local.resetControl'));
    },
    async setAuthMode(mode) {
      if (model.authBusy || mode === model.authMode) return;
      if (mode === 'off') {
        const ok = await confirmDialog({ title: '关闭身份验证？', confirm: '启用免验证', danger: true,
          text: '连接到本机工具的 AI 将无需验证码或本机放行，就能读写文件和运行命令。只在你信任连接来源时开启。' });
        if (!ok) return;
      }
      await run('authMode', () => B.call('local.authMode', { mode }));
    },
    setLocalAccess: (enabled) => run('localAccess', () => B.call('local.localAccess', { enabled: !!enabled })),
    resumeWithoutAuth: () => run('localAccess', () => B.call('local.localAccess', { enabled: true }), '已恢复免验证。'),
    async stopTasks() {
      const ok = await confirmDialog({ title: '停止所有本机任务？', confirm: '全部停止', danger: true,
        text: '立即结束 AI 在这台电脑上启动的所有任务，并关闭桌面操作。已经完成的修改不会被撤销。' });
      if (ok) await run('stopTasks', () => B.call('local.stopTasks'));
    },
    setDesktop: (enabled) => run('desktop', () => B.call('local.desktop', { enabled: !!enabled })),
    async pickWorkspace() {
      const reply = await run('pickWorkspace', () => B.call('local.pickWorkspace', { current: (store.local && store.local.workspace) || '' }));
      if (reply && reply.path) await run('setWorkspace', () => B.call('local.setWorkspace', { path: reply.path }));
    },
    openFolder: (which) => B.call('app.openFolder', { which }).catch(fail),
    showLegacy: () => B.call('app.showLegacy').then((shown) => notify(shown ? '已唤出旧版窗口，请在其中选择“退出并断开”。' : '没有找到旧版窗口，请在托盘区域找到旧版图标。', 'info', 7000)).catch(fail),

    async generateQr() {
      const reply = await run('mobile', () => B.call('mobile.generate'));
      if (!reply) return;
      store.mobile.claimed = !!reply.claimed;
      store.mobile.qr = reply.qr || '';
      store.mobile.expiresAt = reply.expiresAt || 0;
      store.mobile.total = Math.max(1, (reply.expiresAt || 0) - Date.now());
    },
    copyPairing: () => run('mobileCopy', () => B.call('mobile.copy')),
    openMobileHelp: () => B.call('app.openMobileHelp').catch(fail),

    async setSetting(key, value) {
      try { Object.assign(store.settings, await B.call('settings.set', { key, value })); }
      catch (error) { fail(error); }
    },
    async checkUpdate() {
      const reply = await run('updateCheck', () => B.call('update.check'));
      if (reply && reply.state) store.update = reply;
    },
    async downloadUpdate() {
      const reply = await run('updateDownload', () => B.call('update.download'));
      if (reply && reply.state) store.update = reply;
    },
    async restartToUpdate() {
      const ok = await confirmDialog({ title: '重启并更新？', confirm: '重启并更新',
        text: '程序会先断开工作台和本机工具，然后安装新版本并自动重新打开。' });
      if (ok) await run('updateRestart', () => B.call('update.restart'));
    },
    async exitApp() {
      const ok = await confirmDialog({ title: '退出并断开？', confirm: '退出并断开', danger: true,
        text: '断开这台电脑上的工作台和本机工具，然后完全退出。手机和云端任务会继续。' });
      if (ok) B.send('app.exit');
    }
  };

  function applyAccountSnapshot(account) {
    const canViewInstanceInventory = account.canViewInstanceInventory === true;
    const canManage = account.canManageAccounts === true;
    const canCreate = account.canCreateIsolatedInstance === true;
    if (!account.signedIn || (!canViewInstanceInventory && !canManage) || store.account.instanceId !== account.instanceId) clearInventory();
    Object.assign(store.account, { ...account, canViewInstanceInventory, canManageAccounts: canManage, canCreateIsolatedInstance: canCreate });
  }

  function applyAppSnapshot(value) {
    if (!value) return;
    Object.assign(store.app, value.app || {});
    Object.assign(store.settings, value.settings || {});
    Object.assign(store.window, value.window || {});
    if (value.account) applyAccountSnapshot(value.account);
    if (Array.isArray(value.workbenches)) {
      store.workbenchItems = value.workbenches;
      if (store.workbenchItems.length && !store.workbenchItems.some((item) => item.id === store.selectedWorkbench))
        store.selectedWorkbench = store.workbenchItems[0].id;
    }
    if (value.secondary) {
      Object.assign(store.contexts.t3.wb, value.secondary.workbench || {});
      Object.assign(store.contexts.t3.runtime, value.secondary.runtime || {});
    }
    if (value.runtime) store.contexts.orca.runtime = value.runtime;
    if (value.workbench) Object.assign(store.contexts.orca.wb, value.workbench);
    if (value.legacy) store.legacy = value.legacy;
    if (value.update) store.update = value.update;
    loadProxyPref();
  }
  B.on('account', (value) => {
    store.accountEpoch++;
    clearInventory();
    store.account.canViewInstanceInventory = false;
    store.account.canManageAccounts = false;
    store.account.canCreateIsolatedInstance = false;
    closeModal();
    store.selectedWorkbench = 'orca'; store.contexts.orca = freshWorkbench(); store.contexts.t3 = freshWorkbench(); store.workbenchItems = [];
    Object.assign(snap, { image: '', bg: '', w: 0, h: 0, dpr: 1, stale: true });
    store.local = null; store.overlayPreview = ''; store.notice = null;
    store.mobile = { qr: '', expiresAt: 0, claimed: false };
    store.wbManualDisconnect = false; store.page = 'home';
    store.server = freshServer(); serverNext = 0;
    applyAppSnapshot(value.snapshot);
    if (!value.snapshot?.account && value.account) applyAccountSnapshot({ ...value.account, canViewInstanceInventory: false, canManageAccounts: false, canCreateIsolatedInstance: false });
    if (store.account.signedIn) { refreshLocal(true); loadSnapshot(); }
  });

  // ---------------------------------------------------------------- native events
  B.on('runtime', (d) => { const ctx = store.contexts[d.workbenchId || 'orca']; if (ctx) ctx.runtime = d.data || d; });
  B.on('workbench', (d) => { const ctx = store.contexts[d.workbenchId || 'orca']; if (ctx) Object.assign(ctx.wb, d.data || d); });
  B.on('legacy', (d) => { store.legacy = d; refreshLocal(true); });
  B.on('update', (d) => { store.update = d; });
  B.on('window', (d) => { Object.assign(store.window, d); });
  B.on('navigate', (d) => { if (d && d.page) go(d.page); });
  B.on('local', (r) => { const ctx = store.contexts[(r && r.workbenchId) || 'orca']; if (ctx && r && r.status) ctx.local = r.status; if (r && r.message) notify(r.message, 'success'); });
  B.on('mobileExpired', (d) => { const ctx = store.contexts[(d && d.workbenchId) || 'orca']; if (ctx) { ctx.mobile.qr = ''; ctx.mobile.expiresAt = 0; } });
  B.on('closing', () => { store.closing = true; clearCreation(); notify('正在断开并退出…', 'info', 20000); });

  // ---------------------------------------------------------------- components
  const Icon = {
    props: { name: String },
    computed: { svg() { return window.ICONS[this.name] || ''; } },
    template: '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true" v-html="svg"></svg>'
  };
  const Logo = { template: '<span class="logo" v-html="logo"></span>', setup: () => ({ logo: window.ORCA_LOGO }) };
  const shared = () => ({ store, model, actions, native: B.native });

  // ---------------------------------------------------------------- server telemetry
  // Line + area chart; strokes keep their width when the chart stretches.
  const Spark = {
    props: { series: Array, second: Array, max: Number, cap: Number, color: String, secondColor: String, capLabel: String, fill: Boolean, dot: Boolean },
    setup(props) {
      const W = 300, H = 66, uid = 's' + Math.random().toString(36).slice(2, 8);
      const top = computed(() => {
        const values = (props.series || []).concat(props.second || []).filter(finite);
        return Math.max(props.max || 0, props.cap ? props.cap * 1.15 : 0, ...values, 1e-9);
      });
      const y = (v) => H - 3 - Math.max(0, Math.min(1, (finite(v) ? v : 0) / top.value)) * (H - 6);
      const points = (list) => { const n = (list || []).length; return n < 2 ? [] : list.map((v, i) => [i * W / (n - 1), y(v)]); };
      const path = (list) => { const p = points(list); return p.length ? 'M' + p.map((q) => q[0].toFixed(1) + ' ' + q[1].toFixed(1)).join(' L') : ''; };
      const area = computed(() => { const d = path(props.series); return d ? d + ' L' + W + ' ' + H + ' L0 ' + H + ' Z' : ''; });
      const capY = computed(() => props.cap ? y(props.cap) : null);
      const last = computed(() => { const p = points(props.series); return p.length ? p[p.length - 1] : null; });
      return { W, H, uid, path, area, capY, last };
    },
    template: `
<div class="metric-chart">
  <svg class="spark" :viewBox="'0 0 ' + W + ' ' + H" preserveAspectRatio="none" aria-hidden="true">
    <defs><linearGradient :id="uid" x1="0" y1="0" x2="0" y2="1"><stop offset="0" :style="{ stopColor: color }" stop-opacity=".34"/><stop offset="1" :style="{ stopColor: color }" stop-opacity="0"/></linearGradient></defs>
    <line class="grid" x1="0" :x2="W" :y1="H * .25" :y2="H * .25"/><line class="grid" x1="0" :x2="W" :y1="H * .5" :y2="H * .5"/><line class="grid" x1="0" :x2="W" :y1="H * .75" :y2="H * .75"/>
    <path v-if="fill && area" :d="area" :fill="'url(#' + uid + ')'"/>
    <path v-if="second && second.length > 1" class="line thin" :d="path(second)" :style="{ stroke: secondColor }"/>
    <path class="line" :d="path(series)" :style="{ stroke: color }"/>
    <line v-if="capY !== null" class="capline" x1="0" :x2="W" :y1="capY" :y2="capY"/>
  </svg>
  <span v-if="capY !== null && capLabel" class="spark-cap" :style="{ top: (capY / H * 100) + '%' }">{{ capLabel }}</span>
  <span v-if="dot && last" class="spark-dot" :style="{ left: (last[0] / W * 100) + '%', top: (last[1] / H * 100) + '%', background: color }"></span>
</div>`
  };

  const ServerMeter = {
    setup() {
      const title = computed(() => {
        const v = model.server;
        if (!v.hasData) return '';
        return '服务器：CPU ' + Math.round(v.cpu.pct) + '%，内存 ' + fmtBytes(v.mem.used) + ' / ' + fmtBytes(v.mem.total) +
          '，出带宽 ' + fmtRate(v.net.tx) + (v.net.txCap ? '（上限 ' + fmtBits(v.net.txCap) + '）' : '') + '。点击查看详情';
      });
      return { ...shared(), title, rateParts };
    },
    template: `
<button v-if="model.server.visible && model.server.hasData" class="server-meter" :class="model.server.stale ? 'stale' : model.server.verdict.level" :title="title" @click="actions.showServer">
  <span class="sm-state" aria-hidden="true"></span>
  <span class="sm-item" :class="model.server.cpu.level"><span class="sm-text">CPU<b>{{ Math.round(model.server.cpu.pct) }}%</b></span><i class="sm-bar"><i :style="{ width: model.server.cpu.pct + '%' }"></i></i></span>
  <span class="sm-item mem" :class="model.server.mem.level"><span class="sm-text">内存<b>{{ Math.round(model.server.mem.pct) }}%</b></span><i class="sm-bar"><i :style="{ width: model.server.mem.pct + '%' }"></i></i></span>
  <span class="sm-item net" :class="model.server.net.level"><span class="sm-text">出带宽<b>{{ rateParts(model.server.net.tx).join(' ') }}</b></span><i class="sm-bar"><i :style="{ width: model.server.net.barPct + '%' }"></i></i></span>
</button>`
  };

  const ServerPanel = {
    components: { Icon, Spark },
    setup() {
      const empty = computed(() => {
        const s = store.server;
        if (s.state === 'unsupported') return { title: '服务器暂未开放状态信息', text: '开放后，这里会实时显示 CPU、内存和带宽，方便判断现在适合运行什么。' };
        if (s.state === 'error') return { title: '暂时读不到服务器状态', text: (s.error ? s.error + ' ' : '') + '网络恢复后会自动重试。' };
        return null;
      });
      const showProxy = computed(() => !!model.server.proxy && (store.proxyPref === null ? model.server.proxy.enabled : store.proxyPref));
      return { ...shared(), empty, showProxy, fmtBytes, bytesParts, fmtRate, rateParts, fmtBits };
    },
    template: `
<section v-if="model.server.visible" id="server-panel" class="server" :class="{ 'is-stale': model.server.hasData && model.server.stale, placeholder: !model.server.hasData }" aria-label="服务器状态">
  <div class="server-head">
    <div>
      <div class="server-title"><Icon name="server"/>服务器</div>
      <div class="server-sub" v-if="model.server.hasData">
        <span v-if="model.server.host.name">{{ model.server.host.name }}</span>
        <span v-if="model.server.cpu.cores"><b>{{ model.server.cpu.cores }}</b> 核 CPU</span>
        <span v-if="model.server.mem.total">内存 <b>{{ fmtBytes(model.server.mem.total) }}</b></span>
        <span v-if="model.server.host.uptime">已运行 <b>{{ model.server.host.uptime }}</b></span>
      </div>
      <div class="server-sub" v-else>CPU、内存和带宽的实时占用</div>
    </div>
    <div class="server-side" v-if="model.server.hasData">
      <span class="verdict" :class="model.server.stale ? 'stale' : model.server.verdict.level" role="status">{{ model.server.stale ? '暂时无法更新' : model.server.verdict.text }}</span>
      <span class="server-meta"><span v-if="model.server.rtt">延迟 <b>{{ model.server.rtt }}</b></span><span>{{ model.server.updated }}</span></span>
    </div>
  </div>

  <template v-if="model.server.hasData">
    <div class="server-grid">
      <div class="metric cpu" :class="model.server.cpu.level">
        <div class="metric-label"><span>CPU</span><span class="cap">近 5 分钟平均 <b>{{ Math.round(model.server.cpu.avg) }}%</b></span></div>
        <div class="metric-value">{{ Math.round(model.server.cpu.pct) }}<small>%</small></div>
        <Spark :series="store.server.history.cpu" :max="100" color="var(--tele-cpu)" fill dot/>
      </div>
      <div class="metric mem" :class="model.server.mem.level">
        <div class="metric-label"><span>内存</span><span class="cap">可用 <b>{{ fmtBytes(model.server.mem.available) }}</b></span></div>
        <div class="metric-value">{{ bytesParts(model.server.mem.used)[0] }}<small>{{ bytesParts(model.server.mem.used)[1] }}</small><span class="of">/ {{ fmtBytes(model.server.mem.total) }}</span></div>
        <div class="membar" aria-hidden="true"><i class="used" :style="{ width: model.server.mem.pct + '%' }"></i><i class="cache" :style="{ width: model.server.mem.cachePct + '%' }"></i></div>
        <div class="mem-legend">
          <span><i class="sw-used"></i>已用<b>{{ fmtBytes(model.server.mem.used) }}</b></span>
          <span v-if="model.server.mem.cache"><i class="sw-cache"></i>缓存（可回收）<b>{{ fmtBytes(model.server.mem.cache) }}</b></span>
          <span><i class="sw-free"></i>空闲<b>{{ fmtBytes(model.server.mem.free) }}</b></span>
        </div>
      </div>
      <div class="metric net" :class="model.server.net.level">
        <div class="metric-label"><span>出带宽<span class="cap">（服务器发出）</span></span></div>
        <div class="metric-value">{{ rateParts(model.server.net.tx)[0] }}<small>{{ rateParts(model.server.net.tx)[1] }}</small><span v-if="model.server.net.txPct !== null" class="of">已用 {{ Math.round(model.server.net.txPct) }}%</span></div>
        <Spark :series="store.server.history.tx" :second="store.server.history.rx" :cap="model.server.net.txCap ? model.server.net.txCap / 8 : 0"
          color="var(--tele-out)" second-color="var(--tele-in)" fill dot :cap-label="model.server.net.txCap ? '上限 ' + fmtBits(model.server.net.txCap) : ''"/>
        <div class="metric-foot">
          <span class="key"><i class="sw-out"></i>出 <b>{{ fmtRate(model.server.net.tx) }}</b></span>
          <span class="key"><i class="sw-in"></i>入 <b>{{ fmtRate(model.server.net.rx) }}</b></span>
          <span>近 5 分钟峰值 <b>{{ fmtRate(model.server.net.peakTx) }}</b></span>
        </div>
      </div>
    </div>
    <div class="server-foot">
      <div class="foot-meter" :class="model.server.disk.level" v-if="model.server.disk.total">
        <div class="fm-top"><span>磁盘</span><b>{{ fmtBytes(model.server.disk.used) }} / {{ fmtBytes(model.server.disk.total) }}</b></div>
        <div class="fm-bar"><i :style="{ width: model.server.disk.pct + '%' }"></i></div>
      </div>
      <div class="foot-meter" :class="model.server.swap.level" v-if="model.server.swap.total">
        <div class="fm-top"><span>交换分区</span><b>{{ fmtBytes(model.server.swap.used) }} / {{ fmtBytes(model.server.swap.total) }}</b></div>
        <div class="fm-bar"><i :style="{ width: model.server.swap.pct + '%' }"></i></div>
      </div>
      <div class="foot-meter" :class="model.server.load.level" v-if="model.server.cpu.load1 !== null">
        <div class="fm-top"><span>系统负载（1 / 5 / 15 分钟）</span><b>{{ model.server.cpu.load1.toFixed(2) }} / {{ (model.server.cpu.load5 || 0).toFixed(2) }} / {{ (model.server.cpu.load15 || 0).toFixed(2) }}</b></div>
        <div class="fm-bar"><i :style="{ width: model.server.load.pct + '%' }"></i></div>
      </div>
    </div>
    <div v-if="showProxy" class="proxy-row" role="status">
      <Icon name="shield"/><span class="label">代理保护</span>
      <span class="proxy-state" :class="model.server.proxy.cls">{{ model.server.proxy.title }}</span>
      <span v-if="model.server.proxy.note">{{ model.server.proxy.note }}</span>
      <span class="spacer"></span><span>{{ model.server.proxy.checked }}</span>
    </div>
    <div v-if="model.server.net.level !== 'ok'" class="server-note"><Icon name="alert"/>出带宽接近上限时，工作台网页加载和文件下载都会变慢。</div>
  </template>

  <template v-else>
    <div class="server-grid" aria-hidden="true">
      <div class="metric"><div class="metric-label"><span>CPU</span></div><div :class="empty ? 'ghost-value' : 'ghost-value skeleton'"></div><div :class="empty ? 'ghost-chart' : 'ghost-chart skeleton'"></div></div>
      <div class="metric"><div class="metric-label"><span>内存</span></div><div :class="empty ? 'ghost-value' : 'ghost-value skeleton'"></div><div :class="empty ? 'ghost-chart' : 'ghost-chart skeleton'"></div></div>
      <div class="metric net"><div class="metric-label"><span>出带宽</span></div><div :class="empty ? 'ghost-value' : 'ghost-value skeleton'"></div><div :class="empty ? 'ghost-chart' : 'ghost-chart skeleton'"></div></div>
    </div>
    <div v-if="empty" class="server-empty"><Icon name="info"/><div><b>{{ empty.title }}</b>{{ empty.text }}</div></div>
  </template>
</section>`
  };

  const TitleBar = {
    components: { Icon, Logo, ServerMeter },
    setup() {
      function down(event) {
        if (event.button !== 0 || event.target.closest('button, a, input, .no-drag')) return;
        const sx = event.screenX, sy = event.screenY;
        const move = (e) => { if (Math.abs(e.screenX - sx) + Math.abs(e.screenY - sy) > 3) { stop(); B.send('window.drag'); } };
        const stop = () => { window.removeEventListener('mousemove', move); window.removeEventListener('mouseup', stop); };
        window.addEventListener('mousemove', move);
        window.addEventListener('mouseup', stop);
      }
      function dbl(event) { if (!event.target.closest('button, a, input, .no-drag')) actions.toggleMaximize(); }
      const notice = computed(() => store.notice || model.persistentNotice);
      function noticeAction() {
        const n = model.persistentNotice;
        if (!n) return;
        if (n.restart) actions.restartToUpdate(); else go(n.go);
      }
      return { ...shared(), down, dbl, notice, noticeAction };
    },
    template: `
<header class="titlebar" @mousedown="down" @dblclick="dbl">
  <div class="brand"><Logo/><span class="brand-name">云端工作室</span></div>
  <div class="notice-slot">
    <div v-if="notice" class="notice no-drag" :class="notice.tone" role="status">
      <Icon :name="notice.tone === 'success' ? 'check' : notice.tone === 'error' ? 'alert' : notice.tone === 'warn' ? 'alert' : 'info'"/>
      <span>{{ notice.text }}</span>
      <button v-if="!store.notice && notice.action" @click="noticeAction">{{ notice.action }}</button>
    </div>
  </div>
  <div class="title-actions">
    <ServerMeter v-if="store.account.signedIn"/>
    <div v-if="store.account.signedIn" class="status-pills">
      <button class="status-pill" :title="'云端工作室：' + model.wbView.label" @click="actions.go('workbench')"><span class="dot" :class="model.wbView.dot"></span>工作室</button>
      <button class="status-pill" :title="'本机工具：' + model.localView.label" @click="actions.go('local')"><span class="dot" :class="model.localView.dot"></span>本机工具</button>
    </div>
    <div class="window-controls">
      <button class="win-btn" title="最小化" aria-label="最小化" @click="actions.minimize"><Icon name="minimize"/></button>
      <button class="win-btn" :title="store.window.maximized ? '还原' : '最大化'" :aria-label="store.window.maximized ? '还原' : '最大化'" @click="actions.toggleMaximize"><Icon :name="store.window.maximized ? 'restore' : 'maximize'"/></button>
      <button class="win-btn close" :title="store.settings.closeAction === 'exit' ? '退出并断开' : '关闭（隐藏到托盘）'" aria-label="关闭" @click="actions.close"><Icon name="close"/></button>
    </div>
  </div>
</header>`
  };

  const NAV = [
    { id: 'home', label: '首页', icon: 'home' },
    { id: 'workbench', label: '云端工作室', icon: 'workbench' },
    { id: 'local', label: '本机工具', icon: 'laptop' },
    { id: 'mobile', label: '手机连接', icon: 'phone' },
    { id: 'settings', label: '设置', icon: 'settings' },
    { id: 'help', label: '使用帮助', icon: 'help' }
  ];

  const SideNav = {
    components: { Icon },
    props: { compact: Boolean },
    setup() {
      const pickState = (item) => {
        const ctx = store.contexts[item.id], p = ctx.runtime.phase;
        if (ctx.wb.busy || p === 'Connecting') return { dot: 'busy', label: '正在连接' };
        if (p === 'Connected' || p === 'Opened') return { dot: 'on', label: p === 'Opened' ? '已打开' : '已连接' };
        return { dot: '', label: '未打开' };
      };
      return { ...shared(), NAV, canViewInventory, pickState, markHtml, profileName };
    },
    template: `
<nav class="nav" aria-label="主导航">
  <div class="nav-list">
    <button v-for="(item, i) in NAV" :key="item.id" class="nav-item" :class="{ active: store.page === item.id }" :title="(compact ? item.label + '  ' : '') + 'Ctrl+' + (i + 1)"
      :aria-current="store.page === item.id ? 'page' : null" @click="actions.go(item.id)">
      <Icon :name="item.icon"/><span class="label">{{ item.label }}</span><span class="kbd" aria-hidden="true">Ctrl {{ i + 1 }}</span>
      <span v-if="item.id === 'workbench' && model.wbView.connected" class="badge-dot" aria-hidden="true"></span>
    </button>
    <button v-if="canViewInventory" class="nav-item" :class="{ active: store.page === 'instances' }" aria-label="管理中心" :title="compact ? '管理中心：工作室、AI 成员、电脑与账号' : null" :aria-current="store.page === 'instances' ? 'page' : null" @click="actions.go('instances')">
      <Icon name="studio"/><span class="label">管理中心</span>
    </button>
  </div>
  <div class="nav-spacer"></div>
  <div class="nav-foot">
    <div class="account-card" :class="{ compact }">
      <button class="who" title="编辑头像和昵称" aria-label="编辑头像和昵称" @click="actions.openProfile">
        <span class="avatar-circle" aria-hidden="true"><img v-if="store.profile.avatar" :src="store.profile.avatar" alt=""><Icon v-else name="user"/></span>
        <span v-if="!compact" class="account-meta"><b>{{ profileName() }}</b><span>{{ store.workbenchItems.length > 1 ? store.workbenchItems.length + ' 个工作室' : (store.account.role === 'admin' ? '管理员' : '云端工作室') }}</span></span>
      </button>
      <button class="btn ghost sm icon-only" :disabled="store.busy.logout" title="退出登录" aria-label="退出登录" @click="actions.logout"><Icon name="logout"/></button>
    </div>
    <button class="device-card" :title="model.deviceName + '：本机工具' + model.localView.label" @click="actions.go('local')">
      <span class="avatar"><Icon name="laptop"/></span>
      <span class="meta"><div class="name">{{ model.deviceName }}</div><div class="sub"><span class="dot" :class="model.localView.dot"></span>本机工具{{ model.localView.label }}</div></span>
    </button>
    <div class="nav-bottom">
      <span class="nav-version" v-if="store.app.version">v{{ store.app.version }}</span>
      <button v-if="store.page !== 'workbench'" class="collapse-btn" @click="actions.setSetting('sidebarCollapsed', !store.settings.sidebarCollapsed)"
        :title="compact ? '展开侧栏' : '收起侧栏'" :aria-label="compact ? '展开侧栏' : '收起侧栏'"><Icon :name="compact ? 'chevron-right' : 'chevron-left'"/><span v-if="!compact">收起</span></button>
    </div>
  </div>
</nav>`
  };

  const ActivityList = {
    components: { Icon },
    props: { items: Array, limit: Number },
    setup(props) {
      const rows = computed(() => (props.items || []).slice(0, props.limit || 6));
      return { store, rows, methodLabel, relTime, markHtml };
    },
    template: `
<ul v-if="rows.length" class="activity">
  <li v-for="item in rows" :key="(item.source || '') + item.id + item.status">
    <span class="act-icon" :class="item.status"><span v-if="item.status === 'running'" class="spinner"></span><Icon v-else :name="item.status === 'error' ? 'x' : 'check'"/></span>
    <div class="act-main">
      <div class="act-title">{{ methodLabel(item.method) }}<span class="tag gray" v-if="item.agent">{{ item.agent }}</span><span v-if="item.sourceName" class="tag" :class="item.source === 't3' ? 'gray' : 'blue'">{{ item.sourceName }}</span></div>
      <div class="act-path" :title="item.path"><bdi>{{ item.path }}</bdi></div>
    </div>
    <span class="act-time num">{{ item.status === 'running' ? '进行中' : relTime(item.at || item.startedAt, store.now) }}</span>
  </li>
</ul>
<div v-else class="empty"><Icon name="clock"/>还没有活动。AI 使用这台电脑时，这里会列出它做了什么。</div>`
  };

  const AuthPanel = {
    components: { Icon },
    props: { withWorkspace: Boolean },
    setup() {
      const connected = computed(() => model.localView.kind === 'connected');
      return { ...shared(), connected };
    },
    template: `
<section class="card auth-card">
  <div class="section-head"><h2 class="section-title">AI 授权</h2><span class="tag" :class="model.authView.tone">{{ model.authView.tag }}</span></div>
  <div class="auth-state">
    <div class="auth-icon" :class="model.authView.tone"><Icon :name="model.authView.icon"/></div>
    <div><div class="auth-title">{{ model.authView.title }}</div><div class="auth-text">{{ model.authView.text }}</div></div>
  </div>
  <div class="btn-row" style="margin-top:16px" v-if="connected && !store.local.controlPaused">
    <button class="btn sm" :disabled="model.authBusy" @click="actions.resetControl"><Icon name="x"/>结束配对</button>
  </div>
  <div class="btn-row" style="margin-top:16px" v-else-if="model.localView.kind === 'disconnected'">
    <button class="btn soft sm" :disabled="store.busy.localConnect" @click="actions.connectLocal"><span v-if="store.busy.localConnect" class="spinner"></span><Icon v-else name="plug"/>连接本机工具</button>
  </div>
  <div class="divider"></div>
  <div v-if="store.local && !store.local.blocked && model.authMode === 'hybrid'" class="setting-row quick-access">
    <div><div class="label">本机快捷放行</div><div class="desc">{{ store.local.localAccessEnabled ? '关闭会结束当前 AI 的授权，并停止本机任务；通道保持连接。' : '开启后无需发送验证码。关闭时仍可用手机验证码授权。' }}</div></div>
    <button class="switch" role="switch" aria-label="本机快捷放行" :aria-checked="store.local.localAccessEnabled"
      :class="{ on: store.local.localAccessEnabled }" :disabled="!connected || model.authBusy"
      @click="actions.setLocalAccess(!store.local.localAccessEnabled)"></button>
  </div>
  <div v-if="connected && model.authMode === 'off' && store.local.controlPaused" class="setting-row quick-access">
    <div><div class="label">恢复免验证</div><div class="desc">恢复后，连接到本机工具的 AI 可以直接使用。</div></div>
    <button class="btn sm soft" :disabled="model.authBusy" @click="actions.resumeWithoutAuth">恢复免验证</button>
  </div>
  <div class="setting-row">
    <div><div class="label">允许桌面操作</div><div class="desc">允许 AI 截屏、移动鼠标和输入文字。不用时建议关闭。</div></div>
    <button class="switch" role="switch" :aria-checked="!!(store.local && store.local.desktop)" aria-label="允许桌面操作"
      :class="{ on: store.local && store.local.desktop }" :disabled="!connected || store.busy.desktop"
      @click="actions.setDesktop(!(store.local && store.local.desktop))"></button>
  </div>
  <div class="setting-row">
    <div><div class="label">停止本机任务</div><div class="desc">立即结束 AI 在这台电脑上启动的任务，并关闭桌面操作。</div></div>
    <button class="btn sm danger" :disabled="!connected || store.busy.stopTasks" @click="actions.stopTasks"><Icon name="stop"/>全部停止</button>
  </div>
  <div v-if="withWorkspace && store.local && store.local.workspace" class="auth-foot">
    <div class="row"><span>AI 的工作目录</span><button class="link-btn" @click="actions.openFolder('workspace')">打开文件夹</button></div>
    <div class="path selectable" :title="store.local.workspace"><bdi>{{ store.local.workspace }}</bdi></div>
  </div>
</section>`
  };

  const AuthorizationSettings = {
    components: { Icon },
    setup: shared,
    template: `
<section v-if="store.local && !store.local.blocked && store.local.paired" class="card authorization-settings">
  <div class="section-head"><h2 class="section-title">授权方式</h2><span class="hint">只影响这台电脑的本机工具</span></div>
  <div class="auth-modes" role="radiogroup" aria-label="本机工具授权方式">
    <button v-for="option in [{ value: 'totp', title: '手机验证码', text: '每位 AI 首次使用前，提供手机验证器上的验证码。' }, { value: 'hybrid', title: '本机放行＋验证码', text: '在电脑前一键放行；不在电脑前仍可用手机验证码。' }, { value: 'off', title: '免验证', text: '连接到本机工具的 AI 可直接使用，无需身份验证。' }]"
      :key="option.value" role="radio" :aria-checked="model.authMode === option.value" :class="{ selected: model.authMode === option.value }"
      :disabled="model.authBusy" @click="actions.setAuthMode(option.value)">
      <span class="mode-heading"><span class="mode-radio"></span>{{ option.title }}</span><span class="mode-desc">{{ option.text }}</span>
    </button>
  </div>
  <div class="auth-mode-note">更改授权方式会结束当前 AI 的授权和本机任务；连接通道和验证器绑定保留。</div>
  <div v-if="model.authMode === 'off'" class="auth-mode-note">免验证会允许连接到本机工具的 AI 读写文件和运行命令。结束配对可暂停，之后需在本机显式恢复。</div>
  <div v-else-if="model.authMode === 'hybrid'" class="auth-mode-note">快捷放行在“AI 授权”卡片中开启；结束配对、主动断开或程序重启后自动关闭。临时网络重连会保留当前授权。</div>
  <div class="setting-row authenticator-row">
    <div><div class="label">手机验证器 <span class="tag" :class="store.local.totp ? 'green' : 'gray'">{{ store.local.totp ? '已绑定' : '未绑定' }}</span></div>
      <div class="desc">{{ store.local.totp ? '绑定保留，可继续用手机验证码进行远程授权。' : '可扫码或手动输入设置密钥。选择本机放行或免验证时，可以稍后绑定。' }}</div></div>
    <button v-if="!store.local.totp" class="btn sm" :disabled="store.busy.totpSetup || model.authBusy" @click="actions.bindAuthenticator"><Icon name="key"/>绑定验证器</button>
  </div>
</section>`
  };

  const SetupCard = {
    components: { Icon },
    setup() {
      const name = ref('');
      watch(() => store.local && store.local.deviceName, (value) => { if (value && !name.value) name.value = value; }, { immediate: true });
      const steps = [
        { title: '登记这台电脑', text: '起一个好认的名字，AI 会按名字找到它。' },
        { title: '选择授权方式', text: '默认手机验证码，也可选择本机放行或免验证。' },
        { title: '连接本机工具', text: '连接后，AI 才能请求使用这台电脑。' },
        { title: '把验证码告诉 AI', text: '在对话里说明用这台电脑，并给出验证器上的当前验证码。' }
      ];
      return { ...shared(), name, steps };
    },
    template: `
<section class="card setup" v-if="model.setupStep">
  <div class="section-head"><h2 class="section-title">完成首次设置</h2><span class="hint">只需要做一次，以后打开程序直接用</span></div>
  <div class="steps">
    <div v-for="(step, i) in steps" :key="i" class="step" :class="{ done: i + 1 < model.setupStep, current: i + 1 === model.setupStep }">
      <div class="step-title">{{ step.title }}</div><div class="step-text">{{ step.text }}</div>
    </div>
  </div>
  <div class="inset" style="margin-top:14px">
    <div v-if="model.setupStep === 1" class="field">
      <label for="device-name">电脑名称</label>
      <div class="field-row">
        <input id="device-name" class="input" v-model="name" maxlength="80" placeholder="例如：书房台式机" @keydown.enter="actions.register(name)">
        <button class="btn primary" :disabled="!name.trim() || store.busy.register || !store.app.canRegister" @click="actions.register(name)">
          <span v-if="store.busy.register" class="spinner"></span>登记这台电脑</button>
      </div>
      <div class="faint" style="font-size:12.5px" v-if="!store.app.canRegister">这个版本没有配置设备登记，请联系提供者。</div>
    </div>
    <div v-else-if="model.setupStep === 2" class="setting-row">
      <div><div class="label">绑定手机验证器</div><div class="desc">扫码或手动输入密钥。也可在“本机工具”中选择其他授权方式。</div></div>
      <button class="btn primary" :disabled="store.busy.totpSetup" @click="actions.bindAuthenticator"><span v-if="store.busy.totpSetup" class="spinner"></span><Icon v-else name="key"/>绑定验证器</button>
    </div>
  </div>
</section>`
  };

  const Banners = {
    components: { Icon },
    setup: shared,
    template: `
<div v-if="!store.app.configured" class="banner error"><Icon name="alert"/><div class="grow"><b>这个版本不能连接云端。</b> {{ store.app.problem }}</div></div>
<div v-else-if="model.localView.kind === 'blocked' && model.localView.reason === 'legacy'" class="banner">
  <Icon name="alert"/>
  <div class="grow"><b>旧版启动器还在运行。</b> 本机工具暂时由它使用。请在旧版的窗口或托盘菜单中选择“退出并断开”，这里会自动接管。云端工作台不受影响，可以照常使用。</div>
  <button class="btn sm" @click="actions.showLegacy">显示旧版窗口</button>
</div>
<div v-else-if="model.localView.kind === 'blocked'" class="banner"><Icon name="alert"/><div class="grow">{{ model.localView.message }}</div></div>
<div v-else-if="store.local && store.local.error" class="banner error"><Icon name="alert"/><div class="grow">{{ store.local.error }}</div></div>`
  };

  const HomePage = {
    components: { Icon, AuthPanel, ActivityList, SetupCard, Banners, ServerPanel },
    setup() {
      const subtitle = computed(() => {
        const wb = model.wbView, lv = model.localView;
        if (!store.app.configured) return '这个版本还不能连接云端，请联系提供者获取正式版本。';
        if (model.setupStep) return '先完成下面的首次设置，AI 就能在你授权后使用这台电脑。';
        if (wb.connected && lv.kind === 'connected') return '工作台和本机工具都已连接。AI 将按你选择的授权方式使用这台电脑。';
        if (wb.connected) return '工作台已连接。需要让 AI 使用这台电脑时，再连接本机工具。';
        return '从这里打开云端工作台，或连接本机工具让 AI 在你授权后使用这台电脑。';
      });
      const pcAction = computed(() => {
        const k = model.localView.kind;
        if (k === 'connected') return { label: '断开本机工具', icon: 'power', cls: 'btn sm', run: actions.disconnectLocal, busy: store.busy.localDisconnect };
        if (k === 'disconnected' || k === 'error') return { label: '连接本机工具', icon: 'plug', cls: 'btn soft sm', run: actions.connectLocal, busy: store.busy.localConnect };
        if (k === 'unregistered' || k === 'unbound') return { label: '完成设置', icon: 'key', cls: 'btn soft sm', run: () => go('local') };
        return { label: '查看本机工具', icon: 'laptop', cls: 'btn sm', run: () => go('local') };
      });
      const laneClass = (tone) => tone === 'green' ? 'on' : tone === 'blue' ? 'busy' : tone === 'amber' ? 'warn' : '';
      return { ...shared(), subtitle, pcAction, laneClass, greeting, customName };
    },
    template: `
<div class="page"><div class="page-inner">
  <div class="page-head">
    <div>
      <h1 class="greeting"><span class="avatar-circle lg" aria-hidden="true"><img v-if="store.profile.avatar" :src="store.profile.avatar" alt=""><Icon v-else name="user"/></span>{{ greeting(store.now) }}{{ customName() ? '，' + customName() : '' }}
        <span v-if="store.local && store.local.paired" class="tag green">{{ model.deviceName }} 已登记</span>
        <span v-else-if="store.local && !store.local.blocked" class="tag gray">尚未登记</span></h1>
      <p>{{ subtitle }}</p>
    </div>
  </div>
  <Banners/>

  <section class="linkmap" aria-label="连接状态">
    <div class="linkmap-grid">
      <div class="node">
        <div class="node-badge"><Icon name="phone"/></div>
        <div class="node-name">手机</div>
        <div class="node-sub">Orca Mobile</div>
        <button class="btn sm" @click="actions.go('mobile')"><Icon name="qr"/>扫码配对</button>
      </div>
      <div class="lanes"><div class="lane"><span class="lane-label">扫码后随时连接</span></div></div>
      <div class="node cloud">
        <div class="node-badge"><Icon name="cloud"/></div>
        <div class="node-name">云端 Orca</div>
        <div class="node-sub">{{ store.app.host || '未配置服务器' }}</div>
        <button class="btn primary sm" :disabled="!store.app.configured || model.wbView.busy" @click="actions.openWorkbench(false)">
          <span v-if="model.wbView.busy" class="spinner"></span><Icon v-else name="workbench"/>{{ model.wbView.connected ? '进入工作台' : '打开工作台' }}</button>
      </div>
      <div class="lanes pair">
        <div class="lane" :class="laneClass(model.wbView.tone)">
          <i v-if="model.wbView.connected" class="flow"></i>
          <span class="lane-label"><span class="dot" :class="model.wbView.dot"></span>工作台网页<span class="faint">{{ model.wbView.label }}</span></span>
        </div>
        <div class="lane" :class="laneClass(model.localView.tone)">
          <i v-if="model.localView.kind === 'connected'" class="flow second"></i>
          <span class="lane-label"><span class="dot" :class="model.localView.dot"></span>本机工具<span class="faint">{{ model.localView.label }}</span></span>
        </div>
      </div>
      <div class="node" :class="{ live: model.localView.kind === 'connected' }">
        <div class="node-badge"><Icon name="laptop"/></div>
        <div class="node-name">这台电脑</div>
        <div class="node-sub">{{ model.deviceName }}</div>
        <button :class="pcAction.cls" :disabled="pcAction.busy" @click="pcAction.run()"><span v-if="pcAction.busy" class="spinner"></span><Icon v-else :name="pcAction.icon"/>{{ pcAction.label }}</button>
      </div>
    </div>
  </section>

  <SetupCard/>
  <ServerPanel/>

  <div class="home-grid">
    <AuthPanel with-workspace/>
    <section class="card">
      <div class="section-head"><h2 class="section-title">最近活动</h2><button class="link-btn" @click="actions.go('local')">查看全部</button></div>
      <ActivityList :items="model.activity" :limit="6"/>
    </section>
  </div>
</div></div>`
  };

  const WorkbenchPage = {
    components: { Icon, Logo },
    setup() {
      const wbId = store.selectedWorkbench;
      const view = ref(null);
      let observer = null;
      function sync() {
        const el = view.value;
        if (!el) return;
        const r = el.getBoundingClientRect();
        B.send('wb.layout', { workbenchId: wbId, visible: true, x: r.left, y: r.top, w: r.width, h: r.height, dpr: window.devicePixelRatio || 1, r: 9 });
      }
      onMounted(() => {
        observer = new ResizeObserver(sync);
        observer.observe(view.value);
        window.addEventListener('resize', sync);
        sync();
        const p = store.runtime.phase;
        if (store.app.configured && !store.wb.loaded && !store.wb.busy && !store.wbManualDisconnect && !store.wb.error && p !== 'Connecting')
          actions.openWorkbench(false);
      });
      onBeforeUnmount(() => {
        if (observer) observer.disconnect();
        window.removeEventListener('resize', sync);
        B.send('wb.layout', { workbenchId: wbId, visible: false });
      });
      watch(() => store.wb.loaded, () => nextTick(sync));
      watch(() => store.wb.ready, (ready) => { if (!ready) loadSnapshot(); }, { immediate: true });
      const syncing = computed(() => model.wbView.busy || (store.wb.loaded && !store.wb.ready));
      const idle = computed(() => !store.wb.loaded && !syncing.value);
      const compatibleSnapshot = computed(() => snapshotMatchesTheme(snap, effectiveTheme.value));
      const showSnapshot = computed(() => !!snap.image && compatibleSnapshot.value && !store.wb.ready && !store.overlayPreview);
      const syncLabel = computed(() => store.wb.loaded ? '正在同步最新内容…' : (store.wb.notice || '正在连接云端工作台…'));
      const snapStyle = computed(() => ({ width: (snap.w / snap.dpr) + 'px', height: (snap.h / snap.dpr) + 'px' }));
      // The selected skin owns the loading canvas, including a first connection or
      // an old snapshot from another skin. A live editor keeps its own colours.
      const loadingBg = computed(() => compatibleSnapshot.value ? snap.bg : themeCanvas.value);
      const viewStyle = computed(() => (loadingBg.value && (syncing.value || store.wb.ready || showSnapshot.value)) ? { background: loadingBg.value } : {});
      // The toolbar takes on the workbench's own background, so a dark Orca page
      // and the app chrome read as one surface.
      const dark = computed(() => {
        const m = /rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)/.exec(loadingBg.value || '');
        return !!m && (0.2126 * m[1] + 0.7152 * m[2] + 0.0722 * m[3]) / 255 < 0.45 && (syncing.value || store.wb.ready || showSnapshot.value);
      });
      const wbStyle = computed(() => dark.value ? { '--wb-bar': 'color-mix(in srgb, ' + loadingBg.value + ' 92%, #fff)' } : {});
      const current = computed(() => store.workbenchItems.length > 1 ? store.workbenchItems.find((item) => item.id === store.selectedWorkbench) : null);
      const tabState = (item) => {
        const ctx = store.contexts[item.id], p = ctx.runtime.phase;
        if (ctx.wb.busy || p === 'Connecting') return { dot: 'busy', label: '正在连接' };
        if (p === 'Connected' || p === 'Opened') return { dot: 'on', label: p === 'Opened' ? '已打开' : '已连接' };
        if (ctx.wb.error) return { dot: 'err', label: '连接未完成' };
        return { dot: '', label: '未打开' };
      };
      return { ...shared(), view, snap, syncing, idle, showSnapshot, syncLabel, snapStyle, viewStyle, dark, wbStyle, current, markHtml, tabState };
    },
    template: `
<div class="wb" :class="{ dark, tabbed: !!current }" :style="wbStyle">
  <div v-if="current" class="wb-tabs" role="tablist" aria-label="工作室">
    <button v-for="item in store.workbenchItems" :key="item.id" class="wb-tab" role="tab" :class="[item.id, { on: item.id === store.selectedWorkbench }]"
      :aria-selected="item.id === store.selectedWorkbench" :title="item.displayName + '：' + tabState(item).label" @click="actions.chooseWorkbench(item.id, 'workbench')">
      <span class="mark xs" :class="item.id" v-html="markHtml(item.id)"></span>
      <span class="wb-tab-name">{{ item.displayName }}</span>
      <span class="dot" :class="tabState(item).dot" aria-hidden="true"></span>
    </button>
  </div>
  <div class="wb-toolbar">
    <button class="btn ghost icon-only" title="后退" aria-label="后退" :disabled="!store.wb.loaded || !store.wb.canBack" @click="actions.wbNav('back')"><Icon name="back"/></button>
    <button class="btn ghost icon-only" title="前进" aria-label="前进" :disabled="!store.wb.loaded || !store.wb.canForward" @click="actions.wbNav('forward')"><Icon name="forward"/></button>
    <button class="btn ghost icon-only" title="重新加载" aria-label="重新加载" :disabled="!store.wb.loaded" @click="actions.wbNav('reload')"><span v-if="store.wb.navigating" class="spinner"></span><Icon v-else name="refresh"/></button>
    <button class="btn ghost icon-only" title="回到工作台首页" aria-label="回到工作台首页" :disabled="!store.wb.loaded" @click="actions.wbNav('home')"><Icon name="house"/></button>
    <span class="sep"></span>
    <span class="wb-status"><span class="dot" :class="model.wbView.dot"></span>{{ model.wbView.label }}</span>
    <span class="wb-title">{{ store.wb.title }}</span>
    <button v-if="model.wbView.needsReconnect" class="btn soft sm" :disabled="model.wbView.busy" @click="actions.openWorkbench(false)"><Icon name="refresh"/>重新连接</button>
    <button class="btn ghost sm" :disabled="model.wbView.busy || !store.app.configured" title="工作台提示未配对或一直连不上时使用" @click="actions.repairWorkbench"><Icon name="link"/>重新配对</button>
    <button v-if="store.wb.loaded || store.runtime.canDisconnect" class="btn ghost sm danger" :disabled="store.busy.wbDisconnect" @click="actions.disconnectWorkbench"><Icon name="power"/>断开</button>
    <button v-if="store.app.devMode && store.wb.loaded" class="btn ghost sm" @click="actions.wbNav('devtools')">DevTools</button>
  </div>
  <div class="wb-view" ref="view" :style="viewStyle">
    <div v-if="showSnapshot" class="wb-snapshot" :class="{ dim: idle, live: syncing }" aria-hidden="true"><img :src="snap.image" :style="snapStyle" alt=""></div>
    <div v-if="syncing && !showSnapshot && !store.wb.ready" class="wb-loading"><span class="spinner"></span></div>
    <div v-if="syncing" class="wb-sync-pill" role="status"><span class="spinner"></span>{{ syncLabel }}<button v-if="store.wb.loaded && !store.wb.ready" @click="actions.wbNav('reveal')">立即显示</button></div>
    <img v-if="store.overlayPreview" class="wb-preview" :src="store.overlayPreview" alt="">
    <div v-if="store.wb.ready && !native && !store.overlayPreview" class="wb-preview-note">设计预览：这里显示云端工作室页面</div>
    <div v-if="idle" class="wb-empty" :class="{ over: showSnapshot }">
      <div class="wb-empty-inner">
        <Logo/>
        <h2>{{ showSnapshot ? '工作室已断开' : '云端工作室' }}</h2>
        <p v-if="store.wb.error" style="color:var(--red)">{{ store.wb.error }}</p>
        <p v-else-if="showSnapshot">下面是上次离开时的画面。重新连接后会同步到最新内容。</p>
        <p v-else>直接在这个窗口里使用云端工作室。连接会在后台自动续租；关闭窗口时程序留在托盘，连接不断。</p>
        <div class="btn-row">
          <button class="btn primary lg" :disabled="!store.app.configured" @click="actions.openWorkbench(false)"><Icon name="workbench"/>{{ store.wb.error ? '重试' : showSnapshot ? '重新连接' : '打开工作室' }}</button>
        </div>
        <div class="foot" v-if="store.wb.notice">{{ store.wb.notice }}</div>
        <div class="foot" v-else>工作室提示“未配对”或一直连不上？ <button class="link-btn" @click="actions.repairWorkbench">重新配对</button></div>
      </div>
    </div>
  </div>
</div>`
  };

  const LocalPage = {
    components: { Icon, AuthPanel, AuthorizationSettings, SetupCard, Banners },
    setup() {
      const tab = ref('recent');
      const conn = computed(() => {
        const k = model.localView.kind;
        const texts = {
          connected: '通道已连接。AI 将按你选择的授权方式使用这台电脑。',
          connecting: '正在连接云端，请稍候。',
          disconnected: '连接后，AI 才能按所选授权方式请求使用这台电脑。',
          error: '连接没有成功，请检查网络后重新连接。',
          unregistered: '先登记这台电脑，再选择授权方式。',
          unbound: '请绑定验证器，或选择“本机放行＋验证码”等其他授权方式。'
        };
        return { text: texts[k] || model.localView.message || '本机工具暂时不可用。' };
      });
      const running = computed(() => (store.local && !store.local.blocked && store.local.activities) || []);
      const recentList = computed(() => (store.local && !store.local.blocked && store.local.recent) || []);
      const rows = computed(() => tab.value === 'running' ? running.value : recentList.value);
      return { ...shared(), tab, conn, running, rows, methodLabel, relTime };
    },
    template: `
<div class="page"><div class="page-inner">
  <div class="page-head">
    <div>
      <h1>本机工具 <span class="tag" :class="model.localView.tone">{{ model.localView.label }}</span></h1>
      <p>让云端助手在这台电脑上读写文件、运行命令和操作桌面。选择手机验证码、本机快捷放行或免验证。</p>
    </div>
  </div>
  <Banners/>
  <AuthorizationSettings/>
  <SetupCard/>

  <section class="card conn-card">
    <div class="auth-icon" :class="model.localView.tone"><Icon name="plug"/></div>
    <div class="grow">
      <div class="auth-title">本机工具通道</div>
      <div class="auth-text">{{ conn.text }}</div>
    </div>
    <button v-if="model.localView.kind === 'connected' || model.localView.kind === 'connecting'" class="btn" :disabled="store.busy.localDisconnect" @click="actions.disconnectLocal">
      <span v-if="store.busy.localDisconnect" class="spinner"></span><Icon v-else name="power"/>断开本机工具</button>
    <button v-else class="btn primary" :disabled="!['disconnected','error'].includes(model.localView.kind) || store.busy.localConnect" @click="actions.connectLocal">
      <span v-if="store.busy.localConnect" class="spinner"></span><Icon v-else name="plug"/>连接本机工具</button>
  </section>

  <div class="two-col">
    <AuthPanel/>
    <section class="card">
      <div class="section-head"><h2 class="section-title">工作目录</h2></div>
      <p class="muted" style="margin:0 0 10px;font-size:13.5px">AI 默认在这里为每个项目建一个子文件夹，下载和生成的文件都放在里面。</p>
      <div class="path selectable" :title="store.local && store.local.workspace"><bdi>{{ (store.local && store.local.workspace) || '登记后显示' }}</bdi></div>
      <div class="btn-row" style="margin-top:12px">
        <button class="btn sm" :disabled="!store.local || store.local.blocked || model.localView.kind === 'connected' || store.busy.pickWorkspace || store.busy.setWorkspace" @click="actions.pickWorkspace"><Icon name="folder"/>更改目录</button>
        <button class="btn sm ghost" :disabled="!store.local || !store.local.workspace" @click="actions.openFolder('workspace')"><Icon name="external"/>打开文件夹</button>
      </div>
      <div class="faint" style="font-size:12.5px;margin-top:8px" v-if="model.localView.kind === 'connected'">更改目录前需要先断开本机工具。</div>
      <div class="divider"></div>
      <dl class="kv">
        <dt>电脑名称</dt><dd>{{ model.deviceName }}</dd>
        <dt>设备 ID</dt><dd class="selectable">{{ (store.local && store.local.deviceId) || '登记后显示' }}</dd>
        <dt>验证器</dt><dd>{{ store.local && store.local.totp ? '已绑定' : '未绑定' }}</dd>
      </dl>
    </section>
  </div>

  <section class="card" style="margin-top:16px">
    <div class="section-head">
      <h2 class="section-title">活动记录</h2>
      <div class="tabs" role="tablist">
        <button role="tab" :aria-selected="tab === 'recent'" :class="{ on: tab === 'recent' }" @click="tab = 'recent'">最近记录</button>
        <button role="tab" :aria-selected="tab === 'running'" :class="{ on: tab === 'running' }" @click="tab = 'running'">进行中 {{ running.length }}</button>
      </div>
    </div>
    <table v-if="rows.length" class="table">
      <thead><tr><th style="width:112px">时间</th><th style="width:120px">助手</th><th style="width:130px">操作</th><th>位置</th><th style="width:70px">结果</th></tr></thead>
      <tbody>
        <tr v-for="item in rows" :key="item.id + item.status">
          <td class="num faint">{{ item.status === 'running' ? relTime(item.startedAt, store.now) : relTime(item.at || item.startedAt, store.now) }}</td>
          <td>{{ item.agent || '—' }}<div class="faint" style="font-size:12px" v-if="item.project && item.project !== 'default'">{{ item.project }}</div></td>
          <td>{{ methodLabel(item.method) }}</td>
          <td class="path-cell" :title="item.path"><bdi>{{ item.path }}</bdi></td>
          <td><span class="tag" :class="item.status === 'error' ? 'red' : item.status === 'running' ? '' : 'green'">{{ item.status === 'error' ? '失败' : item.status === 'running' ? '进行中' : '完成' }}</span></td>
        </tr>
      </tbody>
    </table>
    <div v-else class="empty"><Icon name="clock"/>{{ tab === 'running' ? '现在没有正在进行的操作。' : '还没有活动记录。AI 使用这台电脑时，这里会列出每一步。' }}</div>
  </section>
</div></div>`
  };

  const MobilePage = {
    components: { Icon },
    setup() {
      const remaining = computed(() => Math.max(0, Math.round((store.mobile.expiresAt - store.now) / 1000)));
      const percent = computed(() => {
        const total = store.mobile.total || 180000;
        return Math.max(0, Math.min(100, ((store.mobile.expiresAt - store.now) / total) * 100));
      });
      return { ...shared(), remaining, percent, mmss };
    },
    template: `
<div class="page"><div class="page-inner">
  <div class="page-head">
    <div>
      <h1>手机连接</h1>
      <p>用官方 Orca Mobile 扫码配对后，可以在手机上随时查看和使用云端工作台。每台手机单独配对，为新手机生成二维码不会影响已经配对的手机。</p>
    </div>
  </div>
  <div v-if="!store.app.configured" class="banner error"><Icon name="alert"/><div class="grow">{{ store.app.problem }}</div></div>
  <div class="mobile-grid">
    <section class="card qr-card">
      <div class="qr-frame" :class="{ empty: !store.mobile.qr }">
        <img v-if="store.mobile.qr" :src="store.mobile.qr" alt="手机配对二维码">
        <div v-else><Icon name="qr"/><div style="margin-top:8px;font-size:13px">{{ store.mobile.claimed ? '这台手机已经配对' : '生成后在这里显示二维码' }}</div></div>
      </div>
      <div v-if="store.mobile.qr" class="countdown">
        <div class="countdown-bar"><i :style="{ width: percent + '%' }"></i></div>
        <div class="countdown-text num">{{ mmss(remaining) }} 后失效</div>
      </div>
      <div class="btn-row">
        <button class="btn primary" :disabled="!store.app.configured || store.busy.mobile" @click="actions.generateQr"><span v-if="store.busy.mobile" class="spinner"></span><Icon v-else name="qr"/>{{ store.mobile.qr ? '重新生成' : '生成二维码' }}</button>
        <button class="btn" :disabled="!store.mobile.qr" @click="actions.copyPairing"><Icon name="copy"/>复制配对码</button>
      </div>
      <p class="faint" style="font-size:12.5px;margin:14px 0 0">二维码只用于这一次配对，3 分钟内有效。不要截图发给别人。</p>
    </section>
    <section class="card">
      <div class="section-head"><h2 class="section-title">怎么配对</h2></div>
      <ol class="ol">
        <li><div class="t">安装官方 Orca Mobile</div><div class="d">安卓可以从工作台服务器的下载页安装；iPhone 在 App Store 搜索 Orca Mobile。</div>
          <button class="btn sm" style="margin-top:10px" :disabled="!store.app.configured" @click="actions.openMobileHelp"><Icon name="external"/>打开下载页面</button></li>
        <li><div class="t">在 App 里点 Pair，扫描左边的二维码</div><div class="d">扫不了的时候，可以点“复制配对码”，再粘贴到 App 的配对输入框。</div></li>
        <li><div class="t">配对完成</div><div class="d">以后直接打开 App 即可，不需要每次扫码。换新手机时再来这里生成一次。</div></li>
      </ol>
    </section>
  </div>
</div></div>`
  };

  const SettingsPage = {
    components: { Icon },
    setup() {
      const updateText = computed(() => {
        const u = store.update;
        if (!u.enabled) return u.message || '在线更新未启用。';
        if (u.state === 'checking') return '正在检查更新…';
        if (u.state === 'available') return '发现新版本 ' + u.available + '。';
        if (u.state === 'downloading') return '正在下载新版本… ' + u.progress + '%';
        if (u.state === 'ready') return '新版本已下载，重启后完成更新。';
        if (u.message) return u.message;
        return u.lastChecked ? '上次检查：' + relTime(u.lastChecked, store.now) : '启动后会自动检查一次。';
      });
      const proxyShown = computed(() => !!model.server.proxy && (store.proxyPref === null ? model.server.proxy.enabled : store.proxyPref));
      const pwd = reactive({ current: '', next: '', confirm: '', busy: false, error: '' });
      async function changePassword() {
        if (pwd.busy) return;
        pwd.error = '';
        if (!pwd.current) { pwd.error = '请输入当前密码。'; return; }
        if (pwd.next.length < 8 || pwd.next.length > 128) { pwd.error = '新密码长度需在 8 至 128 位之间。'; return; }
        if (pwd.next !== pwd.confirm) { pwd.error = '两次输入的新密码不一致。'; return; }
        pwd.busy = true;
        try {
          const reply = await actions.changeOwnPassword(pwd.current, pwd.next);
          pwd.current = ''; pwd.next = ''; pwd.confirm = '';
          const revoked = reply && reply.revokedOtherSessions ? '，已使其他设备 ' + reply.revokedOtherSessions + ' 个会话下线' : '';
          notify('登录密码已更新' + revoked + '。', 'success', 4500);
        } catch (error) {
          pwd.error = (error && error.message) || '修改密码失败，请重试。';
        } finally {
          pwd.busy = false;
        }
      }
      return { ...shared(), updateText, SKINS, proxyShown, pwd, changePassword };
    },
    template: `
<div class="page"><div class="page-inner" style="max-width:880px">
  <div class="page-head"><div><h1>设置</h1><p>调整外观、窗口行为、账号安全、启动方式和在线更新。</p></div></div>

  <section class="card settings-card">
    <h2 class="section-title">外观</h2>
    <div class="skins" role="radiogroup" aria-label="皮肤">
      <button v-for="skin in SKINS" :key="skin.id" class="skin" :class="{ on: store.settings.theme === skin.id }" role="radio" :aria-checked="store.settings.theme === skin.id" @click="actions.setSetting('theme', skin.id)">
        <span class="skin-preview" :class="skin.id" aria-hidden="true"><span class="sp-nav"><i></i><i></i><i></i></span><span class="sp-panel"><i></i><b></b><u></u></span></span>
        <span class="skin-name">{{ skin.name }}<span v-if="store.settings.theme === skin.id" class="check"><Icon name="check"/></span></span>
        <span class="skin-desc">{{ skin.desc }}</span>
      </button>
    </div>
  </section>

  <section class="card settings-card">
    <h2 class="section-title">账号安全 · 修改登录密码</h2>
    <form class="pwd-form" autocomplete="off" @submit.prevent="changePassword">
      <div class="pwd-grid">
        <div class="field"><label for="pwd-current">当前密码</label><input id="pwd-current" v-model="pwd.current" class="input" type="password" autocomplete="current-password" :disabled="pwd.busy" placeholder="输入当前密码"></div>
        <div class="field"><label for="pwd-next">新密码（8~128 位）</label><input id="pwd-next" v-model="pwd.next" class="input" type="password" autocomplete="new-password" :disabled="pwd.busy" placeholder="输入新密码"></div>
        <div class="field"><label for="pwd-confirm">确认新密码</label><input id="pwd-confirm" v-model="pwd.confirm" class="input" type="password" autocomplete="new-password" :disabled="pwd.busy" placeholder="再次输入新密码"></div>
      </div>
      <div class="pwd-foot">
        <span class="faint" style="font-size:12px">修改成功后，同一账号在其他设备上的旧登录会自动下线。</span>
        <button class="btn primary sm" type="submit" :disabled="pwd.busy || !pwd.current || !pwd.next"><span v-if="pwd.busy" class="spinner"></span><Icon v-else name="key"/>保存新密码</button>
      </div>
      <div v-if="pwd.error" class="pwd-error" role="alert">{{ pwd.error }}</div>
    </form>
  </section>

  <section class="card settings-card">
    <h2 class="section-title">窗口与启动</h2>
    <div class="setting-row">
      <div><div class="label">关闭主窗口时</div><div class="desc">隐藏到托盘时，工作室和本机工具的连接都会保持。</div></div>
      <div class="segmented" role="radiogroup" aria-label="关闭主窗口时">
        <button role="radio" :aria-checked="store.settings.closeAction === 'tray'" :class="{ on: store.settings.closeAction === 'tray' }" @click="actions.setSetting('closeAction', 'tray')">隐藏到托盘</button>
        <button role="radio" :aria-checked="store.settings.closeAction === 'exit'" :class="{ on: store.settings.closeAction === 'exit' }" @click="actions.setSetting('closeAction', 'exit')">退出并断开</button>
      </div>
    </div>
    <div class="setting-row">
      <div><div class="label">开机时自动启动</div><div class="desc">启动后留在托盘，不会弹出窗口。</div></div>
      <button class="switch" role="switch" aria-label="开机时自动启动" :aria-checked="store.settings.startWithWindows" :class="{ on: store.settings.startWithWindows }" @click="actions.setSetting('startWithWindows', !store.settings.startWithWindows)"></button>
    </div>
    <div class="setting-row">
      <div><div class="label">启动后自动打开工作室</div><div class="desc">打开程序时直接连接并进入云端工作室。</div></div>
      <button class="switch" role="switch" aria-label="启动后自动打开工作室" :aria-checked="store.settings.autoOpenWorkbench" :class="{ on: store.settings.autoOpenWorkbench }" @click="actions.setSetting('autoOpenWorkbench', !store.settings.autoOpenWorkbench)"></button>
    </div>
    <div class="setting-row">
      <div><div class="label">在后台提前准备工作室</div><div class="desc">程序启动后就在后台连接并加载工作室，点开时立即可用。</div></div>
      <button class="switch" role="switch" aria-label="在后台提前准备工作室" :aria-checked="store.settings.preloadWorkbench" :class="{ on: store.settings.preloadWorkbench }" @click="actions.setSetting('preloadWorkbench', !store.settings.preloadWorkbench)"></button>
    </div>
    <div class="setting-row">
      <div><div class="label">启动后自动连接本机工具</div><div class="desc">授权按“本机工具”中所选方式进行；重启后本机快捷放行保持关闭。</div></div>
      <button class="switch" role="switch" aria-label="启动后自动连接本机工具" :aria-checked="store.settings.autoConnectLocal" :class="{ on: store.settings.autoConnectLocal }" @click="actions.setSetting('autoConnectLocal', !store.settings.autoConnectLocal)"></button>
    </div>
  </section>

  <section class="card settings-card">
    <h2 class="section-title">服务器状态</h2>
    <div class="setting-row">
      <div><div class="label">显示代理保护状态</div>
        <div class="desc">{{ model.server.proxy ? '在首页服务器面板里显示代理保护组件是否就绪。只影响显示，不会开关代理。按服务器分别记住。' : '这台服务器没有提供代理保护监测，打开也不会显示。' }}</div></div>
      <button class="switch" role="switch" aria-label="显示代理保护状态" :aria-checked="proxyShown" :class="{ on: proxyShown }" :disabled="!model.server.proxy" @click="actions.setProxyPref(!proxyShown)"></button>
    </div>
  </section>

  <section class="card settings-card">
    <h2 class="section-title">在线更新</h2>
    <div class="setting-row">
      <div><div class="label">当前版本 v{{ store.update.current || store.app.version }}</div><div class="desc">{{ updateText }}</div></div>
      <div class="btn-row">
        <button v-if="store.update.state === 'available'" class="btn primary sm" :disabled="store.busy.updateDownload" @click="actions.downloadUpdate"><Icon name="download"/>下载新版本</button>
        <button v-else-if="store.update.state === 'ready'" class="btn primary sm" @click="actions.restartToUpdate"><Icon name="refresh"/>重启并更新</button>
        <button v-else class="btn sm" :disabled="!store.update.enabled || store.update.state === 'checking' || store.update.state === 'downloading'" @click="actions.checkUpdate">
          <span v-if="store.update.state === 'checking'" class="spinner"></span><Icon v-else name="refresh"/>检查更新</button>
      </div>
    </div>
    <div v-if="store.update.state === 'downloading'" class="progress"><i :style="{ width: store.update.progress + '%' }"></i></div>
    <div v-if="store.update.notes && (store.update.state === 'available' || store.update.state === 'ready')" class="notes">{{ store.update.notes }}</div>
    <div class="divider"></div>
    <div class="setting-row">
      <div><div class="label">自动检查更新</div><div class="desc">每次启动后和每隔 6 小时检查一次，下载前会先问你。</div></div>
      <button class="switch" role="switch" aria-label="自动检查更新" :aria-checked="store.settings.autoCheckUpdates" :class="{ on: store.settings.autoCheckUpdates }" :disabled="!store.update.enabled" @click="actions.setSetting('autoCheckUpdates', !store.settings.autoCheckUpdates)"></button>
    </div>
  </section>

  <section class="card settings-card">
    <h2 class="section-title">数据</h2>
    <div class="setting-row">
      <div style="min-width:0"><div class="label">程序数据</div><div class="desc selectable">{{ store.app.dataRoot }}</div></div>
      <button class="btn sm" @click="actions.openFolder('data')"><Icon name="folder"/>打开</button>
    </div>
    <div class="setting-row">
      <div style="min-width:0"><div class="label">本机工具数据</div><div class="desc">设备身份和验证器绑定加密保存在这里，不要复制给别人。</div><div class="desc selectable">{{ store.app.backendRoot }}</div></div>
      <button class="btn sm" @click="actions.openFolder('backend')"><Icon name="folder"/>打开</button>
    </div>
  </section>

  <section class="card settings-card">
    <h2 class="section-title">关于</h2>
    <dl class="kv">
      <dt>账号</dt><dd>{{ store.account.username || profileName() }} <span v-if="store.account.role" class="tag" :class="store.account.role === 'admin' ? 'blue' : 'gray'">{{ store.account.role === 'admin' ? '管理员' : '成员' }}</span></dd>
      <dt>服务器</dt><dd>{{ store.account.serverUrl || store.app.host || '未配置' }}</dd>
      <dt>构建</dt><dd>{{ store.app.buildId || '—' }}</dd>
      <dt>版本</dt><dd>v{{ store.app.version }}</dd>
    </dl>
    <div class="divider"></div>
    <div class="setting-row">
      <div><div class="label">退出并断开</div><div class="desc">断开这台电脑上的工作室和本机工具，然后完全退出程序。</div></div>
      <button class="btn sm danger" @click="actions.exitApp"><Icon name="logout"/>退出并断开</button>
    </div>
  </section>
</div></div>`
  };

  const HelpPage = {
    components: { Icon },
    setup: shared,
    template: `
<div class="page"><div class="page-inner">
  <div class="page-head"><div><h1>使用帮助</h1><p>第一次使用先登记电脑并选择授权方式，以后打开程序直接用。</p></div></div>
  <div class="help-grid">
    <div>
      <section class="card help">
        <h3>第一次使用这台电脑</h3>
        <ol class="ol">
          <li><div class="t">登记这台电脑</div><div class="d">在“本机工具”里填一个好认的名字，点“登记这台电脑”。已经登记过的电脑会直接显示“本机已登记”。</div></li>
          <li><div class="t">选择授权方式</div><div class="d">默认使用手机验证码；也可选择“本机放行＋验证码”或“免验证”。绑定验证器时可以扫码，也可以展开“无法扫码？手动输入密钥”，再输入当前的 6 位验证码完成绑定。绑定后二维码和密钥不再显示。</div></li>
          <li><div class="t">连接本机工具</div><div class="d">点“连接本机工具”，等状态变成“已连接”。需要 AI 截屏或操作鼠标键盘时，再打开“允许桌面操作”。</div></li>
          <li><div class="t">授权 AI 使用</div><div class="d">在对话里告诉 AI 用哪台电脑。使用手机验证码时给出当前验证码（刚用于绑定的码不能复用）；在电脑前也可开启“本机快捷放行”，让下一位请求的 AI 领取授权。</div></li>
        </ol>
      </section>
      <section class="card help">
        <h3>云端工作台</h3>
        <p>在“云端工作台”页面直接使用，不再需要单独的浏览器窗口。连接每 15 秒自动续租；程序退出或失联时，最多 65 秒后自动断开。</p>
        <p>工作台提示“未配对”或一直连不上时，点工具栏里的“重新配对”。这只影响这台电脑，手机和云端任务不受影响。</p>
      </section>
      <section class="card help">
        <h3>快捷键</h3>
        <dl class="shortcuts">
          <dt><kbd>Ctrl</kbd> + <kbd>1</kbd></dt><dd>首页</dd>
          <dt><kbd>Ctrl</kbd> + <kbd>2</kbd></dt><dd>云端工作台</dd>
          <dt><kbd>Ctrl</kbd> + <kbd>3</kbd></dt><dd>本机工具</dd>
          <dt><kbd>Ctrl</kbd> + <kbd>4</kbd></dt><dd>手机连接</dd>
          <dt><kbd>Ctrl</kbd> + <kbd>5</kbd> / <kbd>6</kbd></dt><dd>设置 / 使用帮助</dd>
        </dl>
        <p style="margin:12px 0 0;font-size:12.5px">在工作台页面里，键盘先交给 Orca 网页；点一下左侧导航后快捷键即可使用。</p>
      </section>
    </div>
    <section class="card help">
      <h3>常见问题</h3>
      <dl class="faq">
        <dt>验证码刷新得太快，来不及发？</dt><dd>程序接受当前码和前面三组没用过的码，刷新以后大约还有 90 秒可以用。同一组码只能用一次。</dd>
        <dt>授权会过期吗？</dt><dd>授权不会随验证码刷新而失效。同一 AI 进程的临时网络重连保留授权；主动断开、结束配对或程序重启后会收回，需要按所选方式重新授权。</dd>
        <dt>关闭快捷放行会怎样？</dt><dd>关闭后收回当前 AI 的授权并停止本机任务，通道保持连接，手机验证码仍可重新授权。结束配对也会收回当前授权并关闭快捷放行，免验证模式则会暂停。</dd>
        <dt>输错了几次被锁定了？</dt><dd>连续输错 5 次会锁定 5 分钟。请同时核对电脑和手机的时间是否一致。</dd>
        <dt>首页的服务器状态怎么看？</dt><dd>CPU 和内存决定还能同时跑多少任务：内存“可用”不足 1 GB 时，避免再开大型任务。出带宽是服务器发给你的速度，接近上限时，工作台网页和文件下载都会变慢。标题栏右侧一直显示这三项。</dd>
        <dt>关掉窗口会断开吗？</dt><dd>默认点 × 只是隐藏到托盘，连接保持。要彻底退出，在托盘菜单或设置里选“退出并断开”。</dd>
        <dt>“结束配对”和“断开本机工具”有什么区别？</dt><dd>结束配对只收回当前 AI 的授权，通道保持连接；断开本机工具会关闭整个通道。两者都会停止 AI 在这台电脑上的任务，设备登记和验证器绑定都会保留。</dd>
        <dt>安全吗？</dt><dd>获准的 AI 拥有当前 Windows 账户的权限，并不是沙箱。只把验证码给你信任的助手，不用时及时结束配对或断开。</dd>
      </dl>
    </section>
  </div>
</div></div>`
  };

  const ModalHost = {
    components: { Icon },
    setup() {
      const codeInput = ref(null);
      watch(() => store.modal && store.modal.kind, (kind) => { if (kind === 'totp') nextTick(() => codeInput.value && codeInput.value.focus()); });
      function cancel() {
        const m = store.modal;
        if (!m) return;
        if (m.kind === 'confirm') m.resolve(false);
        else if (m.kind === 'profile' && m.crop) m.crop = null;
        else if (!m.submitting && !m.saving) closeModal();
      }
      function onKey(event) { if (event.key === 'Escape') cancel(); }
      onMounted(() => window.addEventListener('keydown', onKey));
      onBeforeUnmount(() => window.removeEventListener('keydown', onKey));
      function digits(event) { store.modal.code = event.target.value.replace(/\D/g, '').slice(0, 6); event.target.value = store.modal.code; }

      // ----- avatar: pick, crop to a circle, export a PNG the server accepts -----
      const STAGE = 240, fileInput = ref(null);
      const shownAvatar = computed(() => { const m = store.modal; return !m || m.kind !== 'profile' ? '' : m.newAvatar !== undefined ? (m.newAvatar || '') : store.profile.avatar; });
      const nameCount = computed(() => store.modal && store.modal.kind === 'profile' ? Array.from((store.modal.name || '').trim()).length : 0);
      const dirty = computed(() => { const m = store.modal; return !!m && m.kind === 'profile' && (m.newAvatar !== undefined || (m.name || '').trim() !== profileName()); });
      function pickImage() { if (fileInput.value) fileInput.value.click(); }
      function onFile(event) {
        const file = event.target.files && event.target.files[0];
        event.target.value = '';
        const m = store.modal;
        if (!file || !m) return;
        if (file.size > 25 * 1024 * 1024) { m.error = '图片太大，请选择 25 MB 以内的图片。'; return; }
        const reader = new FileReader();
        reader.onload = () => {
          const img = new Image();
          img.onload = () => {
            const base = Math.max(STAGE / img.naturalWidth, STAGE / img.naturalHeight);
            m.crop = { src: reader.result, w: img.naturalWidth, h: img.naturalHeight, base, zoom: 1,
              x: (STAGE - img.naturalWidth * base) / 2, y: (STAGE - img.naturalHeight * base) / 2 };
            m.error = '';
          };
          img.onerror = () => { m.error = '无法读取这张图片，请换一张。'; };
          img.src = reader.result;
        };
        reader.readAsDataURL(file);
      }
      const cropStyle = computed(() => {
        const c = store.modal && store.modal.crop;
        return c ? { width: c.w + 'px', height: c.h + 'px', transform: 'translate(' + c.x + 'px,' + c.y + 'px) scale(' + (c.base * c.zoom) + ')' } : {};
      });
      function clampCrop(c) {
        const s = c.base * c.zoom;
        c.x = Math.min(0, Math.max(STAGE - c.w * s, c.x));
        c.y = Math.min(0, Math.max(STAGE - c.h * s, c.y));
      }
      function setZoom(z) {
        const c = store.modal.crop, before = c.base * c.zoom, next = c.base * Math.max(1, Math.min(4, z)), mid = STAGE / 2;
        c.x = mid - (mid - c.x) * next / before; c.y = mid - (mid - c.y) * next / before; c.zoom = next / c.base;
        clampCrop(c);
      }
      function dragStart(event) {
        const c = store.modal.crop, stage = event.currentTarget, from = { x: event.clientX, y: event.clientY, cx: c.x, cy: c.y };
        stage.setPointerCapture(event.pointerId);
        stage.onpointermove = (e) => { c.x = from.cx + e.clientX - from.x; c.y = from.cy + e.clientY - from.y; clampCrop(c); };
        stage.onpointerup = stage.onpointercancel = () => { stage.onpointermove = null; };
      }
      async function applyCrop() {
        const m = store.modal, c = m.crop, img = new Image();
        img.src = c.src;
        try { await img.decode(); } catch (error) { m.error = '无法读取这张图片，请换一张。'; return; }
        // The server keeps avatars at most 256×256 and 64 KiB; photos may need a smaller size.
        for (const size of [256, 224, 192, 160, 128, 112, 96]) {
          const canvas = document.createElement('canvas');
          canvas.width = canvas.height = size;
          const g = canvas.getContext('2d');
          g.imageSmoothingQuality = 'high';
          const k = size / STAGE, s = c.base * c.zoom * k;
          g.drawImage(img, c.x * k, c.y * k, c.w * s, c.h * s);
          const url = canvas.toDataURL('image/png');
          if (Math.floor((url.length - 22) * 3 / 4) <= 65000) { m.newAvatar = url; m.crop = null; m.error = ''; return; }
        }
        m.error = '这张图片压缩后仍然太大，请换一张简单些的图片。';
      }
      return { ...shared(), codeInput, cancel, digits, fileInput, shownAvatar, nameCount, dirty, pickImage, onFile, cropStyle, setZoom, dragStart, applyCrop };
    },
    template: `
<transition name="modal">
  <div v-if="store.modal" class="modal-backdrop" @mousedown.self="cancel">
    <div class="modal" :class="{ wide: store.modal.kind === 'profile' }" role="dialog" aria-modal="true" :aria-label="store.modal.kind === 'totp' ? '绑定手机验证器' : store.modal.kind === 'profile' ? '编辑资料' : store.modal.title">
      <template v-if="store.modal.kind === 'profile'">
        <h2>{{ store.modal.crop ? '调整头像' : '编辑资料' }}</h2>
        <div class="sub">{{ store.modal.crop ? '拖动图片调整位置，用滑块或滚轮缩放。圆圈里的部分就是头像。' : '头像和昵称保存在服务器上，换一台电脑登录也一样。不会改变登录账号和密码。' }}</div>
        <div v-if="store.modal.crop" class="crop">
          <div class="crop-stage" @pointerdown="dragStart" @wheel.prevent="setZoom(store.modal.crop.zoom * ($event.deltaY < 0 ? 1.08 : 1 / 1.08))">
            <img :src="store.modal.crop.src" :style="cropStyle" alt=""><span class="crop-ring"></span>
          </div>
          <label class="crop-zoom"><Icon name="minimize"/><input type="range" min="1" max="4" step="0.01" :value="store.modal.crop.zoom" aria-label="缩放" @input="setZoom(+$event.target.value)"><Icon name="plus"/></label>
        </div>
        <div v-else class="profile-editor">
          <div class="profile-avatar">
            <span class="avatar-circle xl"><img v-if="shownAvatar" :src="shownAvatar" alt="头像预览"><Icon v-else name="user"/></span>
            <div class="btn-row">
              <button class="btn sm" :disabled="store.modal.saving" @click="pickImage"><Icon name="image"/>更换头像</button>
              <button v-if="shownAvatar" class="btn ghost sm" :disabled="store.modal.saving" @click="store.modal.newAvatar = null">移除</button>
            </div>
            <input ref="fileInput" class="sr-only" type="file" accept="image/png,image/jpeg,image/webp,image/gif,image/bmp" tabindex="-1" aria-hidden="true" @change="onFile">
          </div>
          <div class="profile-fields">
            <div class="field">
              <label for="profile-name">昵称<span class="counter" :style="nameCount > 64 ? 'color:var(--bad)' : ''">{{ nameCount }}/64</span></label>
              <input id="profile-name" class="input" v-model="store.modal.name" maxlength="128" spellcheck="false" placeholder="给自己起个名字" :disabled="store.modal.saving" @keydown.enter="actions.saveProfile">
            </div>
            <div class="profile-hint">首页问候和侧栏显示这个昵称。图片会裁成圆形，缩小到 256 像素以内再上传。</div>
          </div>
        </div>
        <div class="modal-error" role="alert">{{ store.modal.error }}</div>
        <div class="modal-actions">
          <template v-if="store.modal.crop"><button class="btn" @click="store.modal.crop = null">返回</button><button class="btn primary" @click="applyCrop">使用这张头像</button></template>
          <template v-else><button class="btn" :disabled="store.modal.saving" @click="cancel">取消</button>
            <button class="btn primary" :disabled="store.modal.saving || !dirty" @click="actions.saveProfile"><span v-if="store.modal.saving" class="spinner"></span>保存</button></template>
        </div>
      </template>
      <template v-else-if="store.modal.kind === 'totp'">
        <h2>绑定手机验证器</h2>
        <div class="sub">在 Google Authenticator 等验证器里添加账号，扫码或手动输入密钥，再输入当前的 6 位验证码。</div>
        <template v-if="!store.modal.manual">
          <div class="qr-frame"><img :src="store.modal.qr" alt="验证器绑定二维码"></div>
          <div class="faint" style="text-align:center;font-size:12.5px;margin-bottom:12px">{{ store.modal.label }}</div>
        </template>
        <button v-if="store.modal.manualKey" class="link-btn manual-toggle" :aria-expanded="store.modal.manual" @click="store.modal.manual = !store.modal.manual">{{ store.modal.manual ? '返回扫码绑定' : '无法扫码？手动输入密钥' }}</button>
        <div v-if="store.modal.manual && store.modal.manualKey" class="manual-setup">
          <div class="faint">在验证器里选择“输入设置密钥”，填写：</div>
          <dl class="kv"><dt>账号</dt><dd class="selectable">{{ store.modal.label }}</dd><dt>发行方</dt><dd>{{ store.modal.issuer }}</dd><dt>类型</dt><dd>基于时间 · {{ store.modal.digits }} 位 · {{ store.modal.period }} 秒 · {{ store.modal.algorithm }}</dd></dl>
          <label class="manual-key-label" for="authenticator-manual-key">设置密钥（点击后可选中复制）</label>
          <input id="authenticator-manual-key" class="input manual-key" readonly :value="store.modal.manualKey" @focus="$event.target.select()" autocomplete="off" spellcheck="false">
          <div class="manual-key-note">此密钥可以生成验证码，请勿发给 AI 或其他人。绑定完成后不再显示。</div>
        </div>
        <input ref="codeInput" class="input code-input num" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000"
          :value="store.modal.code" @input="digits" @keydown.enter="actions.confirmTotp" :disabled="store.modal.submitting" aria-label="验证器上当前的 6 位验证码">
        <div class="modal-error" role="alert">{{ store.modal.error }}</div>
        <div class="modal-actions">
          <button class="btn" :disabled="store.modal.submitting" @click="cancel">稍后再绑</button>
          <button class="btn primary" :disabled="store.modal.submitting || store.modal.code.length !== 6" @click="actions.confirmTotp"><span v-if="store.modal.submitting" class="spinner"></span>确认绑定</button>
        </div>
      </template>
      <template v-else>
        <h2>{{ store.modal.title }}</h2>
        <div class="sub">{{ store.modal.text }}</div>
        <div class="modal-actions">
          <button class="btn" @click="store.modal.resolve(false)">取消</button>
          <button class="btn" :class="store.modal.danger ? 'danger' : 'primary'" @click="store.modal.resolve(true)">{{ store.modal.confirm }}</button>
        </div>
      </template>
    </div>
  </div>
</transition>`
  };

  // Design preview only (page opened outside the app): ?page=...&action=...
  function previewHooks() {
    const params = new URLSearchParams(location.search);
    if (params.get('page')) go(params.get('page'));
    if (['agents', 'devices', 'accounts'].includes(params.get('view'))) store.inventory.view = params.get('view');
    const action = params.get('action');
    setTimeout(() => {
      if (action === 'totp') actions.bindAuthenticator();
      else if (action === 'qr') { if (store.workbenchItems.length > 1) store.workbenchItems.forEach(item => dual.mobile(item)); else actions.generateQr(); }
      else if (action === 'confirm') actions.disconnectLocal();
      else if (action === 'notice') notify('已允许桌面操作（屏幕、鼠标和键盘）。', 'success', 60000);
      else if (action === 'profile') actions.openProfile();
      else if (action === 'creation' && store.page === 'instances' && canCreateIsolated.value) {
        openCreationForm(); store.creation.form.name = '独立工作室'; previewCreation();
      }
    }, 300);
  }

  // The front door: a quiet night sea drawn on a canvas. Light breathes above the
  // water, motes drift up, three swells roll by, and now and then an orca fin
  // surfaces and glides across. About 30 frames a second; paused while hidden;
  // a single still frame when the system asks for reduced motion.
  const FIN = typeof Path2D === 'function' ? new Path2D('M17 33.5c2.4-9.4 8.2-16.7 17.6-21.8-2.6 7.5-3.1 14.1-1.7 24.2-5.5 2.6-11 1.9-15.9-2.4z') : null;
  const SWELLS = [
    { base: .69, amp: .016, len: 1.15, speed: .14, phase: .3 },
    { base: .78, amp: .022, len: .86, speed: .21, phase: 2.1 },
    { base: .88, amp: .028, len: .66, speed: .29, phase: 4.0 }
  ];
  const LoginScene = {
    setup() {
      const canvas = ref(null);
      const reduced = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
      let raf = 0, last = 0, colors = null;
      const start = performance.now();
      const motes = Array.from({ length: 56 }, () => ({ x: Math.random(), y: Math.random(), r: .5 + Math.random() * 1.5, v: .005 + Math.random() * .014, tw: Math.random() * 6.28, a: .25 + Math.random() * .55 }));
      function readColors() {
        const css = getComputedStyle(document.documentElement), v = (name) => css.getPropertyValue(name).trim();
        colors = { top: v('--scene-sky-top'), mid: v('--scene-sky-mid'), sea: v('--scene-sea'), glow: v('--scene-glow'), glow2: v('--scene-glow-2'),
          waves: [v('--scene-wave-1'), v('--scene-wave-2'), v('--scene-wave-3')], crest: v('--scene-crest'), mote: v('--scene-particle'), fin: v('--scene-fin') };
      }
      const swellY = (L, x, w, h, t) => {
        const k = Math.PI * 2 / (w * L.len);
        return h * L.base + Math.sin(x * k + t * L.speed + L.phase) * h * L.amp + Math.sin(x * k * 2.1 - t * L.speed * .7 + L.phase * 1.3) * h * L.amp * .32;
      };
      function drawFin(ctx, w, h, t) {
        const cycle = 28, u = (t % cycle) / cycle;
        if (!FIN || u < .06 || u > .58) return;
        const k = (u - .06) / .52;                                  // 0 → 1 across the window, right to left
        const x = w * 1.08 - k * w * 1.16;
        const rise = Math.max(0, Math.min(1, k / .14, (1 - k) / .14));
        const size = Math.max(36, Math.min(70, w * .036));
        const crest = swellY(SWELLS[1], x, w, h, t);
        const shown = rise * .5 * size;                              // part of the fin above the water
        ctx.save();
        ctx.globalAlpha = .92;
        ctx.translate(x - .54 * size, crest - shown - .24 * size);
        ctx.scale(size / 48, size / 48);
        ctx.fillStyle = colors.fin;
        ctx.fill(FIN);
        ctx.restore();
        ctx.save();                                                  // a thin wake behind it
        ctx.globalAlpha = .4 * rise;
        ctx.strokeStyle = colors.crest;
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(x + .15 * size, crest + 1.5);
        ctx.quadraticCurveTo(x + 1.3 * size, crest + 4, x + 2.6 * size, crest + 1);
        ctx.stroke();
        ctx.restore();
      }
      function frame(now) {
        if (!reduced) raf = requestAnimationFrame(frame);
        if (document.hidden || (!reduced && now - last < 32)) return;
        last = now;
        const c = canvas.value;
        if (!c || !colors) return;
        const w = c.clientWidth, h = c.clientHeight;
        if (!w || !h) return;
        const dpr = Math.min(window.devicePixelRatio || 1, 1.75);
        if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
        const ctx = c.getContext('2d'), t = reduced ? 9 : (now - start) / 1000;
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        let g = ctx.createLinearGradient(0, 0, 0, h);
        g.addColorStop(0, colors.top); g.addColorStop(.62, colors.mid); g.addColorStop(1, colors.sea);
        ctx.fillStyle = g; ctx.fillRect(0, 0, w, h);
        ctx.globalAlpha = .82 + .18 * Math.sin(t * .33);              // light from above, breathing
        g = ctx.createRadialGradient(w * .56, h * .04, 0, w * .56, h * .04, Math.max(w, h) * .62);
        g.addColorStop(0, colors.glow); g.addColorStop(1, 'rgba(0,0,0,0)');
        ctx.fillStyle = g; ctx.fillRect(0, 0, w, h);
        ctx.globalAlpha = 1;
        g = ctx.createRadialGradient(w * .08, h * .98, 0, w * .08, h * .98, Math.max(w, h) * .5);
        g.addColorStop(0, colors.glow2); g.addColorStop(1, 'rgba(0,0,0,0)');
        ctx.fillStyle = g; ctx.fillRect(0, 0, w, h);
        ctx.fillStyle = colors.mote;
        for (const p of motes) {
          const y = (((p.y - t * p.v) % 1) + 1) % 1, py = y * h * .8, px = (p.x + Math.sin(t * .2 + p.tw) * .012) * w;
          ctx.globalAlpha = p.a * (.55 + .45 * Math.sin(t * 1.2 + p.tw)) * Math.min(1, py / (h * .5));
          ctx.beginPath(); ctx.arc(px, py, p.r, 0, Math.PI * 2); ctx.fill();
        }
        ctx.globalAlpha = 1;
        SWELLS.forEach((L, i) => {
          if (i === 1) drawFin(ctx, w, h, t);                       // the next swell covers its base
          ctx.beginPath(); ctx.moveTo(0, h);
          for (let x = 0; x <= w + 10; x += 10) ctx.lineTo(x, swellY(L, x, w, h, t));
          ctx.lineTo(w, h); ctx.closePath();
          ctx.fillStyle = colors.waves[i]; ctx.fill();
          ctx.beginPath();
          for (let x = 0; x <= w + 10; x += 10) { const y = swellY(L, x, w, h, t); if (x) ctx.lineTo(x, y); else ctx.moveTo(x, y); }
          ctx.globalAlpha = [.45, .7, 1][i]; ctx.lineWidth = [1, 1.2, 1.6][i];
          ctx.strokeStyle = colors.crest; ctx.stroke();
          // the light's path on the water: short glints on the swell under the glow
          const cx = w * .56, span = w * (.05 + i * .035), glints = 7 + i * 5;
          ctx.lineCap = 'round';
          for (let j = 0; j < glints; j++) {
            const off = ((j + .5) / glints - .5) * 2 * span + Math.sin(t * .6 + j * 2.3 + i) * 6;
            const x = cx + off, y = swellY(L, x, w, h, t) + 3 + (j % 3) * (2 + i * 2);
            const flicker = .5 + .5 * Math.sin(t * (2.2 + (j % 4) * .45) + j * 1.7 + i * 2.1);
            ctx.globalAlpha = Math.max(0, 1 - Math.abs(off) / span) * (.18 + .55 * flicker) * [.55, .75, 1][i];
            ctx.lineWidth = .9 + i * .35;
            ctx.beginPath(); ctx.moveTo(x - (4 + i * 4) * flicker, y); ctx.lineTo(x + (4 + i * 4) * flicker, y); ctx.stroke();
          }
          ctx.globalAlpha = 1;
        });
      }
      function redraw() { readColors(); if (reduced) frame(performance.now()); }
      onMounted(() => { readColors(); raf = requestAnimationFrame(frame); window.addEventListener('resize', redraw); });
      onBeforeUnmount(() => { cancelAnimationFrame(raf); window.removeEventListener('resize', redraw); });
      watch(effectiveTheme, () => nextTick(redraw));
      return { canvas };
    },
    template: '<canvas ref="canvas" class="login-scene" aria-hidden="true"></canvas>'
  };

  const LoginPage = {
    components: { Icon, Logo, LoginScene },
    setup() {
      const mode = ref('login');
      const username = ref(''), displayName = ref(''), inviteCode = ref(''), password = ref(''), confirmPassword = ref('');
      const remember = ref(true), visible = ref(false), submitting = ref(false);
      const serverInput = ref(store.account.serverUrl || '');
      const editingServer = ref(!store.account.configured);
      watch(() => store.account.serverUrl, (val) => { if (val) serverInput.value = val; }, { immediate: true });
      watch(() => store.account.configured, (ok) => { if (!ok) editingServer.value = true; });
      async function saveServer() {
        if (submitting.value || store.account.busy) return;
        submitting.value = true;
        try {
          const ok = await actions.setServerUrl(serverInput.value);
          if (ok) editingServer.value = false;
        } finally { submitting.value = false; }
      }
      async function submit() {
        if (submitting.value || store.account.busy) return;
        if (!store.account.configured) { store.account.error = '请先填写并保存云端工作室服务器地址。'; editingServer.value = true; return; }
        if (mode.value === 'register') {
          if (password.value !== confirmPassword.value) { store.account.error = '两次输入的密码不一致。'; return; }
          if (password.value.length < 8) { store.account.error = '密码长度至少为 8 位。'; return; }
          submitting.value = true;
          try { await actions.registerAccount(inviteCode.value, username.value, displayName.value || username.value, password.value, remember.value); }
          finally { password.value = ''; confirmPassword.value = ''; submitting.value = false; }
          return;
        }
        submitting.value = true;
        try { await actions.login(username.value, password.value, remember.value); }
        finally { password.value = ''; submitting.value = false; }
      }
      return { store, mode, username, displayName, inviteCode, password, confirmPassword, remember, visible, submitting, serverInput, editingServer, saveServer, submit };
    },
    template: `
<section class="login-page" aria-label="云端工作室登录">
  <LoginScene/>
  <div class="login-veil" aria-hidden="true"></div>
  <div class="login-layout">
    <div class="login-hero">
      <div class="login-mark login-enter"><Logo/><span>云端工作室<small>CLOUD STUDIO</small></span></div>
      <h1 class="login-enter d1">你的云端工作室，<br>从这里继续。</h1>
      <p class="login-enter d2">登录后直接进入分配给你的云端工作室，<br>连接隔离实例、这台电脑与手机端。</p>
      <ul class="login-points login-enter d3">
        <li><Icon name="workbench"/>Orca / T3 工作室</li><li><Icon name="laptop"/>安全本机工具桥</li><li><Icon name="phone"/>手机随时接入</li>
      </ul>
    </div>
    <form class="login-card login-enter d2" @submit.prevent="submit">
      <div class="login-mode-tabs" role="tablist" aria-label="登录或注册">
        <button type="button" role="tab" :aria-selected="mode === 'login'" :class="{ on: mode === 'login' }" @click="mode = 'login'; store.account.error = ''">账号登录</button>
        <button type="button" role="tab" :aria-selected="mode === 'register'" :class="{ on: mode === 'register' }" @click="mode = 'register'; store.account.error = ''">邀请码注册</button>
      </div>
      <h2>{{ mode === 'login' ? '登录' : '使用邀请码注册' }}</h2>
      <p class="login-sub">{{ mode === 'login' ? '连接到你部署的云端工作室网关。' : '凭管理员提供的一次性邀请码创建专属账号。' }}</p>

      <div class="login-server-bar">
        <template v-if="editingServer && store.account.serverEditable">
          <div class="login-server-edit">
            <input v-model="serverInput" class="input login-input sm" type="url" spellcheck="false" placeholder="https://studio.example.com" :disabled="submitting || store.account.busy" @keydown.enter.prevent="saveServer">
            <button type="button" class="btn sm primary" :disabled="submitting || !serverInput.trim()" @click="saveServer">连接</button>
            <button v-if="store.account.configured" type="button" class="btn sm ghost" @click="editingServer = false">取消</button>
          </div>
        </template>
        <template v-else>
          <span class="login-server-label"><Icon name="server"/>{{ store.account.serverUrl || '未配置服务器地址' }}</span>
          <button v-if="store.account.serverEditable" type="button" class="link-btn" @click="editingServer = true">切换服务器</button>
        </template>
      </div>

      <div v-if="store.account.busy" class="login-progress" role="status"><span class="spinner"></span>正在处理账号连接…</div>
      <div v-if="store.account.error" class="login-error" role="alert"><Icon name="alert"/><span>{{ store.account.error }}</span></div>

      <template v-if="mode === 'register'">
        <label class="login-label" for="account-invite">一次性邀请码</label>
        <input id="account-invite" v-model="inviteCode" class="input login-input" maxlength="256" spellcheck="false" :disabled="submitting || store.account.busy" placeholder="粘贴管理员发给你的邀请码" required>
      </template>

      <label class="login-label" for="account-username">账号</label>
      <input id="account-username" v-model="username" class="input login-input" autocomplete="username" maxlength="80" spellcheck="false" :disabled="submitting || store.account.busy" :placeholder="mode === 'register' ? '字母、数字、下划线或邮箱' : '输入账号'" required>

      <template v-if="mode === 'register'">
        <label class="login-label" for="account-display-name">显示名称</label>
        <input id="account-display-name" v-model="displayName" class="input login-input" maxlength="64" spellcheck="false" :disabled="submitting || store.account.busy" placeholder="例如：张三（留空则同账号名）">
      </template>

      <label class="login-label" for="account-password">密码</label>
      <div class="login-password"><input id="account-password" v-model="password" class="input login-input" :type="visible ? 'text' : 'password'" :autocomplete="mode === 'register' ? 'new-password' : 'current-password'" maxlength="1024" :disabled="submitting || store.account.busy" :placeholder="mode === 'register' ? '设置 8 位以上密码' : '输入密码'" required><button type="button" class="link-btn" :aria-label="visible ? '隐藏密码' : '显示密码'" @click="visible = !visible">{{ visible ? '隐藏' : '显示' }}</button></div>

      <template v-if="mode === 'register'">
        <label class="login-label" for="account-password-confirm">确认密码</label>
        <input id="account-password-confirm" v-model="confirmPassword" class="input login-input" :type="visible ? 'text' : 'password'" autocomplete="new-password" maxlength="1024" :disabled="submitting || store.account.busy" placeholder="再次输入密码" required>
      </template>

      <label class="login-remember"><input v-model="remember" type="checkbox" :disabled="submitting || store.account.busy">记住登录<span>仅在你信任的电脑上开启</span></label>
      <button type="submit" class="btn primary lg login-submit" :disabled="submitting || store.account.busy || !store.account.configured"><span v-if="submitting || store.account.busy" class="spinner"></span>{{ submitting ? (mode === 'register' ? '正在注册…' : '正在登录…') : (mode === 'register' ? '完成注册并登录' : '登录') }}</button>
      <p class="login-help">没有账号？请向管理员获取一次性邀请码。</p>
    </form>
  </div>
  <div class="login-foot" v-if="store.app.version">Cloud Studio v{{ store.app.version }}</div>
</section>`
  };

  // Accounts with dual studios (Orca + T3 Code) manage each channel explicitly.
  const dual = {
    context(item) { return store.contexts[item.id]; },
    status(item) { return store.contexts[item.id].local; },
    connected(item) { return dual.status(item)?.state === 'connected'; },
    localLabel(item) {
      const l = dual.status(item);
      if (!l) return '正在读取';
      if (l.blocked) return '暂不可用';
      if (!l.paired) return '尚未登记';
      return ({ connected: '已连接', connecting: '正在连接', reconnecting: '正在重连', stopped: '未连接', error: '连接失败' })[l.state] || '未连接';
    },
    webLabel(item) {
      const ctx = dual.context(item);
      if (ctx.wb.busy) return '正在连接';
      if (ctx.wb.error) return '连接未完成';
      if (ctx.runtime.phase === 'Opened') return '已打开';
      return ctx.runtime.phase === 'Connected' ? '已连接' : '尚未打开';
    },
    async perform(item, cmd, args = {}) {
      const busy = dual.context(item).busy;
      if (busy[cmd]) return null;
      busy[cmd] = true;
      try {
        const result = await B.call(cmd, { ...args, workbenchId: item.id });
        if (result?.warning) notify(result.warning, 'warn');
        else if (result?.message) notify(result.message, 'success');
        return result;
      } catch (error) { fail(error); return null; }
      finally { busy[cmd] = false; }
    },
    async connect(item) {
      if (dual.connected(item)) {
        if (!await confirmDialog({ title: '断开 ' + item.displayName + ' 本机工具？', confirm: '断开', danger: true,
          text: '停止该工作室的本机任务并收回授权。另一工作室保持原状态。设备登记和共享验证器保留。' })) return;
        await dual.perform(item, 'local.disconnect');
      } else await dual.perform(item, 'local.connect');
    },
    async reset(item) {
      if (await confirmDialog({ title: '结束 ' + item.displayName + ' 的授权？', confirm: '结束授权', text: '停止该工作室的本机任务和桌面操作，通道保持连接。另一工作室不受影响。' }))
        await dual.perform(item, 'local.resetControl');
    },
    async stop(item) {
      if (await confirmDialog({ title: '停止 ' + item.displayName + ' 的本机任务？', confirm: '停止任务', danger: true, text: '只停止这个工作室的本机任务，并关闭其桌面操作。已完成的文件修改不会撤销。' }))
        await dual.perform(item, 'local.stopTasks');
    },
    async mode(item, mode) {
      if (mode === dual.status(item)?.authMode) return;
      if (mode === 'off' && !await confirmDialog({ title: '为 ' + item.displayName + ' 关闭验证？', confirm: '启用免验证', danger: true, text: '这个工作室的 AI 将能直接使用本机工具。另一工作室的授权方式保持原样。' })) return;
      await dual.perform(item, 'local.authMode', { mode });
    },
    async folder(item) {
      const picked = await dual.perform(item, 'local.pickWorkspace');
      if (picked?.path) await dual.perform(item, 'local.setWorkspace', { path: picked.path });
    },
    async mobile(item) {
      const result = await dual.perform(item, 'mobile.generate');
      if (result) Object.assign(dual.context(item).mobile, { qr: result.qr || '', claimed: !!result.claimed, expiresAt: result.expiresAt || 0, total: Math.max(1, (result.expiresAt || 0) - Date.now()) });
    },
    sharedTotp() { return store.workbenchItems.some((item) => dual.status(item)?.totp); },
    bind() { const item = store.workbenchItems.find((w) => dual.status(w)?.paired); if (item) actions.bindAuthenticator(item.id); }
  };
  const dualShared = () => ({ ...shared(), dual, taskStatus, markHtml, mmss });
  const AUTH_MODES = [{ value: 'totp', title: '手机验证码' }, { value: 'hybrid', title: '本机放行＋验证码' }, { value: 'off', title: '免验证' }];
  const localDot = (l) => !l ? 'busy' : l.blocked ? 'warn' : l.state === 'connected' ? 'on' : (l.state === 'connecting' || l.state === 'reconnecting') ? 'busy' : l.state === 'error' ? 'err' : '';
  function authNow(l, connected) {
    if (!l) return { tone: 'gray', icon: 'shield', text: '正在读取' };
    if (l.control === 'authorized') return { tone: 'green', icon: 'shield', text: '已授权给 ' + (l.agent || 'AI 助手') };
    if (l.controlPaused) return { tone: 'amber', icon: 'lock', text: '授权已暂停' };
    if (!connected) return { tone: 'gray', icon: 'plug', text: '未连接，连接后 AI 才能请求授权' };
    const mode = authMode(l);
    if (mode === 'off') return { tone: 'amber', icon: 'shield', text: '免验证，等待 AI 使用' };
    if (mode === 'hybrid' && l.localAccessEnabled) return { tone: 'amber', icon: 'shield', text: '已放行，等待 AI 领取授权' };
    return { tone: 'amber', icon: 'key', text: l.totp ? '等待 AI 提供验证码' : '等待放行' };
  }

  const DualHomePage = {
    components: { Icon, ActivityList, ServerPanel },
    setup() {
      const webDot = (item) => { const ctx = dual.context(item); return ctx.wb.busy ? 'busy' : ctx.wb.error ? 'warn' : ['Connected', 'Opened'].includes(ctx.runtime.phase) ? 'on' : ''; };
      const live = (item) => ['Connected', 'Opened'].includes(dual.context(item).runtime.phase);
      const summary = computed(() => {
        const open = store.workbenchItems.filter(live), closed = store.workbenchItems.filter((item) => !live(item));
        const wb = !closed.length ? '工作室都已打开。' : !open.length ? '工作室都还没打开。'
          : open.map((i) => i.displayName).join('、') + ' 已打开，' + closed.map((i) => i.displayName).join('、') + ' 还没打开。';
        const v = model.server;
        const server = v.hasData && !v.stale ? (v.verdict.level === 'ok' ? '服务器资源充足。' : v.verdict.level === 'warn' ? '服务器负载偏高。' : '服务器资源紧张。') : '';
        return wb + server;
      });
      const merged = computed(() => store.workbenchItems.flatMap((item) => {
        const l = dual.status(item);
        if (!l || l.blocked) return [];
        return (l.activities || []).concat(l.recent || []).map((a) => ({ ...a, source: item.id, sourceName: item.displayName }));
      }).sort((a, b) => (b.status === 'running') - (a.status === 'running') || (b.at || b.startedAt || 0) - (a.at || a.startedAt || 0)));
      const taskCount = (item) => (dual.status(item)?.tasks || []).filter((t) => t.status === 'running').length;
      function openPage(item, page) { actions.chooseWorkbench(item.id, page); }
      return { ...dualShared(), webDot, live, summary, merged, taskCount, openPage, localDot, greeting, customName };
    },
    template: `<div class="page"><div class="page-inner dual-page">
  <div class="page-head"><div><h1 class="greeting"><span class="avatar-circle lg" aria-hidden="true"><img v-if="store.profile.avatar" :src="store.profile.avatar" alt=""><Icon v-else name="user"/></span>{{ greeting(store.now) }}{{ customName() ? '，' + customName() : '' }}</h1><p>{{ summary }}</p></div></div>
  <div class="wb-cards">
    <section v-for="item in store.workbenchItems" :key="item.id" class="wb-card" :class="[item.id, { current: store.selectedWorkbench === item.id }]" :aria-label="item.displayName">
      <div class="wb-card-head">
        <span class="mark lg" :class="item.id" v-html="markHtml(item.id)"></span>
        <div><h2>{{ item.displayName }}</h2><p>{{ item.id === 'orca' ? '会话、文件与手机配对' : '独立页面，保留自己的连接与会话' }}</p></div>
        <span class="chip"><span class="dot" :class="webDot(item)"></span>{{ dual.webLabel(item) }}</span>
      </div>
      <dl class="wb-facts">
        <dt>本机工具</dt>
        <dd><span class="dot" :class="localDot(dual.status(item))"></span><span class="text">{{ dual.localLabel(item) }}</span>
          <span v-if="dual.status(item)?.control === 'authorized'" class="tag green">已授权 {{ dual.status(item).agent || 'AI' }}</span></dd>
        <dt>默认目录</dt>
        <dd><span class="text path-text selectable" :title="dual.status(item)?.workspace"><bdi>{{ dual.status(item)?.workspace || '登记后设置' }}</bdi></span>
          <template v-if="dual.status(item)?.workspace">
            <button class="mini-btn" title="复制路径" aria-label="复制路径" @click="actions.copyText(dual.status(item).workspace, '已复制默认目录路径。')"><Icon name="copy"/></button>
            <button class="mini-btn" title="打开文件夹" aria-label="打开文件夹" @click="dual.perform(item, 'app.openFolder', { which: 'workspace' })"><Icon name="external"/></button>
          </template></dd>
        <dt>本机任务</dt>
        <dd><span class="text">{{ taskCount(item) ? taskCount(item) + ' 个正在运行' : '没有正在运行的任务' }}</span></dd>
      </dl>
      <div class="wb-card-actions">
        <button class="btn primary" @click="actions.chooseWorkbench(item.id)"><Icon name="workbench"/>{{ live(item) ? '进入' : '打开' }} {{ item.displayName }}</button>
        <span class="spacer"></span>
        <button class="btn ghost sm" @click="openPage(item, 'local')"><Icon name="laptop"/>本机工具</button>
        <button class="btn ghost sm" @click="openPage(item, 'mobile')"><Icon name="phone"/>手机连接</button>
      </div>
    </section>
  </div>
  <ServerPanel/>
  <section class="card" style="margin-top:16px">
    <div class="section-head"><h2 class="section-title">最近活动</h2><button class="link-btn" @click="actions.go('local')">查看本机工具</button></div>
    <ActivityList :items="merged" :limit="6"/>
  </section>
  <div class="shared-note"><Icon name="key"/><span><b>Orca 工作室与 T3 Code 共用一个手机验证器。</b>授权分别进行，同一组验证码只能用一次；断开其中一个，另一个保持原状。</span></div>
</div></div>`
  };

  const DualLocalPage = {
    components: { Icon },
    setup() {
      const names = reactive({ orca: store.app.machine || '这台电脑', t3: store.app.machine || '这台电脑' });
      const busy = (item) => !!dual.status(item)?.busy || Object.values(dual.context(item).busy).some(Boolean);
      const linked = (item) => ['connected', 'connecting', 'reconnecting'].includes(dual.status(item)?.state);
      const authView = (item) => authNow(dual.status(item), dual.connected(item));
      return { ...dualShared(), names, busy, linked, AUTH_MODES, authMode, authView, localDot };
    },
    template: `<div class="page"><div class="page-inner dual-page">
  <div class="page-head"><div><h1>本机工具</h1><p>各工作室分别连接、分别授权。默认目录是 AI 工作的起点，不限制已授权命令能访问的范围。</p></div></div>
  <div class="totp-strip">
    <Icon name="key"/>
    <div class="grow"><div class="title">共享手机验证器<span class="tag" :class="dual.sharedTotp() ? 'green' : 'gray'">{{ dual.sharedTotp() ? '已绑定' : '尚未绑定' }}</span></div>
      <p>Orca 工作室与 T3 Code 共用这一个验证器；授权分别生效，同一组验证码只能用一次。</p></div>
    <button v-if="!dual.sharedTotp()" class="btn sm" :disabled="!store.workbenchItems.some(w => dual.status(w)?.paired)" @click="dual.bind"><Icon name="key"/>绑定验证器</button>
  </div>
  <section v-for="item in store.workbenchItems" :key="item.id" class="module" :class="item.id" :aria-label="item.displayName + ' 本机工具'">
    <header class="module-head">
      <span class="mark" :class="item.id" v-html="markHtml(item.id)"></span>
      <div class="grow"><h2>{{ item.displayName }}</h2><span class="chip"><span class="dot" :class="localDot(dual.status(item))"></span>{{ dual.localLabel(item) }}</span></div>
      <button v-if="dual.status(item)?.paired && !dual.status(item)?.blocked" class="btn" :class="{ primary: !dual.connected(item) }"
        :aria-label="item.displayName + (dual.connected(item) ? '断开本机工具' : '连接本机工具')" :disabled="busy(item)" @click="dual.connect(item)">
        <span v-if="busy(item)" class="spinner"></span><Icon v-else :name="dual.connected(item) ? 'power' : 'plug'"/>{{ dual.connected(item) ? '断开本机工具' : '连接本机工具' }}</button>
    </header>
    <p v-if="dual.status(item)?.blocked" class="module-error" role="status">{{ dual.status(item).message }}</p>
    <div v-else-if="dual.status(item) && !dual.status(item).paired" class="module-register">
      <p>为 {{ item.displayName }} 登记这台电脑。已有的验证器绑定会继续使用。</p>
      <div class="field-row"><input class="input" v-model="names[item.id]" maxlength="80" :aria-label="item.displayName + '电脑名称'" placeholder="例如：书房台式机">
        <button class="btn primary" :disabled="dual.context(item).busy['local.register'] || !names[item.id].trim()" @click="dual.perform(item, 'local.register', { name: names[item.id] })">登记这台电脑</button></div>
    </div>
    <div v-else-if="dual.status(item)?.paired && !dual.status(item)?.blocked" class="module-body">
      <div class="module-col">
        <span class="module-label">授权方式</span>
        <div class="segmented full" role="radiogroup" :aria-label="item.displayName + '授权方式'">
          <button v-for="mode in AUTH_MODES" :key="mode.value" role="radio" :aria-checked="authMode(dual.status(item)) === mode.value" :class="{ on: authMode(dual.status(item)) === mode.value }"
            :disabled="busy(item)" @click="dual.mode(item, mode.value)">{{ mode.title }}</button>
        </div>
        <div class="auth-now" :class="authView(item).tone"><Icon :name="authView(item).icon"/>{{ authView(item).text }}</div>
        <div v-if="authMode(dual.status(item)) === 'hybrid'" class="module-row">
          <div><div class="label">本机快捷放行</div><div class="desc">只对 {{ item.displayName }} 生效；下一位请求的 AI 直接获准</div></div>
          <button class="switch" role="switch" :aria-label="item.displayName + '本机快捷放行'" :aria-checked="!!dual.status(item).localAccessEnabled" :class="{ on: dual.status(item).localAccessEnabled }"
            :disabled="!dual.connected(item)" @click="dual.perform(item, 'local.localAccess', { enabled: !dual.status(item).localAccessEnabled })"></button>
        </div>
        <div v-if="authMode(dual.status(item)) === 'off' && dual.status(item).controlPaused" class="module-row">
          <div><div class="label">免验证已暂停</div><div class="desc">恢复后，连接到 {{ item.displayName }} 的 AI 可以直接使用</div></div>
          <button class="btn sm soft" :disabled="!dual.connected(item)" @click="dual.perform(item, 'local.localAccess', { enabled: true })">恢复免验证</button>
        </div>
        <div class="module-row">
          <div><div class="label">允许桌面操作</div><div class="desc">{{ dual.status(item).desktopBusyChannel ? ('当前由' + (dual.status(item).desktopBusyChannel === 'orca' ? 'Orca 工作室' : 'T3 Code') + '占用桌面') : '屏幕、鼠标和键盘；同一时间只给一个工作室' }}</div></div>
          <button class="switch" role="switch" :aria-label="item.displayName + '允许桌面操作'" :aria-checked="!!dual.status(item).desktop" :class="{ on: dual.status(item).desktop }"
            :disabled="!dual.connected(item)" @click="dual.perform(item, 'local.desktop', { enabled: !dual.status(item).desktop })"></button>
        </div>
      </div>
      <div class="module-col">
        <div class="module-block">
          <span class="module-label">默认工作目录</span>
          <div class="path-box">
            <span class="path-text selectable" :title="dual.status(item).workspace"><bdi>{{ dual.status(item).workspace }}</bdi></span>
            <button class="btn ghost sm icon-only" title="复制路径" aria-label="复制路径" @click="actions.copyText(dual.status(item).workspace, '已复制默认目录路径。')"><Icon name="copy"/></button>
            <button class="btn ghost sm icon-only" title="打开文件夹" aria-label="打开文件夹" @click="dual.perform(item, 'app.openFolder', { which: 'workspace' })"><Icon name="external"/></button>
            <button class="btn sm" :disabled="linked(item)" :title="linked(item) ? '先断开本机工具，再更改目录' : '选择新的默认目录'" @click="dual.folder(item)">更改</button>
          </div>
        </div>
        <div class="module-block">
          <div class="tasks-head"><span class="module-label">本机任务</span>
            <button class="link-btn danger" :disabled="!dual.connected(item)" @click="dual.stop(item)">停止任务</button>
            <button class="link-btn" :disabled="!dual.connected(item)" @click="dual.reset(item)">结束授权</button></div>
          <ul v-if="(dual.status(item).tasks || []).length" class="task-list">
            <li v-for="task in dual.status(item).tasks" :key="task.id"><span class="task-name selectable">{{ task.program || task.kind }}</span>
              <span class="tag" :class="task.status === 'running' ? 'blue' : ['failed', 'error', 'timed_out'].includes(task.status) ? 'red' : 'gray'">{{ taskStatus(task.status) }}</span></li>
          </ul>
          <p v-else class="module-empty">暂无本机任务</p>
        </div>
      </div>
    </div>
    <p v-if="dual.status(item)?.error" class="module-error">{{ dual.status(item).error }}</p>
  </section>
</div></div>`
  };

  const DualMobilePage = {
    components: { Icon }, setup: dualShared,
    template: `<div class="page"><div class="page-inner dual-page">
  <div class="page-head"><div><h1>手机连接</h1><p>各工作台分别配对手机，生成新的连接不会替换已经配对的手机。</p></div></div>
  <div class="dual-mobile">
    <section v-for="item in store.workbenchItems" :key="item.id" class="mobile-card" :class="item.id">
      <header><span class="mark" :class="item.id" v-html="markHtml(item.id)"></span><div><h2>{{ item.displayName }}</h2><p>{{ item.id === 'orca' ? '使用官方 Orca Mobile' : '使用手机浏览器或官方 App' }}</p></div></header>
      <p class="module-description">{{ item.id === 'orca' ? '在 Orca Mobile 里点 Pair，扫描这个二维码。原来的手机连接仍然保留。' : '扫描后打开 T3 Code 官方配对页面；也可以先安装官方手机客户端。' }}</p>
      <div class="qr-frame" :class="{ empty: !dual.context(item).mobile.qr }">
        <img v-if="dual.context(item).mobile.qr" :src="dual.context(item).mobile.qr" :alt="item.displayName + '手机连接二维码'">
        <div v-else><Icon name="qr"/><p>生成后在这里显示二维码</p></div>
      </div>
      <div v-if="dual.context(item).mobile.qr" class="countdown">
        <div class="countdown-bar"><i :style="{ width: Math.max(0, Math.min(100, (dual.context(item).mobile.expiresAt - store.now) / (dual.context(item).mobile.total || 180000) * 100)) + '%' }"></i></div>
        <div class="countdown-text num">{{ mmss(Math.max(0, Math.round((dual.context(item).mobile.expiresAt - store.now) / 1000))) }} 后失效</div>
      </div>
      <div class="btn-row">
        <button class="btn primary" :aria-label="'生成' + item.displayName + '手机连接'" :disabled="dual.context(item).busy['mobile.generate']" @click="dual.mobile(item)">
          <span v-if="dual.context(item).busy['mobile.generate']" class="spinner"></span><Icon v-else name="qr"/>{{ dual.context(item).mobile.qr ? '重新生成' : '生成手机连接' }}</button>
        <button class="btn" :disabled="!dual.context(item).mobile.qr" @click="dual.perform(item, 'mobile.copy')"><Icon name="copy"/>复制连接</button>
      </div>
      <div v-if="item.kind === 't3'" class="mobile-downloads"><span>官方手机客户端</span>
        <button class="link-btn" @click="dual.perform(item, 'app.openT3Download', { platform: 'android' })">Android 下载</button>
        <button class="link-btn" @click="dual.perform(item, 'app.openT3Download', { platform: 'ios' })">iPhone / iPad 下载</button></div>
    </section>
  </div>
  <p class="dual-foot-note">手机连接码用来打开工作台；手机验证器的 6 位码用来授权本机工具，两者分别使用。</p>
</div></div>`
  };

  // Studios & Account Management Console: every instance is a room with the person
  // who signs in, its AI members, the computers connected to it, and managed lifecycle controls.
  const STUDIO_KINDS = new Set(['orca', 't3']);
  const MEMBER_GLYPHS = { claude: 'asterisk', codex: 'prompt', antigravity: 'orbit' };
  const InstanceInventoryPage = {
    components: { Icon },
    setup() {
      const inventory = store.inventory;
      const acct = computed(() => store.accounts);
      const data = computed(() => canViewInventory.value ? inventory.data : null);
      const names = computed(() => new Map((data.value?.instances || []).map(({ id, name }) => [id, name])));
      const instanceName = (id) => names.value.get(id) || id;
      const instanceRows = computed(() => {
        if (!data.value) return [];
        const agents = new Map(), channels = new Map();
        const add = (index, id, value) => {
          if (!index.has(id)) index.set(id, []);
          index.get(id).push(value);
        };
        for (const agent of data.value.agents) {
          for (const id of agent.instanceIds) add(agents, id, agent);
        }
        for (const device of data.value.devices) {
          for (const channel of device.connections) add(channels, channel.instanceId, { name: device.name, online: channel.online });
        }
        return data.value.instances.map((instance) => ({
          ...instance, agents: agents.get(instance.id) || [], channels: channels.get(instance.id) || []
        }));
      });
      const kindLabels = new Map([['orca', 'Orca'], ['t3', 'T3 Code']]);
      const isolationLabels = new Map([['shared', '主组共享登录'], ['isolated', '完全隔离']]);
      const providerLabels = new Map([['claude', 'Claude'], ['codex', 'Codex'], ['antigravity', 'Antigravity']]);
      const kindLabel = (value) => kindLabels.get(value) || value || '未标注类型';
      const isolationLabel = (value) => isolationLabels.get(value) || value || '未标注';
      const providerLabel = (value) => providerLabels.get(value) || value || '未标注提供方';
      const connectionLabel = (value) => value === true ? '在线' : value === false ? '离线' : '状态未知';
      const serviceStateBadge = (state) => ({
        active: ['运行中', 'green'], inactive: ['已停止', 'gray'], failed: ['服务异常', 'red'], activating: ['启动中', 'blue']
      })[state] || null;
      const updated = computed(() => {
        const time = data.value?.updatedAt;
        const date = time && new Date(time);
        return date && !isNaN(date.getTime()) ? date.toLocaleString('zh-CN', { hour12: false }) : '';
      });
      const empty = computed(() => data.value && !data.value.instances.length && !data.value.agents.length && !data.value.devices.length);
      const creation = computed(() => store.creation);
      const form = computed(() => creation.value.form?.open ? creation.value.form : null);
      const formatCreationBytes = (bytes) => (bytes / 1073741824).toLocaleString('zh-CN', { maximumFractionDigits: 1 }) + ' GiB';
      const creationFailure = (code) => ({
        host_preflight_failed: '服务器资源或运行模板未通过检查。',
        catalog_name_conflict: '同名工作室已存在。',
        instance_uid_exhausted: '服务器暂无可用的隔离账号。',
        t3_port_exhausted: '服务器暂无可用的 T3 Code 端口。',
        claude_settings_unverified: '未能验证新工作室的 AI 环境配置。'
      })[code] || '服务器未能完成创建，请提供任务编号给管理员。';

      const kinds = computed(() => new Map((data.value?.instances || []).map(({ id, kind }) => [id, kind])));
      const kindOf = (kind) => STUDIO_KINDS.has(kind) ? kind : 'other';
      const kindById = (id) => kindOf(kinds.value.get(id));
      const providerOf = (provider) => Object.hasOwn(MEMBER_GLYPHS, provider) ? provider : 'other';
      const glyph = (provider) => MEMBER_GLYPHS[providerOf(provider)] || 'bot';
      const onlineCount = (list) => list.filter((channel) => channel.online === true).length;
      const studioState = (row) => {
        if (row.managed && row.serviceState === 'inactive') return { key: 'idle', label: '已停止', detail: '服务已停止，可随时启动' };
        if (row.managed && row.serviceState === 'failed') return { key: 'unknown', label: '服务异常', detail: '可尝试重启此工作室' };
        const online = onlineCount(row.channels);
        if (online) return { key: 'live', label: '运行中', detail: online + ' 台电脑在线' };
        if (!row.channels.length) return { key: 'vacant', label: '未接入电脑', detail: '' };
        if (row.channels.every((channel) => typeof channel.online !== 'boolean')) return { key: 'unknown', label: '状态未知', detail: '' };
        return { key: 'idle', label: '待命', detail: '接入的电脑目前都离线' };
      };
      const live = computed(() => new Set(instanceRows.value.filter((row) => onlineCount(row.channels)).map((row) => row.id)));
      const deskState = (online) => online === true ? 'on' : online === false ? 'off' : 'unknown';
      const isLocal = (name) => !!(store.local?.paired && store.local.deviceName && name === store.local.deviceName);
      const owner = (row) => {
        if (row.isolation === 'shared') return { you: true, name: profileName(), role: '主账号', avatar: store.profile.avatar, title: '你 · 主组共享登录' };
        const job = canCreateIsolated.value ? store.creation.jobs.find((item) => item.state === 'succeeded' && (item.instanceId === row.id || item.username === row.id)) : null;
        return { you: false, name: '独立登录', role: job ? job.username : '独立账号', avatar: '', title: job ? '登录账号 ' + job.username : '这间工作室使用独立的工作室登录' };
      };
      const agentTitle = (agent, here) => {
        const others = agent.instanceIds.filter((id) => id !== here).map(instanceName);
        return agent.name + ' · ' + providerLabel(agent.provider) + ' 账号' + (others.length ? ' · 也在 ' + others.join('、') : '');
      };
      const activeJobs = computed(() => canCreateIsolated.value ? store.creation.jobs.filter(jobActive) : []);
      const finishedJobs = computed(() => canCreateIsolated.value ? store.creation.jobs.filter((job) => !jobActive(job)) : []);
      const stage = (job) => creationStates[job.state]?.[2] ?? 0;
      const buildSteps = ['提交', '排队', '搭建', '完工'];
      const planSteps = ['模板与命名', '检查', '设定密码', '提交'];
      const planStep = computed(() => {
        const current = form.value;
        if (!current) return 0;
        if (current.requestId) return 4;
        if (!current.preview) return 1;
        return allCreationChecksPass(current.preview) ? 3 : 2;
      });
      const zones = computed(() => {
        const groups = new Map();
        for (const row of instanceRows.value) {
          const key = row.isolation === 'shared' || row.isolation === 'isolated' ? row.isolation : 'other';
          if (!groups.has(key)) groups.set(key, []);
          groups.get(key).push(row);
        }
        const crew = (rows) => {
          const ids = new Set(rows.map((row) => row.id));
          return (data.value?.agents || []).filter((agent) => agent.instanceIds.filter((id) => ids.has(id)).length > 1);
        };
        const list = [];
        if (groups.has('shared')) list.push({ key: 'shared', icon: 'link', title: '共用工作室', note: '共用主组登录和 AI 成员，在这些工作室之间切换无需重新登录。', rows: groups.get('shared') });
        if (groups.has('isolated') || canCreateIsolated.value) list.push({ key: 'isolated', icon: 'lock', title: '隔离工作室', note: '每间都有独立的数据卷、登录账号、AI 账号与生命周期控制。', rows: groups.get('isolated') || [] });
        if (groups.has('other')) list.push({ key: 'other', icon: 'studio', title: '其他工作室', note: '服务器为这些工作室标注了其他隔离方式。', rows: groups.get('other') });
        return list.map((zone) => ({ ...zone, crew: zone.key === 'shared' ? crew(zone.rows) : [] }));
      });
      const stats = computed(() => {
        const rows = instanceRows.value, agents = data.value?.agents || [], devices = data.value?.devices || [];
        return {
          studios: rows.length, shared: rows.filter((row) => row.isolation === 'shared').length,
          isolated: rows.filter((row) => row.isolation === 'isolated').length, live: live.value.size,
          agents: agents.length, sharedAgents: agents.filter((agent) => agent.instanceIds.length > 1).length,
          devices: devices.length, devicesOnline: devices.filter((device) => onlineCount(device.connections)).length
        };
      });
      const facade = computed(() => {
        const rows = instanceRows.value.slice(0, 12);
        return {
          cols: Math.min(4, Math.max(2, Math.ceil(Math.sqrt(rows.length)))),
          windows: rows.map((row, index) => ({ id: row.id, lit: live.value.has(row.id), title: row.name + ' · ' + studioState(row).label, delay: (index * 1.7 % 5).toFixed(1) + 's' }))
        };
      });
      const crewTitle = (agents) => agents.map((agent) => agent.name).join('、') + ' 在这些工作室之间共用';
      const startCreation = () => { inventory.view = 'instances'; openCreationForm(); };
      const lifecycleBusy = (id) => ['start', 'stop', 'restart', 'destroy'].some((a) => !!store.creation.lifecycleBusy[id + ':' + a]);

      // ---- Account management forms & actions
      const newAcc = reactive({ username: '', displayName: '', password: '', instanceId: '', role: 'member', busy: false });
      const newInv = reactive({ instanceId: '', role: 'member', ttlHours: 24, note: '', busy: false });
      const accountInstances = computed(() => {
        if (store.accounts.instances.length) return store.accounts.instances;
        return (data.value?.instances || []).map((i) => ({ id: i.id, kind: i.kind, displayName: i.name }));
      });
      watch(accountInstances, (list) => {
        if (list.length) {
          if (!newAcc.instanceId) newAcc.instanceId = list[0].id;
          if (!newInv.instanceId) newInv.instanceId = list[0].id;
        }
      }, { immediate: true });
      function switchView(view) {
        inventory.view = view;
        if (view === 'accounts' && canManageAccounts.value) refreshAccounts();
      }
      function genAccPassword() { try { newAcc.password = randomHex(10); } catch { } }
      async function createAccountSubmit() {
        if (newAcc.busy || !newAcc.username.trim() || !newAcc.password) return;
        newAcc.busy = true;
        try {
          await B.call('accounts.create', {
            username: newAcc.username.trim(),
            displayName: (newAcc.displayName || newAcc.username).trim(),
            password: newAcc.password,
            instanceId: newAcc.instanceId,
            role: newAcc.role
          });
          notify('已创建账号「' + newAcc.username.trim() + '」。', 'success', 3500);
          newAcc.username = ''; newAcc.displayName = ''; newAcc.password = '';
          await refreshAccounts();
        } catch (error) { fail(error); }
        finally { newAcc.busy = false; }
      }
      async function createInviteSubmit() {
        if (newInv.busy || !newInv.instanceId) return;
        newInv.busy = true;
        try {
          const reply = await B.call('accounts.createInvite', {
            instanceId: newInv.instanceId,
            role: newInv.role,
            ttlHours: Math.max(1, Math.min(720, parseInt(newInv.ttlHours, 10) || 24)),
            note: newInv.note.trim()
          });
          if (reply && reply.inviteCode) {
            store.accounts.lastSecret = { kind: 'invite', title: '一次性邀请码已生成（仅显示这一次）', value: reply.inviteCode, detail: '目标工作室：' + newInv.instanceId + ' · 角色：' + (newInv.role === 'admin' ? '管理员' : '成员') };
          }
          newInv.note = '';
          notify('已生成一次性邀请码。', 'success', 3200);
          await refreshAccounts();
        } catch (error) { fail(error); }
        finally { newInv.busy = false; }
      }
      async function toggleAccEnabled(row) {
        const next = !row.enabled;
        if (!next && !await confirmDialog({ title: '停用账号「' + row.username + '」？', confirm: '停用', danger: true, text: '停用后该账号将无法登录，现有会话也会被吊销。' })) return;
        store.accounts.busy[row.accountId] = true;
        try {
          await B.call('accounts.update', { accountId: row.accountId, enabled: next });
          notify(next ? '已启用账号。' : '已停用账号。', 'success', 3000);
          await refreshAccounts();
        } catch (error) { fail(error); }
        finally { store.accounts.busy[row.accountId] = false; }
      }
      async function toggleAccRole(row) {
        const next = row.role === 'admin' ? 'member' : 'admin';
        if (!await confirmDialog({ title: '调整「' + row.username + '」角色为' + (next === 'admin' ? '管理员' : '普通成员') + '？', confirm: '确认调整',
          text: next === 'admin' ? '管理员可以管理全部账号、邀请码并创建/启停隔离工作室。' : '降级为普通成员后，将不再拥有账号管理与实例创建权限。' })) return;
        store.accounts.busy[row.accountId] = true;
        try {
          await B.call('accounts.update', { accountId: row.accountId, role: next });
          notify('已更新账号角色。', 'success', 3000);
          await refreshAccounts();
        } catch (error) { fail(error); }
        finally { store.accounts.busy[row.accountId] = false; }
      }
      async function resetAccPassword(row) {
        if (!await confirmDialog({ title: '重置「' + row.username + '」密码？', confirm: '生成新密码', danger: true, text: '将生成新的随机密码并强制该账号所有设备重新登录。' })) return;
        store.accounts.busy[row.accountId] = true;
        try {
          const reply = await B.call('accounts.resetPassword', { accountId: row.accountId, generate: true });
          if (reply && reply.generatedPassword) {
            store.accounts.lastSecret = { kind: 'password', title: '账号「' + row.username + '」的新密码（仅显示这一次）', value: reply.generatedPassword, detail: '请妥善发给协作者并建议其登录后在“设置”中修改密码。' };
          }
          notify('已重置密码并吊销旧会话。', 'success', 3600);
          await refreshAccounts();
        } catch (error) { fail(error); }
        finally { store.accounts.busy[row.accountId] = false; }
      }
      async function revokeAccSessions(row) {
        if (!await confirmDialog({ title: '强制下线「' + row.username + '」？', confirm: '强制下线', danger: true, text: '吊销该账号的所有已记住会话，需重新输入密码登录。' })) return;
        store.accounts.busy[row.accountId] = true;
        try {
          const reply = await B.call('accounts.revokeSessions', { accountId: row.accountId });
          notify('已下线 ' + ((reply && reply.revokedSessions) || 0) + ' 个会话。', 'success', 3000);
          await refreshAccounts();
        } catch (error) { fail(error); }
        finally { store.accounts.busy[row.accountId] = false; }
      }
      async function deleteAcc(row) {
        if (!await confirmDialog({ title: '删除账号「' + row.username + '」？', confirm: '永久删除', danger: true, text: '删除后该账号无法恢复且所有会话立即失效。' })) return;
        store.accounts.busy[row.accountId] = true;
        try {
          await B.call('accounts.delete', { accountId: row.accountId });
          notify('已删除账号。', 'success', 3000);
          await refreshAccounts();
        } catch (error) { fail(error); }
        finally { store.accounts.busy[row.accountId] = false; }
      }
      async function revokeInv(inv) {
        store.accounts.busy[inv.inviteId] = true;
        try {
          await B.call('accounts.revokeInvite', { inviteId: inv.inviteId });
          notify('已撤销邀请码。', 'success', 2800);
          await refreshAccounts();
        } catch (error) { fail(error); }
        finally { store.accounts.busy[inv.inviteId] = false; }
      }
      const inviteStatusLabel = (st) => ({ active: ['可用', 'green'], redeemed: ['已使用', 'blue'], revoked: ['已撤销', 'gray'], expired: ['已过期', 'amber'] })[st] || [st, 'gray'];
      const fmtTime = (ms) => { if (!ms) return '—'; const d = new Date(ms); return isNaN(d.getTime()) ? '—' : d.toLocaleString('zh-CN', { hour12: false }); };

      onMounted(() => {
        refreshInventory();
        if (canManageAccounts.value && inventory.view === 'accounts') refreshAccounts();
      });
      return { inventory, acct, canViewInventory, canManageAccounts, data, empty, updated, names, instanceName, instanceRows, kindLabel, isolationLabel, providerLabel, connectionLabel, serviceStateBadge, refreshInventory, refreshAccounts,
        canCreateIsolated, creation, form, formatCreationBytes, creationFailure, creationStates, creationChecks, allCreationChecksPass, openCreationForm,
        hideCreationForm, discardCreationForm, editCreationName, previewCreation, generateCreationPassword, copyCreationPassword, submitCreation, refreshCreationJobs, runLifecycleAction, lifecycleBusy, jobActive, actions,
        markHtml, kindOf, kindById, providerOf, glyph, onlineCount, studioState, live, deskState, isLocal, owner, agentTitle, activeJobs, finishedJobs,
        stage, buildSteps, planSteps, planStep, zones, stats, facade, crewTitle, startCreation,
        switchView, newAcc, newInv, accountInstances, genAccPassword, createAccountSubmit, createInviteSubmit, toggleAccEnabled, toggleAccRole, resetAccPassword, revokeAccSessions, deleteAcc, revokeInv, inviteStatusLabel, fmtTime, store };
    },
    template: `
<div class="page inventory-page studio-page" v-if="canViewInventory">
  <div class="page-inner">
    <div class="page-head studio-head">
      <div>
        <h1>管理中心 <span v-if="data && !canCreateIsolated && !canManageAccounts" class="tag gray">只读</span></h1>
        <p class="studio-lead">统一查看云端工作室、AI 成员、接入电脑，以及一键创建隔离工作室与团队账号管理。</p>
        <p class="inventory-status" role="status">
          <template v-if="inventory.loading">正在读取工作室清单…</template>
          <template v-else-if="updated"><Icon name="clock"/>清单更新于 {{ updated }}</template>
          <template v-else-if="data">未提供更新时间</template>
        </p>
      </div>
      <div class="creation-actions">
        <button class="btn" type="button" :aria-disabled="inventory.loading || acct.loading" @click="inventory.view === 'accounts' ? refreshAccounts() : refreshInventory()">
          <span v-if="inventory.loading || acct.loading" class="spinner" aria-hidden="true"></span><Icon v-else name="refresh"/>{{ inventory.view === 'accounts' ? '刷新账号' : '刷新清单' }}
        </button>
        <button v-if="canCreateIsolated && !form" class="btn primary" type="button" @click="startCreation">
          <Icon name="plus"/>{{ creation.form?.requestId ? '继续查看提交' : '新建隔离工作室' }}
        </button>
      </div>
    </div>

    <div v-if="inventory.error && inventory.view !== 'accounts'" class="inventory-error" role="alert">
      <span class="inventory-error-icon" aria-hidden="true"><Icon name="alert"/></span>
      <div><strong>读取工作室清单失败</strong><span>{{ inventory.error }}</span></div>
    </div>
    <div v-else-if="!data && inventory.loading && inventory.view !== 'accounts'" class="studio-skeleton" aria-hidden="true">
      <div class="sk sk-lobby"></div>
      <div class="studio-grid"><div v-for="n in 3" :key="n" class="sk sk-card"></div></div>
    </div>
    <template v-else-if="data || inventory.view === 'accounts'">
      <section v-if="data && !empty" class="studio-lobby" aria-label="工作室概况">
        <div class="lobby-stat"><span class="lobby-label">工作室</span><b>{{ stats.studios }}</b><small>共用 {{ stats.shared }} · 隔离 {{ stats.isolated }}</small></div>
        <div class="lobby-stat"><span class="lobby-label"><i class="live-dot" :class="{ on: stats.live }" aria-hidden="true"></i>运行中</span><b>{{ stats.live }}</b><small>有电脑在线的工作室</small></div>
        <div class="lobby-stat"><span class="lobby-label">AI 成员</span><b>{{ stats.agents }}</b><small>{{ stats.sharedAgents ? stats.sharedAgents + ' 位跨工作室共用' : '各自独立' }}</small></div>
        <div class="lobby-stat"><span class="lobby-label">电脑</span><b>{{ stats.devicesOnline }}<i> / {{ stats.devices }}</i></b><small>在线 / 已登记</small></div>
        <div class="facade" :style="{ '--cols': facade.cols }" aria-hidden="true">
          <i v-for="win in facade.windows" :key="win.id" :class="{ lit: win.lit }" :style="{ '--d': win.delay }" :title="win.title"></i>
        </div>
      </section>
      <div class="studio-toolbar">
        <div class="segmented inventory-switch" role="group" aria-label="查看方式">
          <button type="button" :class="{ on: inventory.view === 'instances' }" :aria-pressed="inventory.view === 'instances'" @click="switchView('instances')">工作室 · {{ data ? data.instances.length : 0 }}</button>
          <button type="button" :class="{ on: inventory.view === 'agents' }" :aria-pressed="inventory.view === 'agents'" @click="switchView('agents')">AI 成员 · {{ data ? data.agents.length : 0 }}</button>
          <button type="button" :class="{ on: inventory.view === 'devices' }" :aria-pressed="inventory.view === 'devices'" @click="switchView('devices')">电脑 · {{ data ? data.devices.length : 0 }}</button>
          <button v-if="canManageAccounts" type="button" :class="{ on: inventory.view === 'accounts' }" :aria-pressed="inventory.view === 'accounts'" @click="switchView('accounts')">账号管理{{ acct.loaded ? ' · ' + acct.accounts.length : '' }}</button>
        </div>
        <p class="inventory-note">{{ inventory.view === 'accounts' ? '管理动态 SQLite 账号、角色、一次性邀请码与强制下线。' : '同一 AI 成员出现在多间工作室时共用登录。在线状态以清单更新时间为准。' }}</p>
      </div>

      <template v-if="inventory.view === 'accounts' && canManageAccounts">
        <div class="acct-shell">
          <div v-if="acct.lastSecret" class="acct-secret-banner" role="status">
            <div class="grow">
              <strong>{{ acct.lastSecret.title }}</strong>
              <div class="acct-secret-detail">{{ acct.lastSecret.detail }}</div>
              <code class="acct-secret-value selectable">{{ acct.lastSecret.value }}</code>
            </div>
            <div class="btn-row">
              <button class="btn primary sm" type="button" @click="actions.copyText(acct.lastSecret.value, '已复制到剪贴板。')"><Icon name="copy"/>复制</button>
              <button class="btn ghost sm" type="button" @click="acct.lastSecret = null">关闭</button>
            </div>
          </div>

          <div v-if="acct.error" class="inventory-error" role="alert"><span class="inventory-error-icon"><Icon name="alert"/></span><div><strong>账号管理加载失败</strong><span>{{ acct.error }}</span></div></div>

          <section class="card">
            <div class="section-head"><h2 class="section-title"><Icon name="users"/> 账号列表（{{ acct.accounts.length }}）</h2><span class="hint">受保护的主管理员账号不允许停用或删除</span></div>
            <div class="acct-table-wrap">
              <table class="table acct-table" v-if="acct.accounts.length">
                <thead><tr><th>账号</th><th>显示名称</th><th>角色</th><th>绑定工作室</th><th>状态</th><th>活跃会话</th><th>最近登录</th><th>操作</th></tr></thead>
                <tbody>
                  <tr v-for="row in acct.accounts" :key="row.accountId">
                    <td><strong class="selectable">{{ row.username }}</strong><span v-if="row.protected" class="tag gray" style="margin-left:6px">受保护</span></td>
                    <td>{{ row.displayName }}</td>
                    <td><span class="tag" :class="row.role === 'admin' ? 'blue' : 'gray'">{{ row.role === 'admin' ? '管理员' : '成员' }}</span></td>
                    <td><code>{{ row.instanceId }}</code></td>
                    <td><span class="tag" :class="row.enabled ? 'green' : 'red'">{{ row.enabled ? '已启用' : '已停用' }}</span></td>
                    <td class="num">{{ row.activeSessions }}</td>
                    <td class="num faint">{{ fmtTime(row.lastLoginAt) }}</td>
                    <td class="acct-actions">
                      <button class="btn sm" type="button" :disabled="acct.busy[row.accountId] || row.protected" @click="toggleAccEnabled(row)">{{ row.enabled ? '停用' : '启用' }}</button>
                      <button class="btn sm" type="button" :disabled="acct.busy[row.accountId] || row.protected" @click="toggleAccRole(row)">{{ row.role === 'admin' ? '降为成员' : '设为管理' }}</button>
                      <button class="btn sm" type="button" :disabled="acct.busy[row.accountId]" @click="resetAccPassword(row)">重置密码</button>
                      <button class="btn sm" type="button" :disabled="acct.busy[row.accountId] || !row.activeSessions" @click="revokeAccSessions(row)">下线</button>
                      <button class="btn sm danger" type="button" :disabled="acct.busy[row.accountId] || row.protected" @click="deleteAcc(row)">删除</button>
                    </td>
                  </tr>
                </tbody>
              </table>
              <div v-else class="empty"><Icon name="users"/>{{ acct.loading ? '正在读取账号…' : '暂无动态账号。' }}</div>
            </div>
          </section>

          <div class="acct-grid">
            <section class="card">
              <div class="section-head"><h2 class="section-title">直接创建账号</h2></div>
              <form class="acct-form" autocomplete="off" @submit.prevent="createAccountSubmit">
                <div class="field"><label>用户名</label><input v-model="newAcc.username" class="input" maxlength="80" placeholder="例如：alice" required></div>
                <div class="field"><label>显示名称</label><input v-model="newAcc.displayName" class="input" maxlength="64" placeholder="例如：协作者 Alice"></div>
                <div class="field"><label>初始密码（8~128 位）</label>
                  <div class="field-row"><input v-model="newAcc.password" class="input" maxlength="128" placeholder="输入或生成初始密码" required><button type="button" class="btn sm" @click="genAccPassword">随机生成</button></div>
                </div>
                <div class="acct-row-2">
                  <div class="field"><label>绑定工作室</label>
                    <select v-model="newAcc.instanceId" class="input"><option v-for="inst in accountInstances" :key="inst.id" :value="inst.id">{{ inst.displayName }} ({{ inst.id }})</option></select>
                  </div>
                  <div class="field"><label>角色</label>
                    <select v-model="newAcc.role" class="input"><option value="member">成员 (member)</option><option value="admin">管理员 (admin)</option></select>
                  </div>
                </div>
                <button class="btn primary" type="submit" :disabled="newAcc.busy || !newAcc.username.trim() || !newAcc.password || !newAcc.instanceId">
                  <span v-if="newAcc.busy" class="spinner"></span><Icon v-else name="plus"/>创建账号
                </button>
              </form>
            </section>

            <section class="card">
              <div class="section-head"><h2 class="section-title"><Icon name="ticket"/> 生成一次性邀请码</h2></div>
              <form class="acct-form" autocomplete="off" @submit.prevent="createInviteSubmit">
                <div class="acct-row-2">
                  <div class="field"><label>目标工作室</label>
                    <select v-model="newInv.instanceId" class="input"><option v-for="inst in accountInstances" :key="inst.id" :value="inst.id">{{ inst.displayName }} ({{ inst.id }})</option></select>
                  </div>
                  <div class="field"><label>角色</label>
                    <select v-model="newInv.role" class="input"><option value="member">成员 (member)</option><option value="admin">管理员 (admin)</option></select>
                  </div>
                </div>
                <div class="acct-row-2">
                  <div class="field"><label>有效期（小时，1~720）</label><input v-model.number="newInv.ttlHours" type="number" min="1" max="720" class="input"></div>
                  <div class="field"><label>备注（可选）</label><input v-model="newInv.note" class="input" maxlength="64" placeholder="例如：给新合作者"></div>
                </div>
                <button class="btn primary" type="submit" :disabled="newInv.busy || !newInv.instanceId">
                  <span v-if="newInv.busy" class="spinner"></span><Icon v-else name="ticket"/>生成邀请码
                </button>
              </form>
              <div class="divider"></div>
              <h3 class="acct-subhead">邀请码记录（{{ acct.invites.length }}）</h3>
              <ul v-if="acct.invites.length" class="acct-invite-list">
                <li v-for="inv in acct.invites" :key="inv.inviteId">
                  <div class="grow">
                    <div><code>{{ inv.inviteId }}</code> <span class="tag" :class="inviteStatusLabel(inv.status)[1]">{{ inviteStatusLabel(inv.status)[0] }}</span> <span class="tag gray">{{ inv.role === 'admin' ? '管理员' : '成员' }}</span></div>
                    <div class="faint" style="font-size:12px">工作室 {{ inv.instanceId }}<template v-if="inv.note"> · {{ inv.note }}</template> · 截止 {{ fmtTime(inv.expiresAt) }}</div>
                  </div>
                  <button v-if="inv.status === 'active'" class="btn sm danger" type="button" :disabled="acct.busy[inv.inviteId]" @click="revokeInv(inv)">撤销</button>
                </li>
              </ul>
              <p v-else class="faint" style="font-size:12.5px;margin:6px 0 0">暂无邀请码记录。</p>
            </section>
          </div>

          <section v-if="acct.audit.length" class="card">
            <div class="section-head"><h2 class="section-title">最近账号操作审计</h2></div>
            <ul class="acct-audit">
              <li v-for="(entry, idx) in acct.audit" :key="idx">
                <span class="num faint">{{ fmtTime(entry.at) }}</span>
                <b>{{ entry.actor }}</b>
                <code>{{ entry.action }}</code>
                <span>{{ entry.target }}</span>
                <span class="faint">{{ entry.detail }}</span>
              </li>
            </ul>
          </section>
        </div>
      </template>

      <template v-else-if="empty || inventory.view === 'instances'">
        <div v-if="empty && !canCreateIsolated" class="inventory-empty">
          <span class="empty-plot" aria-hidden="true"><Icon name="studio"/></span>
          <strong>还没有工作室</strong>
          <span>暂无实例、智能体账号或电脑通道记录。可稍后刷新清单。</span>
        </div>
        <section v-for="zone in zones" :key="zone.key" class="studio-zone" :class="zone.key" :aria-labelledby="'zone-' + zone.key">
          <header class="zone-head">
            <span class="zone-icon" aria-hidden="true"><Icon :name="zone.icon"/></span>
            <div class="zone-title">
              <h2 :id="'zone-' + zone.key">{{ zone.title }}<span class="zone-count">{{ zone.rows.length }} 间</span></h2>
              <p>{{ zone.note }}</p>
            </div>
            <div v-if="zone.crew.length" class="zone-crew" :title="crewTitle(zone.crew)">
              <span class="crew-stack" aria-hidden="true"><span v-for="agent in zone.crew" :key="agent.id" class="m-avatar ai" :class="providerOf(agent.provider)"><Icon :name="glyph(agent.provider)"/></span></span>
              {{ zone.crew.length }} 位 AI 成员共用
            </div>
          </header>
          <div class="studio-grid">
            <template v-if="zone.key === 'isolated'">
              <section v-if="form" class="blueprint" aria-labelledby="creation-title">
                <header class="bp-head">
                  <span class="bp-icon" aria-hidden="true"><Icon name="crane"/></span>
                  <div class="bp-heading"><h3 id="creation-title">新建隔离工作室</h3><p>选择 Orca 或 T3 Code 模板，一键准备独立存储卷、独立账号与隔离运行环境。</p></div>
                  <button class="btn ghost sm icon-only" type="button" title="关闭" aria-label="关闭" @click="hideCreationForm"><Icon name="close"/></button>
                </header>
                <ol class="bp-steps" aria-label="创建步骤">
                  <li v-for="(step, index) in planSteps" :key="step" :class="{ done: planStep > index + 1, now: planStep === index + 1 }" :aria-current="planStep === index + 1 ? 'step' : null">
                    <i aria-hidden="true"><Icon v-if="planStep > index + 1" name="check"/><template v-else>{{ index + 1 }}</template></i>{{ step }}
                  </li>
                </ol>
                <form autocomplete="off" @submit.prevent="!form.preview && previewCreation()">
                  <template v-if="!form.preview">
                    <div class="field bp-kind-row">
                      <label>工作室引擎模板</label>
                      <div class="segmented" role="radiogroup" aria-label="工作室模板">
                        <button type="button" role="radio" :aria-checked="form.kind !== 't3'" :class="{ on: form.kind !== 't3' }" :disabled="!!form.busy" @click="form.kind = 'orca'">Orca 工作室</button>
                        <button type="button" role="radio" :aria-checked="form.kind === 't3'" :class="{ on: form.kind === 't3' }" :disabled="!!form.busy" @click="form.kind = 't3'">T3 Code 工作室</button>
                      </div>
                    </div>
                    <div class="field bp-name">
                      <label for="creation-name">工作室名称</label>
                      <div class="field-row">
                        <input id="creation-name" v-model="form.name" class="input" maxlength="128" placeholder="例如：前端协作室" :disabled="!!form.busy" />
                        <button class="btn primary" type="submit" :disabled="!!form.busy"><span v-if="form.busy" class="spinner" aria-hidden="true"></span>{{ form.busy ? '正在检查…' : '预览配置' }}</button>
                      </div>
                      <p class="bp-hint">名称会写在门牌上。预览只检查服务器资源和运行模板，不会立即创建。</p>
                    </div>
                  </template>
                  <template v-else>
                    <div class="bp-plan">
                      <div class="bp-sheet">
                        <div class="bp-title"><span class="mark sm" :class="form.preview.kind === 't3' ? 't3' : 'orca'" v-html="markHtml(form.preview.kind === 't3' ? 't3' : 'orca')"></span><div><h4>{{ form.preview.name }}</h4><p>隔离 {{ form.preview.kind === 't3' ? 'T3 Code' : 'Orca' }} · 初始登记电脑为 0 台</p></div></div>
                        <dl class="bp-specs">
                          <div><dt>独立存储卷</dt><dd>{{ formatCreationBytes(form.preview.volumeBytes) }}</dd></div>
                          <div><dt>内存上限</dt><dd>{{ formatCreationBytes(form.preview.memoryLimitBytes) }}</dd></div>
                          <div><dt>服务器可用磁盘</dt><dd>{{ formatCreationBytes(form.preview.diskFreeBytes) }}</dd></div>
                          <div><dt>服务器可用内存</dt><dd>{{ formatCreationBytes(form.preview.memoryAvailableBytes) }}</dd></div>
                        </dl>
                        <p class="bp-hint">数据卷、反向代理与登录账号完全独立，支持随时启动、停止、重启或销毁。</p>
                      </div>
                      <ul class="bp-checks" aria-label="创建前检查">
                        <li v-for="[key, label] in creationChecks" :key="key" :class="form.preview.existingTemplateChecks[key] ? 'pass' : 'fail'">
                          <i aria-hidden="true"><Icon :name="form.preview.existingTemplateChecks[key] ? 'check' : 'x'"/></i><span>{{ label }}</span><em>{{ form.preview.existingTemplateChecks[key] ? '通过' : '未通过' }}</em>
                        </li>
                      </ul>
                    </div>
                    <div v-if="allCreationChecksPass(form.preview)" class="field bp-key">
                      <label for="creation-password">新工作室登录密码</label>
                      <div class="field-row">
                        <input id="creation-password" v-model="form.password" class="input" :type="form.showPassword ? 'text' : 'password'" maxlength="256" autocomplete="new-password" spellcheck="false" autocapitalize="off" :placeholder="form.requestId ? '输入首次提交使用的密码' : '12 至 128 个可显示字符'" :disabled="!!form.busy" :readonly="form.passwordLocked" aria-describedby="creation-password-hint" />
                        <button v-if="!form.requestId" class="btn" type="button" :disabled="!!form.busy" @click="generateCreationPassword">生成密码</button>
                        <button class="btn" type="button" :disabled="!form.password" @click="copyCreationPassword"><Icon name="copy"/>复制密码</button>
                        <button class="btn ghost" type="button" :disabled="!form.password" @click="form.showPassword = !form.showPassword">{{ form.showPassword ? '隐藏' : '显示' }}</button>
                      </div>
                      <p id="creation-password-hint" class="bp-hint">请在提交前记好密码。离开页面或提交获确认后，客户端会清除输入内容。</p>
                    </div>
                    <p v-else class="creation-form-message" role="status">服务器尚未通过全部检查，暂不能创建。</p>
                    <div class="bp-foot">
                      <button v-if="!form.requestId" class="btn" type="button" :disabled="!!form.busy" @click="editCreationName">返回修改</button>
                      <button v-else class="btn" type="button" :disabled="!!form.busy || creation.loading" @click="refreshCreationJobs()">刷新进度</button>
                      <button v-if="form.requestId" class="link-btn" type="button" :disabled="!!form.busy" title="已提交的任务仍可在进度中查看" @click="discardCreationForm">结束本机重试</button>
                      <span class="bp-grow"></span>
                      <button v-if="allCreationChecksPass(form.preview)" class="btn primary" type="button" :disabled="!!form.busy || !form.password" @click="submitCreation">
                        <span v-if="form.busy === 'create'" class="spinner" aria-hidden="true"></span>{{ form.busy === 'create' ? '正在提交…' : form.requestId ? '重试同一请求' : '确认创建' }}
                      </button>
                      <button v-else class="btn" type="button" :disabled="!!form.busy" @click="previewCreation">重新检查</button>
                    </div>
                  </template>
                  <p v-if="form.error" class="creation-form-message creation-form-error" role="alert">{{ form.error }}</p>
                </form>
              </section>
              <article v-for="job in activeJobs" :key="job.operationId" class="studio building" :aria-label="job.name + '：' + creationStates[job.state][0]">
                <span class="building-band" aria-hidden="true"></span>
                <header class="studio-door">
                  <span class="door-mark"><span class="mark build-mark"><Icon name="crane"/></span></span>
                  <div class="door-text"><h3 :title="job.name">{{ job.name }}</h3><p>{{ job.kind === 't3' ? 'T3 Code' : 'Orca' }}<span class="sep">·</span>完全隔离</p></div>
                  <span class="tag" :class="creationStates[job.state][1]">{{ creationStates[job.state][0] }}</span>
                </header>
                <div class="studio-room">
                  <ol class="build-steps" aria-label="搭建进度">
                    <li v-for="(step, index) in buildSteps" :key="step" :class="{ done: stage(job) > index, now: stage(job) === index }"><i aria-hidden="true"></i>{{ step }}</li>
                  </ol>
                  <p v-if="job.state === 'pending_confirmation'" class="build-note">如提交中断，可回到原请求重试。<code>{{ job.operationId }}</code></p>
                  <p v-else class="build-note">搭建完成后会出现在这里，并生成独立的登录账号。</p>
                  <div class="build-foot">
                    <button class="btn sm" type="button" aria-label="刷新此任务进度" :disabled="creation.loading || form?.busy === 'create'" @click="refreshCreationJobs(job.operationId)"><Icon name="refresh"/>刷新进度</button>
                  </div>
                </div>
              </article>
            </template>
            <article v-for="row in zone.rows" :key="row.id" class="studio" :class="[kindOf(row.kind), studioState(row).key, { walled: row.isolation === 'isolated' }]" :aria-label="row.name + '：' + studioState(row).label">
              <span v-if="studioState(row).key === 'live'" class="studio-beam" aria-hidden="true"></span>
              <header class="studio-door">
                <span class="door-mark">
                  <span v-if="kindOf(row.kind) !== 'other'" class="mark" :class="row.kind" v-html="markHtml(row.kind)"></span>
                  <span v-else class="mark"><Icon name="studio"/></span>
                  <i v-if="row.isolation === 'isolated'" class="door-lock" title="完全隔离"><Icon name="lock"/></i>
                </span>
                <div class="door-text">
                  <h3 :title="row.name">{{ row.name }}</h3>
                  <p>{{ kindLabel(row.kind) }}<span class="sep">·</span>{{ isolationLabel(row.isolation) }}
                    <span v-if="row.managed && serviceStateBadge(row.serviceState)" class="service-badge" :class="serviceStateBadge(row.serviceState)[1]">{{ serviceStateBadge(row.serviceState)[0] }}</span>
                  </p>
                </div>
                <span class="studio-state" :class="studioState(row).key" :title="studioState(row).detail || null"><i aria-hidden="true"></i>{{ studioState(row).label }}</span>
              </header>
              <div class="studio-room crew-room">
                <div class="room-label">成员<span>{{ row.agents.length + 1 }}</span></div>
                <ul class="crew">
                  <li class="member human" :title="owner(row).title">
                    <span class="m-avatar human" :class="{ solo: !owner(row).you }"><img v-if="owner(row).avatar" :src="owner(row).avatar" alt=""><Icon v-else :name="owner(row).you ? 'user' : 'key'"/></span>
                    <b>{{ owner(row).name }}</b><small>{{ owner(row).role }}</small>
                  </li>
                  <li v-for="(agent, index) in row.agents" :key="agent.id" class="member ai" :style="{ '--d': (index * 0.9).toFixed(1) + 's' }" :title="agentTitle(agent, row.id)">
                    <span class="m-avatar ai" :class="providerOf(agent.provider)"><Icon :name="glyph(agent.provider)"/><i v-if="agent.instanceIds.length > 1" class="m-badge" aria-hidden="true"><Icon name="link"/></i></span>
                    <b>{{ agent.name }}</b><small>{{ providerLabel(agent.provider) }}<template v-if="agent.instanceIds.length > 1"> · 共用</template></small>
                  </li>
                  <li v-if="!row.agents.length" class="member vacant">
                    <span class="m-avatar vacant" aria-hidden="true"><Icon name="bot"/></span>
                    <b>空位</b><small>未分配 AI 账号</small>
                  </li>
                </ul>
                <div class="room-label">工位<span v-if="row.channels.length">{{ row.channels.length }} 台电脑</span></div>
                <ul v-if="row.channels.length" class="desks">
                  <li v-for="(channel, index) in row.channels" :key="index" class="desk" :class="deskState(channel.online)">
                    <span class="pc" aria-hidden="true"><i class="pc-screen"><b></b><b></b><b></b></i><i class="pc-base"></i></span>
                    <span class="desk-text"><b :title="channel.name">{{ channel.name }}</b><small><i class="desk-dot" aria-hidden="true"></i>{{ connectionLabel(channel.online) }}<em v-if="isLocal(channel.name)" class="local-tag">本机</em></small></span>
                  </li>
                </ul>
                <p v-else class="desk-empty">还没有电脑接入这间工作室。</p>
              </div>
              <footer v-if="row.managed && canCreateIsolated" class="studio-lifecycle">
                <button v-if="row.serviceState !== 'active'" class="btn sm primary" type="button" :disabled="lifecycleBusy(row.id)" @click="runLifecycleAction(row, 'start')"><Icon name="play"/>启动</button>
                <button v-if="row.serviceState === 'active'" class="btn sm" type="button" :disabled="lifecycleBusy(row.id)" @click="runLifecycleAction(row, 'stop')"><Icon name="stop"/>停止</button>
                <button class="btn sm" type="button" :disabled="lifecycleBusy(row.id)" @click="runLifecycleAction(row, 'restart')"><Icon name="refresh"/>重启</button>
                <span class="spacer"></span>
                <button class="btn sm danger" type="button" :disabled="lifecycleBusy(row.id)" @click="runLifecycleAction(row, 'destroy')"><Icon name="trash"/>销毁</button>
              </footer>
            </article>
            <button v-if="zone.key === 'isolated' && canCreateIsolated && !form" type="button" class="studio-lot" @click="startCreation">
              <span class="lot-plus" aria-hidden="true"><Icon name="plus"/></span>
              <b>{{ creation.form?.requestId ? '继续查看提交' : '新建隔离工作室' }}</b>
              <small>支持 Orca 与 T3 Code 隔离实例一键搭建</small>
            </button>
          </div>
          <section v-if="zone.key === 'isolated' && canCreateIsolated && (finishedJobs.length || creation.error)" class="build-log" aria-labelledby="build-log-title">
            <div class="section-head"><h2 id="build-log-title" class="section-title">搭建记录</h2>
              <button class="link-btn" type="button" :disabled="creation.loading || form?.busy === 'create'" @click="refreshCreationJobs()">{{ creation.loading ? '正在刷新…' : '刷新进度' }}</button>
            </div>
            <p v-if="creation.error" class="creation-form-message creation-form-error" role="alert">{{ creation.error }}</p>
            <ul class="log-list">
              <li v-for="job in finishedJobs" :key="job.operationId" class="log-row" :class="job.state">
                <span class="log-icon" aria-hidden="true"><Icon :name="job.state === 'succeeded' ? 'check' : 'x'"/></span>
                <div class="log-main">
                  <b>{{ job.name }} <span class="tag gray">{{ job.kind === 't3' ? 'T3 Code' : 'Orca' }}</span></b>
                  <p v-if="job.state === 'succeeded'">登录账号 <code>{{ job.username }}</code> <button class="link-btn" type="button" @click="actions.copyText(job.username, '已复制新工作室账号。')">复制</button></p>
                  <p v-else-if="job.state === 'destroyed'">该隔离工作室已销毁。</p>
                  <p v-else>{{ creationFailure(job.failureCode) }} <code>{{ job.operationId }}</code></p>
                </div>
                <span class="tag" :class="creationStates[job.state][1]">{{ creationStates[job.state][0] }}</span>
              </li>
            </ul>
          </section>
        </section>
      </template>

      <template v-else-if="inventory.view === 'agents'">
        <div v-if="!data || !data.agents.length" class="inventory-empty"><strong>还没有 AI 成员</strong><span>暂无智能体账号记录。</span></div>
        <ul v-else class="roster">
          <li v-for="(agent, index) in data.agents" :key="agent.id" class="roster-card" :class="{ live: agent.instanceIds.some((id) => live.has(id)) }" :style="{ '--d': (index * 0.8).toFixed(1) + 's' }">
            <span class="m-avatar ai lg" :class="providerOf(agent.provider)" aria-hidden="true"><Icon :name="glyph(agent.provider)"/></span>
            <div class="roster-main">
              <b>{{ agent.name }}</b>
              <small>{{ providerLabel(agent.provider) }} 账号<template v-if="agent.instanceIds.length > 1"> · 共用于 {{ agent.instanceIds.length }} 间工作室</template></small>
              <div class="room-chips">
                <span v-for="id in agent.instanceIds" :key="id" class="room-chip" :class="{ live: live.has(id) }" :title="live.has(id) ? '运行中' : null">
                  <span v-if="kindById(id) !== 'other'" class="mark xs" :class="kindById(id)" v-html="markHtml(kindById(id))"></span><span v-else class="mark xs"><Icon name="studio"/></span>{{ instanceName(id) }}
                </span>
                <span v-if="!agent.instanceIds.length" class="inventory-muted">未分配工作室</span>
              </div>
            </div>
          </li>
        </ul>
      </template>
      <template v-else>
        <div v-if="!data || !data.devices.length" class="inventory-empty"><strong>还没有电脑</strong><span>暂无电脑记录。</span></div>
        <ul v-else class="device-grid">
          <li v-for="device in data.devices" :key="device.id" class="device-tile" :class="onlineCount(device.connections) ? 'on' : 'off'">
            <div class="device-top">
              <span class="pc lg" aria-hidden="true"><i class="pc-screen"><b></b><b></b><b></b></i><i class="pc-base"></i></span>
              <div class="device-name">
                <b :title="device.name">{{ device.name }}</b><em v-if="isLocal(device.name)" class="local-tag">本机</em>
                <small>{{ device.connections.length ? onlineCount(device.connections) + ' / ' + device.connections.length + ' 间工作室在线' : '未登记通道' }}</small>
              </div>
            </div>
            <ul v-if="device.connections.length" class="device-links">
              <li v-for="(channel, index) in device.connections" :key="index" :class="deskState(channel.online)">
                <span v-if="kindById(channel.instanceId) !== 'other'" class="mark xs" :class="kindById(channel.instanceId)" v-html="markHtml(kindById(channel.instanceId))"></span><span v-else class="mark xs"><Icon name="studio"/></span>
                <span class="link-name">{{ instanceName(channel.instanceId) }}<small v-if="!names.has(channel.instanceId)">未列入工作室清单</small></span>
                <span class="link-state"><i class="desk-dot" aria-hidden="true"></i>{{ connectionLabel(channel.online) }}</span>
              </li>
            </ul>
          </li>
        </ul>
      </template>
    </template>
  </div>
</div>`
  };

  const PAGES = { home: HomePage, workbench: WorkbenchPage, local: LocalPage, mobile: MobilePage, settings: SettingsPage, help: HelpPage, instances: InstanceInventoryPage };

  const App = {
    components: { TitleBar, SideNav, ModalHost, Logo, LoginPage },
    setup() {
      const compact = computed(() => store.page === 'workbench' || store.settings.sidebarCollapsed);
      const pageComponent = computed(() => (store.workbenchItems.length > 1 ? ({ home: DualHomePage, local: DualLocalPage, mobile: DualMobilePage })[store.page] : null) || PAGES[store.page] || HomePage);
      function resize(edge, event) { if (event.button === 0) B.send('window.resize', { edge }); }
      // Ctrl+1…6 jump between pages (when the app page, not the embedded workbench, has focus).
      window.addEventListener('keydown', (event) => {
        if (!event.ctrlKey || event.altKey || event.shiftKey || event.metaKey || store.modal || !store.account.signedIn) return;
        const index = '123456'.indexOf(event.key);
        if (index < 0 || event.target.closest && event.target.closest('input, textarea, select')) return;
        event.preventDefault();
        actions.go(NAV[index].id);
      });
      onMounted(async () => {
        const accountEpoch = store.accountEpoch;
        try {
          const snap = await B.call('app.ready');
          if (accountEpoch === store.accountEpoch) applyAppSnapshot(snap);
        } catch (error) {
          notify('界面初始化失败：' + error.message, 'error', 10000);
        }
        store.ready = true;
        refreshLocal(true);
        loadSnapshot();
        // Park focus on the app root so the first button does not show a focus ring.
        nextTick(() => { const root = document.querySelector('.app'); if (root) root.focus({ preventScroll: true }); });
        if (!B.native) previewHooks();
      });
      return { store, compact, pageComponent, resize };
    },
    template: `
<div v-if="!store.ready" class="boot"><Logo/></div>
<div v-else class="app" :class="{ compact: compact && store.account.signedIn, 'signed-out': !store.account.signedIn }" tabindex="-1">
  <template v-if="!store.window.maximized">
    <div class="resize-top" @mousedown="resize('top', $event)"></div>
    <div class="resize-corner left" @mousedown="resize('topleft', $event)"></div>
    <div class="resize-corner right" @mousedown="resize('topright', $event)"></div>
  </template>
  <TitleBar/>
  <SideNav v-if="store.account.signedIn" :compact="compact"/>
  <main class="main"><div class="panel"><component v-if="store.account.signedIn" :is="pageComponent" :key="store.page === 'instances' ? store.page : store.page + ':' + store.selectedWorkbench"/><LoginPage v-else/></div></main>
  <ModalHost/>
</div>`
  };

  createApp(App).mount('#app');
})();
