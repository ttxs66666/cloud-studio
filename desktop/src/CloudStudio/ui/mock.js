// Design-preview stand-in for the native side. Only used when the page is
// opened outside the app. Additional auth scenes: hybrid, hybrid-unbound, off, off-paused, admin, login.
(function () {
  const params = new URLSearchParams(location.search);
  const scene = params.get('scene') || 'authorized';
  const adminMode = scene === 'admin' || scene === 'personal';
  const now = () => Date.now();
  const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const creationEnabled = adminMode && params.get('creation') !== '0';
  const mockCreations = new Map();
  const mockManagedStates = new Map([
    ['i-111111111111111111111111-orca', { id: 'i-111111111111111111111111-orca', name: '演示 Orca', kind: 'orca', isolation: 'isolated', managed: true, serviceState: 'active' }],
    ['i-222222222222222222222222-t3', { id: 'i-222222222222222222222222-t3', name: '演示 T3', kind: 't3', isolation: 'isolated', managed: true, serviceState: 'inactive' }]
  ]);

  if (creationEnabled && params.get('jobs')) {
    [['8b1e4d7a26c95f03e7a4b1d82c6f9e05', '压力测试', 'orca', 'failed', 'host_preflight_failed'],
      ['3f9c2a71d0b84e56a1c7e2f09b3d4c58', '客户演示', 't3', 'succeeded', ''],
      ['c57a09e3b4d81f62a9e05c7b3d1f8a46', '设计评审', 'orca', 'running', '']].forEach(([operationId, name, kind, state, failureCode]) => {
      const username = 'i-' + operationId.slice(0, 24);
      mockCreations.set(operationId, { operationId, instanceId: username + '-' + kind, username, name, kind, state, failureCode });
    });
  }

  const mockAccounts = [
    { accountId: 'admin', username: 'admin', displayName: '管理员', instanceId: 'primary', role: 'admin', enabled: true, protected: true, source: 'sqlite', activeSessions: 1, createdAt: now() - 86400e3 * 7, updatedAt: now() - 3600e3, lastLoginAt: now() - 600e3 },
    { accountId: 'acc-alice', username: 'alice', displayName: '协作成员 Alice', instanceId: 'i-111111111111111111111111-orca', role: 'member', enabled: true, protected: false, source: 'sqlite', activeSessions: 2, createdAt: now() - 86400e3 * 2, updatedAt: now() - 7200e3, lastLoginAt: now() - 1800e3 }
  ];
  const mockInvites = [
    { inviteId: 'inv-demo-001', instanceId: 'primary', role: 'member', note: '新成员试用', createdBy: 'admin', createdAt: now() - 1800e3, expiresAt: now() + 86400e3, status: 'active' }
  ];
  const mockAudit = [
    { at: now() - 1800e3, actor: 'admin', action: 'invite.create', target: 'inv-demo-001', detail: 'instance=primary role=member' },
    { at: now() - 7200e3, actor: 'admin', action: 'account.create', target: 'alice', detail: 'instance=i-111111111111111111111111-orca role=member' }
  ];

  // Server telemetry stand-in (?server=ok|busy|unsupported|error|forbidden).
  const serverMode = params.get('server') || 'ok';
  const GB = 1073741824, STEP = 2000;
  const wave = (t, period, phase) => Math.sin((t / period + phase) * Math.PI * 2);
  const noise = (t, k) => { const x = Math.sin(t / STEP * 12.9898 + k * 78.233) * 43758.5453; return x - Math.floor(x) - 0.5; };
  function serverSample(t) {
    const busy = serverMode === 'busy';
    const cpu = Math.max(2, Math.min(99, (busy ? 80 : 21) + 9 * wave(t, 47000, 0) + 5 * wave(t, 11000, .3) + noise(t, 1) * 7 + (wave(t, 90000, .15) > .7 ? 16 : 0)));
    const total = 7.6 * GB, used = (busy ? 6.75 : 3.05) * GB + .12 * GB * wave(t, 80000, .2) + .03 * GB * noise(t, 2);
    const cap = 12e6;
    const burst = wave(t, 64000, .55) > .5 ? 1 : 0;
    const txBits = Math.min(cap * .985, Math.max(3e4, (busy ? 4.35e6 : .9e6) + .45e6 * wave(t, 19000, .1) + burst * (busy ? .4e6 : 2.9e6) + noise(t, 3) * 2.4e5));
    const rxBits = Math.max(1.5e4, .32e6 + .2e6 * wave(t, 27000, .4) + burst * .5e6 + noise(t, 4) * 1e5);
    return {
      sampledAt: t,
      host: { name: 'cloud-studio-host', uptimeSec: 12 * 86400 + 5 * 3600 + Math.round((t / 1000) % 3600) },
      cpu: { percent: cpu, cores: 4, load1: cpu / 100 * 4 * .82, load5: (busy ? .78 : .2) * 4, load15: (busy ? .7 : .18) * 4 },
      memory: { totalBytes: total, usedBytes: used, availableBytes: total - used, cachedBytes: Math.min(1.3 * GB, total - used), swapTotalBytes: 2 * GB, swapUsedBytes: (busy ? .74 : .04) * GB },
      disk: { totalBytes: 80 * GB, usedBytes: 41.3 * GB },
      network: { rxBytesPerSec: rxBits / 8, txBytesPerSec: txBits / 8, txCapacityBitsPerSec: cap, rxCapacityBitsPerSec: 100e6 },
      proxyProtection: params.get('proxy') === 'none' ? undefined : {
        enabled: true, checkedAt: t - 4000, state: params.get('proxy') || 'local_ready',
        componentsReady: params.get('proxy') !== 'degraded', egressReachable: null, kernelProtectionVerified: null
      }
    };
  }

  const sampleAvatar = 'data:image/svg+xml;base64,' + btoa('<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#7FB2FF"/><stop offset="1" stop-color="#3B5BD9"/></linearGradient></defs><rect width="96" height="96" fill="url(#g)"/><circle cx="72" cy="22" r="26" fill="#ffffff" opacity=".18"/><path d="M34 70c4-17 14-30 31-39-4 13-5 25-3 43-10 5-20 3-28-4z" fill="#fff"/><path d="M12 72c8-6 16-6 24 0s16 6 24 0 10-5 18-3" fill="none" stroke="#fff" stroke-width="5" stroke-linecap="round"/></svg>');
  const profile = params.get('profile') ? { displayName: 'Studio Owner', avatarDataUrl: sampleAvatar, updatedAt: Date.now() - 3600e3 } : { displayName: '', avatarDataUrl: null, updatedAt: null };
  function profileReply() { return { displayName: profile.displayName || account().displayName, avatarDataUrl: profile.avatarDataUrl, updatedAt: profile.updatedAt }; }

  function serverStatus(args) {
    if (!s.signedIn) return { state: 'signedOut' };
    if (serverMode === 'unsupported' || serverMode === 'forbidden') return { state: serverMode };
    if (serverMode === 'error') return { state: 'error', error: '暂时无法连接服务器。' };
    const t = now() - (now() % STEP);
    const reply = { state: 'ok', rttMs: 32 + Math.round(Math.random() * 14), sample: serverSample(t) };
    if (args.history === 'full' || args.since) {
      const points = [];
      for (let k = args.since ? Math.floor(args.since / STEP) * STEP + STEP : t - 298000; k <= t; k += STEP) {
        const p = serverSample(k);
        points.push([k, p.cpu.percent, p.memory.usedBytes, p.network.rxBytesPerSec, p.network.txBytesPerSec]);
      }
      reply.history = { intervalSec: STEP / 1000, points: points.slice(-180) };
    }
    return reply;
  }

  const recent = [
    { id: 'a6', agent: 'Codex', project: 'demo-project', method: 'execute_command', path: 'C:\\Users\\demo\\CloudStudio\\workspaces\\demo-project', status: 'done', startedAt: now() - 40e3, at: now() - 38e3 },
    { id: 'a5', agent: 'Codex', project: 'demo-project', method: 'write_file', path: 'C:\\Users\\demo\\CloudStudio\\workspaces\\demo-project\\outputs\\report.md', status: 'done', startedAt: now() - 95e3, at: now() - 94e3 },
    { id: 'a4', agent: 'Codex', project: 'demo-project', method: 'read_file', path: 'C:\\Users\\demo\\CloudStudio\\workspaces\\demo-project\\notes.txt', status: 'done', startedAt: now() - 4.1e5, at: now() - 4.1e5 },
    { id: 'a3', agent: 'Codex', project: 'demo-project', method: 'desktop', path: '屏幕截图', status: 'error', startedAt: now() - 9.6e5, at: now() - 9.6e5 },
    { id: 'a2', agent: 'Codex', project: 'default', method: 'get_context', path: 'C:\\Users\\demo\\CloudStudio\\workspaces\\default', status: 'done', startedAt: now() - 2.3e6, at: now() - 2.3e6 }
  ];

  const s = {
    signedIn: scene !== 'login',
    configured: scene !== 'unconfigured',
    serverUrl: scene === 'unconfigured' ? '' : 'https://studio.example.com',
    legacy: scene === 'legacy',
    paired: !['fresh', 'unconfigured'].includes(scene),
    totp: ['ready', 'waiting', 'authorized', 'legacy', 'hybrid'].includes(scene),
    authMode: scene.startsWith('hybrid') ? 'hybrid' : scene.startsWith('off') ? 'off' : 'totp',
    localAccessEnabled: scene === 'hybrid', controlPaused: scene === 'off-paused',
    authorizationSource: scene === 'authorized' ? 'totp' : '',
    state: ['waiting', 'authorized', 'hybrid', 'hybrid-unbound', 'off', 'off-paused'].includes(scene) ? 'connected' : 'stopped',
    control: scene === 'authorized' ? 'authorized' : ['waiting', 'hybrid', 'hybrid-unbound', 'off', 'off-paused'].includes(scene) ? 'waiting' : 'disconnected',
    desktop: scene === 'authorized',
    runtime: scene === 'authorized' ? 'Connected' : 'Idle',
    wbLoaded: false,
    settings: { closeAction: 'tray', autoOpenWorkbench: false, preloadWorkbench: true, autoConnectLocal: false, startWithWindows: false, autoCheckUpdates: true, sidebarCollapsed: false, theme: params.get('theme') || 'light' }
  };

  function local() {
    if (!s.configured) return { blocked: true, reason: 'unconfigured', message: '尚未配置云端工作室服务器地址，请在登录页填写服务器地址。' };
    if (s.legacy) return { blocked: true, reason: 'legacy', message: '旧版启动器还在运行，本机工具暂时由它使用。请在旧版窗口或托盘菜单中选择“退出并断开”，这里会自动接管。' };
    return {
      blocked: false, reason: '', busy: false, state: s.state, paired: s.paired,
      deviceId: s.paired ? 'pc-7f3a9c21e5b84d02' : '', deviceName: 'WORKSTATION-01', totp: s.totp,
      authMode: s.authMode, authenticationEnabled: s.authMode !== 'off', localAccessEnabled: s.localAccessEnabled,
      controlPaused: s.controlPaused, authorizationSource: s.authorizationSource,
      control: s.totp || s.authMode !== 'totp' ? (s.state === 'connected' ? s.control : 'disconnected') : 'unconfigured',
      agent: s.control === 'authorized' ? 'Codex' : '',
      workspace: 'C:\\Users\\demo\\CloudStudio\\workspaces', desktop: s.desktop, error: '',
      activities: scene === 'authorized' ? [{ id: 'a7', agent: 'Codex', project: 'demo-project', method: 'search_files', path: 'C:\\Users\\demo\\CloudStudio\\workspaces\\demo-project', status: 'running', startedAt: now() - 3e3, at: 0 }] : [],
      recent: scene === 'authorized' ? recent : [], tasks: []
    };
  }

  function account() {
    return {
      signedIn: s.signedIn, busy: false, configured: s.configured,
      serverUrl: s.serverUrl, serverEditable: true,
      username: adminMode ? 'admin' : 'member',
      role: adminMode ? 'admin' : 'member',
      displayName: adminMode ? '管理员' : '协作成员',
      instanceId: adminMode ? 'primary' : 'studio-1', error: '',
      canViewInstanceInventory: s.signedIn && adminMode,
      canManageAccounts: s.signedIn && adminMode,
      canCreateIsolatedInstance: s.signedIn && creationEnabled
    };
  }
  function runtime() { return { phase: s.runtime, remaining: 0, canDisconnect: s.runtime === 'Connected' }; }
  function workbench() { return { busy: false, loaded: s.wbLoaded, navigating: false, crashed: false, canBack: false, canForward: false, title: s.wbLoaded ? 'Orca' : '', error: '', notice: '' }; }

  const dualLocal = {
    orca: { ...local(), paired: true, totp: true, state: 'connected', control: 'authorized', agent: 'Codex', desktop: true,
      authorizationSource: 'totp', activities: [], recent, tasks: [{ id: 'orca-task', program: '生成分析报告', status: 'running' }] },
    t3: { ...local(), paired: true, totp: true, state: 'stopped', control: 'disconnected', agent: '', desktop: false,
      deviceId: 't3-preview-device', workspace: 'C:\\Users\\demo\\CloudStudio\\channels\\t3\\workspaces', activities: [], recent: [], tasks: [] }
  };
  const wbName = (id) => id === 't3' ? 'T3 Code' : 'Orca 工作室';
  async function dualCommand(cmd, args, emit) {
    const id = args.workbenchId || 'orca', l = dualLocal[id];
    if (!l) throw new Error('未知工作室');
    if (cmd === 'local.status') return { ...l };
    if (cmd === 'local.connect') { l.state = 'connected'; l.control = 'waiting'; }
    else if (cmd === 'local.disconnect') { l.state = 'stopped'; l.control = 'disconnected'; l.tasks = []; l.desktop = false; l.authorizationSource = ''; }
    else if (cmd === 'local.resetControl') { l.control = 'waiting'; l.tasks = []; l.desktop = false; l.authorizationSource = ''; }
    else if (cmd === 'local.stopTasks') { l.tasks = []; l.desktop = false; }
    else if (cmd === 'local.desktop') l.desktop = args.enabled;
    else if (cmd === 'local.authMode') { l.authMode = args.mode; l.control = 'waiting'; l.tasks = []; l.desktop = false; }
    else if (cmd === 'local.localAccess') l.localAccessEnabled = args.enabled;
    else if (cmd === 'local.register') l.paired = true;
    else if (cmd === 'local.setWorkspace') l.workspace = args.path;
    else if (cmd === 'local.pickWorkspace') return { path: l.workspace + '\\projects' };
    else if (cmd === 'mobile.generate') return { qr: fakeQr(), expiresAt: now() + (id === 'orca' ? 180000 : 300000), claimed: false };
    else if (cmd === 'mobile.copy') return { message: '已复制 ' + wbName(id) + ' 手机连接。' };
    else if (cmd === 'wb.open') {
      emit('runtime', { workbenchId: id, data: { phase: id === 'orca' ? 'Connected' : 'Opened', remaining: 0, canDisconnect: true } });
      emit('workbench', { workbenchId: id, data: { busy: false, loaded: true, ready: true, title: wbName(id), error: '' } });
      return {};
    } else if (cmd === 'wb.disconnect') {
      emit('runtime', { workbenchId: id, data: { phase: 'Disconnected', remaining: 0, canDisconnect: false } });
      emit('workbench', { workbenchId: id, data: { busy: false, loaded: false, ready: false, title: '', error: '' } }); return {};
    } else return null;
    return { status: { ...l }, workbenchId: id, message: wbName(id) + ' 本机状态已更新。' };
  }

  window.Mock = {
    async call(cmd, args, emit) {
      await delay(100);
      if (adminMode && /^(local|mobile|wb)\./.test(cmd) && !['local.totpSetup', 'local.totpConfirm'].includes(cmd)) {
        const result = await dualCommand(cmd, args, emit);
        if (result !== null) return result;
      }
      switch (cmd) {
        case 'account.setServerUrl': {
          const url = String(args.serverUrl || '').trim().replace(/\/+$/, '');
          if (!/^https:\/\/[^/\s]+$/i.test(url)) throw new Error('请输入有效的 HTTPS 服务器地址，例如 https://studio.example.com');
          s.serverUrl = url; s.configured = true;
          emit('account', { account: account(), snapshot: await this.call('app.ready', {}, emit) });
          return account();
        }
        case 'account.register':
          if (!args.inviteCode || !args.username || !args.password) throw new Error('请完整填写邀请码、用户名和密码。');
          s.signedIn = true;
          emit('account', { account: account(), snapshot: await this.call('app.ready', {}, emit) });
          return account();
        case 'account.changePassword':
          if (!args.currentPassword || !args.newPassword || args.newPassword.length < 8) throw new Error('请填写当前密码和 8 位以上的新密码。');
          return { ok: true, revokedOtherSessions: 1 };
        case 'accounts.list':
          if (!adminMode || !s.signedIn) throw new Error('当前账号没有账号管理权限。');
          return {
            accounts: mockAccounts.map((a) => ({ ...a })),
            invites: mockInvites.map((i) => ({ ...i })),
            instances: [
              { id: 'primary', kind: 'orca', displayName: '主工作室' },
              ...[...mockManagedStates.values()].map((m) => ({ id: m.id, kind: m.kind, displayName: m.name }))
            ],
            audit: mockAudit.slice(0, 20)
          };
        case 'accounts.create': {
          const acc = {
            accountId: 'acc-' + Math.random().toString(16).slice(2, 10),
            username: args.username, displayName: args.displayName, instanceId: args.instanceId || 'primary',
            role: args.role || 'member', enabled: true, protected: false, source: 'sqlite', activeSessions: 0,
            createdAt: now(), updatedAt: now(), lastLoginAt: 0
          };
          mockAccounts.push(acc);
          mockAudit.unshift({ at: now(), actor: 'admin', action: 'account.create', target: acc.username, detail: 'role=' + acc.role });
          return { account: acc };
        }
        case 'accounts.update': {
          const target = mockAccounts.find((a) => a.accountId === args.accountId);
          if (!target) throw new Error('找不到目标账号。');
          if (typeof args.enabled === 'boolean') target.enabled = args.enabled;
          if (args.role) target.role = args.role;
          if (args.displayName) target.displayName = args.displayName;
          target.updatedAt = now();
          mockAudit.unshift({ at: now(), actor: 'admin', action: 'account.update', target: target.username, detail: 'updated' });
          return { account: { ...target } };
        }
        case 'accounts.resetPassword': {
          const target = mockAccounts.find((a) => a.accountId === args.accountId);
          if (!target) throw new Error('找不到目标账号。');
          const pwd = 'Demo-' + Math.random().toString(36).slice(2, 10) + '-9A';
          target.activeSessions = 0;
          mockAudit.unshift({ at: now(), actor: 'admin', action: 'account.reset_password', target: target.username, detail: 'generated' });
          return { account: { ...target }, generatedPassword: pwd };
        }
        case 'accounts.revokeSessions': {
          const target = mockAccounts.find((a) => a.accountId === args.accountId);
          if (!target) throw new Error('找不到目标账号。');
          const count = target.activeSessions; target.activeSessions = 0;
          mockAudit.unshift({ at: now(), actor: 'admin', action: 'account.revoke_sessions', target: target.username, detail: 'count=' + count });
          return { revokedSessions: count };
        }
        case 'accounts.delete': {
          const idx = mockAccounts.findIndex((a) => a.accountId === args.accountId);
          if (idx < 0) throw new Error('找不到目标账号。');
          const removed = mockAccounts.splice(idx, 1)[0];
          mockAudit.unshift({ at: now(), actor: 'admin', action: 'account.delete', target: removed.username, detail: 'deleted' });
          return { deleted: true };
        }
        case 'accounts.createInvite': {
          const id = 'inv-' + Math.random().toString(16).slice(2, 10);
          const inv = {
            inviteId: id, instanceId: args.instanceId || 'primary', role: args.role || 'member',
            note: args.note || '', createdBy: 'admin', createdAt: now(),
            expiresAt: now() + (args.ttlHours || 24) * 3600e3, status: 'active'
          };
          mockInvites.unshift(inv);
          mockAudit.unshift({ at: now(), actor: 'admin', action: 'invite.create', target: id, detail: 'instance=' + inv.instanceId });
          return { invite: inv, inviteCode: 'CS-' + id.toUpperCase() + '-DEMO' };
        }
        case 'accounts.revokeInvite': {
          const inv = mockInvites.find((i) => i.inviteId === args.inviteId);
          if (inv) inv.status = 'revoked';
          return { revoked: true };
        }
        case 'instance.inventory':
          if (!adminMode || !s.signedIn) throw new Error('当前账号无权查看工作室清单。');
          if (params.get('inventory') === 'error') throw new Error('暂时无法读取工作室清单，请稍后重试。');
          if (params.get('inventory') === 'empty') return { updatedAt: now(), instances: [], agents: [], devices: [], canCreateIsolatedInstance: creationEnabled };
          return {
            updatedAt: now(), canCreateIsolatedInstance: creationEnabled,
            instances: [
              { id: 'primary-orca', name: '主 Orca', kind: 'orca', isolation: 'shared', managed: false, serviceState: 'active' },
              { id: 'primary-t3', name: '主 T3 Code', kind: 't3', isolation: 'shared', managed: false, serviceState: 'active' },
              ...[...mockManagedStates.values()],
              ...[...mockCreations.values()].filter((job) => job.state === 'succeeded' && !mockManagedStates.has(job.instanceId)).map((job) => ({
                id: job.instanceId, name: job.name, kind: job.kind || 'orca', isolation: 'isolated', managed: true, serviceState: 'active'
              }))
            ],
            agents: [
              { id: 'shared-1', name: 'Claude 1', provider: 'claude', instanceIds: ['primary-orca', 'primary-t3'] },
              { id: 'shared-2', name: 'Codex 1', provider: 'codex', instanceIds: ['primary-orca', 'primary-t3'] }
            ],
            devices: [
              { id: 'pc-one', name: 'WORKSTATION-01', connections: [{ instanceId: 'primary-orca', online: true }, { instanceId: 'primary-t3', online: false }] },
              { id: 'pc-two', name: 'LAPTOP-02', connections: [{ instanceId: 'primary-orca', online: true }] }
            ]
          };
        case 'instance.creation': {
          if (!creationEnabled || !s.signedIn) throw new Error('当前账号无权管理隔离工作室。');
          const request = args.params || {};
          const kind = request.kind === 't3' ? 't3' : 'orca';
          if (args.action === 'preview') return {
            name: request.name, kind, volumeBytes: 8 * GB, memoryLimitBytes: 2 * GB,
            diskFreeBytes: (params.get('creation') === 'blocked' ? 15 : 38) * GB, memoryAvailableBytes: 3 * GB,
            existingTemplateChecks: { diskHeadroom: params.get('creation') !== 'blocked', memoryHeadroom: true, templateFiles: true, exitGuard: true, egressSocket: true, accountGateway: true }
          };
          if (args.action === 'recent') return { jobs: [...mockCreations.values()].reverse() };
          if (args.action === 'status') return mockCreations.get(request.operationId);
          if (args.action === 'create') {
            if (mockCreations.has(request.requestId)) return mockCreations.get(request.requestId);
            const username = 'i-' + request.requestId.slice(0, 24);
            const instanceId = username + '-' + kind;
            const job = { operationId: request.requestId, instanceId, username, name: request.name, kind, state: 'queued', failureCode: '' };
            mockCreations.set(job.operationId, job);
            setTimeout(() => mockCreations.set(job.operationId, { ...job, state: 'running' }), 1200);
            setTimeout(() => {
              mockCreations.set(job.operationId, { ...job, state: 'succeeded' });
              mockManagedStates.set(instanceId, { id: instanceId, name: request.name, kind, isolation: 'isolated', managed: true, serviceState: 'active' });
            }, 3500);
            return job;
          }
          if (['start', 'stop', 'restart', 'destroy'].includes(args.action)) {
            const target = mockManagedStates.get(request.instanceId);
            if (!target) throw new Error('仅支持对托管隔离工作室执行生命周期操作。');
            if (args.action === 'destroy') {
              mockManagedStates.delete(request.instanceId);
              return { instanceId: request.instanceId, action: 'destroy', serviceState: 'destroyed', destroyed: true };
            }
            target.serviceState = args.action === 'stop' ? 'inactive' : 'active';
            return { instanceId: request.instanceId, action: args.action, serviceState: target.serviceState, destroyed: false };
          }
          throw new Error('此操作不可用。');
        }
        case 'server.status': return serverStatus(args);
        case 'account.profile': await delay(100); return profileReply();
        case 'account.saveProfile':
          await delay(300);
          if (args.setName) profile.displayName = args.displayName;
          if (args.setAvatar) profile.avatarDataUrl = args.avatarDataUrl;
          profile.updatedAt = now(); return profileReply();
        case 'app.openT3Download': return { message: '预览：打开官方应用商店下载页。' };
        case 'app.ready':
          if (scene === 'authorized') s.wbLoaded = false;
          return {
            account: account(),
            workbenches: adminMode ? [{ id: 'orca', kind: 'orca', displayName: 'Orca 工作室', mobilePairing: true }, { id: 't3', kind: 't3', displayName: 'T3 Code', mobilePairing: true }]
              : [{ id: 'orca', kind: 'orca', displayName: 'Orca 工作室', mobilePairing: true }],
            secondary: adminMode ? { workbench: { loaded: false, ready: false, busy: false, error: '' }, runtime: { phase: 'Idle', remaining: 0, canDisconnect: false } } : null,
            app: { version: '3.0.0', buildId: 'preview', configured: s.configured, problem: s.configured ? '' : '尚未配置云端工作室服务器地址，请在登录页填写。', host: s.serverUrl ? s.serverUrl.replace(/^https?:\/\//, '') : '', canRegister: true, devMode: false, dataRoot: 'C:\\Users\\demo\\AppData\\Local\\CloudStudioData', backendRoot: 'C:\\Users\\demo\\AppData\\Local\\CloudStudioData\\backend' },
            settings: s.settings, window: { maximized: false, active: true }, runtime: runtime(), workbench: workbench(),
            legacy: { running: s.legacy, serviceBusy: false },
            update: { enabled: true, state: 'idle', message: '', current: '3.0.0', available: '', notes: '', progress: 0, lastChecked: 0 }
          };
        case 'account.login':
          if (args.password === 'wrong') throw new Error('账号或密码不正确，或账号暂不可用。');
          s.signedIn = true; emit('account', { account: account(), snapshot: await this.call('app.ready', {}, emit) }); return account();
        case 'account.logout': s.signedIn = false; s.runtime = 'Idle'; s.state = 'stopped'; emit('account', { account: account(), snapshot: await this.call('app.ready', {}, emit) }); return null;
        case 'local.status': return local();
        case 'local.register': await delay(500); s.paired = true; return { status: local(), message: '这台电脑已登记。下一步：绑定手机验证器。' };
        case 'local.totpSetup': await delay(300); return { qr: fakeQr(), label: '云端工作室预览 (WORKSTATION-01)', manualKey: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', issuer: 'Cloud Studio', algorithm: 'SHA1', digits: 6, period: 30 };
        case 'local.totpConfirm': await delay(400); if (args.code === '000000') throw new Error('验证码无效、已使用或尝试次数过多，请查看验证器后重试。'); s.totp = true; return { status: local(), message: '验证器已绑定。' };
        case 'local.connect': await delay(400); s.state = 'connected'; s.control = 'waiting'; return { status: local(), message: '正在连接本机工具，授权将按所选方式进行。' };
        case 'local.disconnect': await delay(300); s.state = 'stopped'; s.control = 'disconnected'; s.desktop = false; s.localAccessEnabled = false; s.authorizationSource = ''; s.controlPaused = s.authMode === 'off'; return { status: local(), message: '已断开本机工具。' };
        case 'local.resetControl': s.control = 'waiting'; s.localAccessEnabled = false; s.controlPaused = true; s.authorizationSource = ''; s.desktop = false; return { status: local(), message: '已结束配对。' };
        case 'local.authMode':
          if (s.authMode !== args.mode) { s.authMode = args.mode; s.control = 'waiting'; s.localAccessEnabled = false; s.controlPaused = false; s.authorizationSource = ''; s.desktop = false; }
          return { status: local(), message: '已更新授权方式。' };
        case 'local.localAccess':
          if (s.state !== 'connected') throw new Error('请先连接本机工具，再快捷授权。');
          s.localAccessEnabled = !!args.enabled; s.controlPaused = !args.enabled; s.control = 'waiting'; s.authorizationSource = '';
          return { status: local(), message: args.enabled ? '已开启本机快捷放行。' : '已关闭本机快捷放行，手机验证码仍可授权。' };
        case 'local.stopTasks': s.desktop = false; return { status: local(), message: '已停止这台电脑上的本机任务。' };
        case 'local.desktop': s.desktop = !!args.enabled; return { status: local(), message: args.enabled ? '已允许桌面操作。' : '已关闭桌面操作。' };
        case 'local.pickWorkspace': return { path: '' };
        case 'local.setWorkspace': return { status: local(), message: '已保存默认工作目录。' };
        case 'wb.open':
          s.runtime = 'Connecting'; emit('runtime', runtime());
          await delay(600); s.runtime = 'Connected'; s.wbLoaded = true;
          emit('runtime', runtime()); emit('workbench', workbench());
          return workbench();
        case 'wb.disconnect': await delay(200); s.runtime = 'Disconnected'; s.wbLoaded = false; emit('runtime', runtime()); emit('workbench', workbench()); return workbench();
        case 'wb.overlay': return { preview: '' };
        case 'mobile.generate': await delay(300); return { claimed: false, qr: fakeQr(), expiresAt: now() + 178000 };
        case 'mobile.copy': return { message: '已复制配对码。' };
        case 'settings.set': s.settings[args.key] = args.value; return s.settings;
        case 'update.check': await delay(500); return { enabled: true, state: 'none', message: '已是最新版本。', current: '3.0.0', available: '', notes: '', progress: 0, lastChecked: now() };
        default: return null;
      }
    }
  };

  function fakeQr() {
    const n = 29, cell = 6, size = n * cell + 24;
    let rects = '';
    let seed = 7;
    const rand = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
    const finder = (x, y) => `<rect x="${12 + x * cell}" y="${12 + y * cell}" width="${7 * cell}" height="${7 * cell}" fill="#000"/><rect x="${12 + (x + 1) * cell}" y="${12 + (y + 1) * cell}" width="${5 * cell}" height="${5 * cell}" fill="#fff"/><rect x="${12 + (x + 2) * cell}" y="${12 + (y + 2) * cell}" width="${3 * cell}" height="${3 * cell}" fill="#000"/>`;
    for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) {
      const inFinder = (x < 8 && y < 8) || (x > n - 9 && y < 8) || (x < 8 && y > n - 9);
      if (!inFinder && rand() > 0.52) rects += `<rect x="${12 + x * cell}" y="${12 + y * cell}" width="${cell}" height="${cell}" fill="#000"/>`;
    }
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}"><rect width="100%" height="100%" fill="#fff"/>${rects}${finder(0, 0)}${finder(n - 7, 0)}${finder(0, n - 7)}</svg>`;
    return 'data:image/svg+xml;base64,' + btoa(svg);
  }
})();
