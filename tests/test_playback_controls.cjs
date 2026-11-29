'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname + '/../ktv_sync/static/app.js', 'utf8');
function section(start, end) {
  const first = source.indexOf(start), last = source.indexOf(end, first);
  assert(first >= 0 && last > first, 'UI function boundaries must exist');
  return source.slice(first, last);
}
function fixture(state = 'PLAYING') {
  const node = () => ({ disabled: false, hidden: false, textContent: '', title: '', attrs: {}, classes: new Set(),
    setAttribute(key, value) { this.attrs[key] = value; },
    toggleAttribute(key, value) { if (value) this.attrs[key] = ''; else delete this.attrs[key]; },
    classList: { toggle() {} } });
  const dom = Object.fromEntries(['phonePlaybackButton', 'phonePlaybackLabel', 'phonePlaybackStatus', 'phonePauseIcon', 'phoneResumeIcon'].map(id => [id, node()]));
  let counter = 0;
  const calls = [];
  const scope = {
    dom, calls, localPlayRequest: null, localPlaybackAction: null, playbackRequestError: '',
    songControl: { available: true, command: null, queue: [], autoNext: null, playbackControl: { available: true, state, message: 'ready' } },
    serviceConnected: true, protected: true, isStale: false, autoNextRequest: null, queueMoveRequest: null,
    serverSessionId: 'server-1', account: { user: { id: 'user-1' } },
    snapshot: { track: { key: 'track-1' }, trackGeneration: 3, playback: { state } },
    songRequestIds: new Map(), createRequestId: () => 'request-' + (++counter),
    canUseProtectedActions: () => scope.protected, stale: () => scope.isStale,
    generation: () => scope.snapshot.trackGeneration, finite: Number.isFinite,
    clearSongError() {}, showSongError() {}, errorMessage: error => error.message,
    renderSongControl: () => scope.renderPhonePlayback(),
    applySongResponse: response => { if (response.songControl) scope.songControl = response.songControl; },
    post: async (path, body) => { calls.push({ path, body }); return { ok: true }; },
  };
  vm.createContext(scope);
  vm.runInContext([
    section('  function songPlaybackBusy()', '  function canRequestPlayback()'),
    section('  function requestIdFor(', '  function clearSongError()'),
    section('  function phonePlaybackUnavailableReason()', '  function homeNextUnavailableReason()'),
    section('  async function sendPlaybackRequest(', '  function applyAppInfo('),
  ].join('\n'), scope);
  scope.renderPhonePlayback();
  return scope;
}
const tests = [];
const test = (name, run) => tests.push([name, run]);
test('playing and paused samples expose distinct explicit actions', async () => {
  const s = fixture();
  assert.equal(s.dom.phonePlaybackLabel.textContent, '暂停播放');
  assert.equal(s.dom.phonePlaybackButton.disabled, false);
  await s.controlPhonePlayback();
  assert.equal(s.calls[0].path, '/api/control/pause');
  assert.equal(s.snapshot.playback.state, 'PLAYING');
  assert.equal(s.songControl.playbackControl.state, 'PLAYING');
  s.songControl.playbackControl.state = 'PAUSED';
  s.renderPhonePlayback();
  assert.equal(s.dom.phonePlaybackLabel.textContent, '继续播放');
  assert.equal(Object.hasOwn(s.dom.phoneResumeIcon.attrs, 'hidden'), false);
  assert.equal(Object.hasOwn(s.dom.phonePauseIcon.attrs, 'hidden'), true);
  await s.controlPhonePlayback();
  assert.equal(s.calls[1].path, '/api/control/resume');
  assert.notEqual(s.calls[0].body.requestId, s.calls[1].body.requestId);
});
test('old bridges remain disabled with an upgrade explanation', async () => {
  const s = fixture();
  s.songControl.playbackControl = null;
  s.renderPhonePlayback();
  assert.equal(s.dom.phonePlaybackButton.disabled, true);
  assert.match(s.dom.phonePlaybackStatus.textContent, /更新.*采集端/);
  assert.equal(await s.controlPhonePlayback(), false);
  assert.equal(s.calls.length, 0);
});
test('server unavailability keeps its phone-specific explanation', () => {
  const s = fixture();
  s.songControl.playbackControl.available = false;
  s.songControl.playbackControl.message = '手机尚未连接，请启动采集端';
  s.renderPhonePlayback();
  assert.equal(s.dom.phonePlaybackButton.disabled, true);
  assert.equal(s.dom.phonePlaybackStatus.textContent, '手机尚未连接，请启动采集端');
});
test('offline, stale, unauthenticated, and unknown states never send', async () => {
  const updates = [s => { s.serviceConnected = false; }, s => { s.isStale = true; },
    s => { s.protected = false; }, s => { s.songControl.playbackControl.state = 'UNKNOWN'; }];
  for (const update of updates) {
    const s = fixture(); update(s); s.renderPhonePlayback();
    assert.equal(s.dom.phonePlaybackButton.disabled, true);
    assert.notEqual(s.dom.phonePlaybackStatus.textContent, '');
    assert.equal(await s.controlPhonePlayback(), false);
    assert.equal(s.calls.length, 0);
  }
});
test('song requests and settings changes serialize transport controls', async () => {
  for (const update of [s => { s.songControl.command = { action: 'play', status: 'sent' }; },
    s => { s.autoNextRequest = {}; }, s => { s.queueMoveRequest = {}; }]) {
    const s = fixture(); update(s); s.renderPhonePlayback();
    assert.equal(s.dom.phonePlaybackButton.disabled, true);
    assert.equal(await s.controlPhonePlayback(), false);
    assert.equal(s.calls.length, 0);
  }
});
test('request latency locks repeat taps and never changes phone state', async () => {
  const s = fixture(); let finish;
  s.post = (path, body) => { s.calls.push({ path, body }); return new Promise(resolve => { finish = resolve; }); };
  const pending = s.controlPhonePlayback();
  assert.equal(s.dom.phonePlaybackLabel.textContent, '暂停中…');
  assert.equal(s.dom.phonePlaybackButton.attrs['aria-busy'], 'true');
  assert.equal(s.dom.phonePlaybackButton.disabled, true);
  assert.equal(await s.controlPhonePlayback(), false);
  assert.equal(s.calls.length, 1);
  assert.equal(s.songControl.playbackControl.state, 'PLAYING');
  finish({ ok: true }); await pending;
  assert.equal(s.dom.phonePlaybackLabel.textContent, '暂停播放');
});
test('dispatch acknowledgement remains pending until a phone-confirmed sample', () => {
  const s = fixture();
  s.songControl.command = { action: 'pause', status: 'sent', song: null, message: '等待手机确认暂停' };
  s.renderPhonePlayback();
  assert.equal(s.dom.phonePlaybackLabel.textContent, '暂停中…');
  assert.equal(s.dom.phonePlaybackStatus.textContent, '等待手机确认暂停');
  assert.equal(s.dom.phonePlaybackButton.disabled, true);
  s.songControl.command.status = 'succeeded';
  s.songControl.playbackControl.state = 'PAUSED';
  s.renderPhonePlayback();
  assert.equal(s.dom.phonePlaybackLabel.textContent, '继续播放');
  assert.equal(s.dom.phonePlaybackButton.disabled, false);
});
test('ambiguous network failure reuses the same request id and explicit action', async () => {
  const s = fixture();
  s.post = async (path, body) => { s.calls.push({ path, body }); throw new Error('请求结果未确认'); };
  await s.controlPhonePlayback(); await s.controlPhonePlayback();
  assert.equal(s.calls[0].path, '/api/control/pause');
  assert.equal(s.calls[1].path, '/api/control/pause');
  assert.equal(s.calls[0].body.requestId, s.calls[1].body.requestId);
  assert.equal(s.dom.phonePlaybackStatus.textContent, '请求结果未确认');
  assert.equal(s.songControl.playbackControl.state, 'PLAYING');
});
test('a retry on another track gets a distinct id', async () => {
  const s = fixture();
  s.post = async (path, body) => { s.calls.push({ path, body }); throw new Error('network'); };
  await s.controlPhonePlayback();
  s.snapshot.track = { key: 'track-2' }; s.snapshot.trackGeneration++;
  await s.controlPhonePlayback();
  assert.notEqual(s.calls[0].body.requestId, s.calls[1].body.requestId);
});
test('definite validation failures allow a new request', async () => {
  const s = fixture();
  s.post = async (path, body) => { s.calls.push({ path, body }); throw Object.assign(new Error('手机状态变化'), { status: 409 }); };
  await s.controlPhonePlayback(); await s.controlPhonePlayback();
  assert.notEqual(s.calls[0].body.requestId, s.calls[1].body.requestId);
});
test('late responses from old account or server cannot overwrite state', async () => {
  for (const update of [s => { s.serverSessionId = 'server-2'; }, s => { s.account.user = { id: 'user-2' }; }]) {
    const s = fixture(); let finish;
    s.post = () => new Promise(resolve => { finish = resolve; });
    const pending = s.controlPhonePlayback(); update(s);
    finish({ songControl: { playbackControl: { available: true, state: 'PAUSED' } } });
    assert.equal(await pending, false);
    assert.equal(s.songControl.playbackControl.state, 'PLAYING');
  }
});
test('failed device confirmation is visible and allows an explicit retry', () => {
  const s = fixture('PAUSED');
  s.songControl.command = { action: 'resume', status: 'failed', message: '手机未确认继续播放', song: null };
  s.renderPhonePlayback();
  assert.equal(s.dom.phonePlaybackLabel.textContent, '继续播放');
  assert.equal(s.dom.phonePlaybackStatus.textContent, '手机未确认继续播放');
  assert.equal(s.dom.phonePlaybackButton.disabled, false);
});
test('disconnect or logout during pending command shows the blocking reason', () => {
  for (const update of [s => { s.serviceConnected = false; }, s => { s.protected = false; }]) {
    const s = fixture();
    s.songControl.command = { action: 'pause', status: 'sent', message: '等待手机确认暂停' };
    update(s); s.renderPhonePlayback();
    assert.equal(s.dom.phonePlaybackButton.disabled, true);
    assert.match(s.dom.phonePlaybackStatus.textContent, /未连接|登录/);
  }
});
(async () => {
  for (const [name, run] of tests) { await run(); process.stdout.write('ok ' + name + '\n'); }
  process.stdout.write(`${tests.length} playback UI tests passed\n`);
})().catch(error => { console.error(error); process.exitCode = 1; });
