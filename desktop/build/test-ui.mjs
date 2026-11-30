#!/usr/bin/env node
// Static & contract verification for Cloud Studio desktop UI.
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const uiDir = path.resolve(__dirname, '..', 'src', 'CloudStudio', 'ui');

function assert(cond, msg) {
  if (!cond) throw new Error('UI check failed: ' + msg);
}

const files = ['index.html', 'app.js', 'app.css', 'mock.js', 'bridge.js', 'icons.js', 'theme-boot.js'];
for (const name of files) {
  const full = path.join(uiDir, name);
  assert(fs.existsSync(full), `missing ui/${name}`);
}

// 1. Parse all JS files with Node VM to verify zero syntax errors
for (const jsName of ['app.js', 'mock.js', 'bridge.js', 'icons.js', 'theme-boot.js']) {
  const code = fs.readFileSync(path.join(uiDir, jsName), 'utf8');
  new vm.Script(code, { filename: jsName });
}

// 2. Verify rebranding, clean UI hygiene, and required Cloud Studio v3 commands
const html = fs.readFileSync(path.join(uiDir, 'index.html'), 'utf8');
const appJs = fs.readFileSync(path.join(uiDir, 'app.js'), 'utf8');
const mockJs = fs.readFileSync(path.join(uiDir, 'mock.js'), 'utf8');
const css = fs.readFileSync(path.join(uiDir, 'app.css'), 'utf8');

assert(html.includes('<title>云端工作室</title>'), 'index.html title should be 云端工作室');

const forbidden = [/\bvt3\b/i, /\b[A-Z]:\\dt\\/i, /\b[A-Z]:\\claude\\/i, /BEGIN [A-Z ]*PRIVATE KEY/];
for (const [label, text] of [['index.html', html], ['app.js', appJs], ['mock.js', mockJs], ['app.css', css]]) {
  for (const rx of forbidden) {
    assert(!rx.test(text), `forbidden pattern ${rx} found in ${label}`);
  }
}

const requiredCommands = [
  'account.setServerUrl',
  'account.register',
  'account.changePassword',
  'accounts.list',
  'accounts.create',
  'accounts.update',
  'accounts.resetPassword',
  'accounts.revokeSessions',
  'accounts.delete',
  'accounts.createInvite',
  'accounts.revokeInvite',
  'instance.creation'
];
for (const cmd of requiredCommands) {
  assert(appJs.includes(`'${cmd}'`), `app.js missing command ${cmd}`);
  assert(mockJs.includes(`'${cmd}'`), `mock.js missing mock handler for ${cmd}`);
}

// 3. Verify Orca + T3 studio creation & lifecycle controls are wired in app.js
for (const token of ['T3 Code 工作室', 'Orca 工作室', 'runLifecycleAction', 'serviceStateBadge', 'login-server-bar', 'login-mode-tabs', 'pwd-form', 'acct-shell']) {
  assert(appJs.includes(token), `app.js missing v3 UI marker: ${token}`);
}

// 4. Execute mock.js in a lightweight sandbox and test key mock commands
const sandbox = {
  location: { search: '?scene=admin' },
  URLSearchParams,
  btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
  setTimeout,
  clearTimeout,
  window: {}
};
vm.runInNewContext(mockJs, sandbox);
assert(sandbox.window.Mock && typeof sandbox.window.Mock.call === 'function', 'mock.js should register window.Mock.call');

const events = [];
const emit = (name, data) => events.push({ name, data });
const ready = await sandbox.window.Mock.call('app.ready', {}, emit);
assert(ready.app.version === '3.0.0', 'mock app version should be 3.0.0');
assert(ready.account.canManageAccounts === true, 'admin scene should enable canManageAccounts');
assert(ready.workbenches.length === 2, 'admin scene should expose Orca + T3 workbenches');

const listed = await sandbox.window.Mock.call('accounts.list', {}, emit);
assert(Array.isArray(listed.accounts) && listed.accounts.length >= 2, 'mock accounts.list should return accounts');

const inv = await sandbox.window.Mock.call('accounts.createInvite', { instanceId: 'primary', role: 'member', ttlHours: 12, note: 'ci' }, emit);
assert(typeof inv.inviteCode === 'string' && inv.inviteCode.length > 8, 'mock createInvite should return inviteCode');

const previewT3 = await sandbox.window.Mock.call('instance.creation', { action: 'preview', params: { name: 'CI T3', kind: 't3' } }, emit);
assert(previewT3.kind === 't3', 'mock preview should echo kind=t3');

const stopRes = await sandbox.window.Mock.call('instance.creation', { action: 'stop', params: { instanceId: 'i-111111111111111111111111-orca' } }, emit);
assert(stopRes.serviceState === 'inactive', 'mock lifecycle stop should set serviceState=inactive');

console.log('Cloud Studio UI checks passed: syntax, privacy hygiene, v3 contracts, and mock runtime OK.');
