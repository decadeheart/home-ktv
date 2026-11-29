'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname + '/../ktv_sync/static/app.js', 'utf8');
const start = source.indexOf('  function resetRandomSong()');
const end = source.indexOf('  function searchPlaybackSong(', start);
assert(start >= 0 && end > start, 'random song UI function boundaries must exist');
const functions = source.slice(start, end);
const firstSong = { id: 'a'.repeat(64), songId: '1234567', title: '晴天', artist: '周杰伦', album: '叶惠美', durationMs: 269000 };
const secondSong = { id: 'b'.repeat(64), songId: '7654321', title: '旅行的意义', artist: '陈绮贞', album: '华丽的冒险', durationMs: 256000 };

function fixture() {
  function node() {
    const classes = new Set();
    return { hidden: false, disabled: false, textContent: '', attrs: {}, children: [], scrolled: 0, classes,
      setAttribute(name, value) { this.attrs[name] = value; },
      replaceChildren(...children) { this.children = children; },
      scrollIntoView() { this.scrolled++; },
      classList: { add(name) { classes.add(name); }, remove(name) { classes.delete(name); } },
    };
  }
  const dom = Object.fromEntries(['randomSongPick', 'randomSongPickLabel', 'randomSongStatus', 'randomSongResult',
    'randomSongDetails', 'randomSongChoose', 'accountCard'].map(name => [name, node()]));
  const scope = {
    dom, URLSearchParams, randomSongEpoch: 0, randomSongPending: false, randomSongItem: null, randomSongPreviousId: null,
    serverSessionId: 'server-1', pendingSongAdds: new Map(), songControl: { queue: [{ id: 'existing-song' }] },
    playbackHistoryQuery: 'only this artist', playbackHistorySort: 'recent', playbackHistoryOffset: 300,
    allowed: true, calls: [], added: [], played: [], searched: [], tabs: [], toasts: [],
    finite: Number.isFinite, errorMessage: error => error.message,
    canUseProtectedActions: () => scope.allowed,
    accountGateMessage: () => '请先登录 Google 账号',
    showToast: text => scope.toasts.push(text), selectSongTab: tab => scope.tabs.push(tab),
    songDetails: item => ({ renderedTitle: item.title, renderedArtist: item.artist }),
    searchPlaybackSong: item => scope.searched.push(item),
    addSong: async song => { scope.added.push(song); return true; },
    playSong: async song => { scope.played.push(song); return true; },
    request: async (...args) => { scope.calls.push(args); return { item: firstSong, total: 217 }; },
  };
  vm.createContext(scope); vm.runInContext(functions, scope);
  scope.resetRandomSong();
  return scope;
}

const tests = [];
const test = (name, run) => tests.push([name, run]);

test('picking uses one read-only full-history request and does not add or play the song', async () => {
  const s = fixture(), queueBefore = JSON.stringify(s.songControl.queue);
  await s.pickRandomSong();
  assert.deepEqual(s.calls, [['/api/playback-history/random']]);
  assert.equal(s.added.length, 0); assert.equal(s.played.length, 0);
  assert.equal(JSON.stringify(s.songControl.queue), queueBefore);
  assert.equal(s.randomSongItem, firstSong);
  assert.equal(s.dom.randomSongResult.hidden, false);
  assert.equal(s.dom.randomSongDetails.children[0].renderedTitle, firstSong.title);
  assert.match(s.dom.randomSongStatus.textContent, /217 首播放历史/);
  assert.equal(s.dom.randomSongPickLabel.textContent, '再抽一首');
});

test('rapid repeat taps make only one request while the selection is pending', async () => {
  const s = fixture(); let finish;
  s.request = (...args) => { s.calls.push(args); return new Promise(resolve => { finish = resolve; }); };
  const pending = s.pickRandomSong();
  assert.equal(s.randomSongPending, true); assert.equal(s.dom.randomSongPick.disabled, true);
  assert.equal(s.dom.randomSongPick.attrs['aria-busy'], 'true');
  assert.equal(s.dom.randomSongChoose.disabled, true);
  await s.pickRandomSong(); s.chooseRandomSong();
  assert.equal(s.calls.length, 1); assert.equal(s.added.length, 0);
  finish({ item: firstSong, total: 217 }); await pending;
  assert.equal(s.randomSongPending, false); assert.equal(s.dom.randomSongPick.disabled, false);
  assert.equal(s.dom.randomSongPick.attrs['aria-busy'], 'false');
});

test('a second pick excludes the previous history identity, independently of search, sort, or pagination', async () => {
  const s = fixture(); await s.pickRandomSong();
  s.request = async (...args) => { s.calls.push(args); return { item: secondSong, total: 217 }; };
  await s.pickRandomSong();
  const path = s.calls[1][0];
  assert.equal(path, '/api/playback-history/random?exclude=' + firstSong.id);
  assert(!path.includes(firstSong.songId)); assert(!path.includes('query=')); assert(!path.includes('sort=')); assert(!path.includes('offset='));
  assert.equal(s.randomSongPreviousId, secondSong.id);
});

test('an empty history has an actionable message and leaves another attempt available', async () => {
  const s = fixture(); s.request = async () => ({ item: null, total: 0 });
  await s.pickRandomSong();
  assert.equal(s.randomSongItem, null); assert.equal(s.dom.randomSongResult.hidden, true);
  assert.match(s.dom.randomSongStatus.textContent, /还没有播放历史/);
  assert.equal(s.dom.randomSongStatus.classes.has('is-error'), false);
  assert.equal(s.dom.randomSongPick.disabled, false); assert.equal(s.dom.randomSongChoose.disabled, true);
  s.request = async () => ({ item: secondSong, total: 1 }); await s.pickRandomSong();
  assert.equal(s.randomSongItem, secondSong); assert.equal(s.dom.randomSongResult.hidden, false);
});

test('request failures and malformed records show errors and allow a successful retry', async () => {
  for (const failure of [Object.assign(new Error('missing'), { status: 404 }), new Error('网络连接中断'),
    { item: { ...firstSong, id: 'not-a-history-id' }, total: 2 }, { item: { ...firstSong, title: '' }, total: 2 }]) {
    const s = fixture();
    s.request = async () => { if (failure instanceof Error) throw failure; return failure; };
    await s.pickRandomSong();
    assert.equal(s.randomSongItem, null); assert.equal(s.dom.randomSongResult.hidden, true);
    assert.equal(s.dom.randomSongStatus.classes.has('is-error'), true);
    assert.equal(s.dom.randomSongPick.disabled, false); assert.equal(s.randomSongPending, false);
    if (failure.status === 404) assert.match(s.dom.randomSongStatus.textContent, /随机选歌暂时不可用/);
    s.request = async () => ({ item: firstSong, total: 2 }); await s.pickRandomSong();
    assert.equal(s.randomSongItem, firstSong); assert.equal(s.dom.randomSongStatus.classes.has('is-error'), false);
  }
});

test('a late response from a different server cannot reveal or select an old song', async () => {
  const s = fixture(); let finish;
  s.request = () => new Promise(resolve => { finish = resolve; });
  const pending = s.pickRandomSong(); s.serverSessionId = 'server-2';
  finish({ item: firstSong, total: 217 }); await pending;
  assert.equal(s.randomSongItem, null); assert.equal(s.dom.randomSongResult.hidden, true);
  assert.equal(s.randomSongPreviousId, null); assert.equal(s.dom.randomSongDetails.children.length, 0);
  assert.equal(s.added.length, 0);
});

test('reset invalidates old success and error responses without unlocking a newer pending selection', async () => {
  for (const oldError of [false, true]) {
    const s = fixture(); const pendingRequests = [];
    s.request = () => new Promise((resolve, reject) => { pendingRequests.push({ resolve, reject }); });
    const old = s.pickRandomSong(); s.resetRandomSong();
    assert.equal(s.dom.randomSongStatus.hidden, true); assert.equal(s.randomSongPreviousId, null);
    const recent = s.pickRandomSong();
    if (oldError) pendingRequests[0].reject(new Error('old failure'));
    else pendingRequests[0].resolve({ item: firstSong, total: 217 });
    await old;
    assert.equal(s.randomSongPending, true); assert.equal(s.dom.randomSongPick.disabled, true);
    assert.equal(s.randomSongItem, null); assert.equal(s.dom.randomSongStatus.classes.has('is-error'), false);
    pendingRequests[1].resolve({ item: secondSong, total: 217 }); await recent;
    assert.equal(s.randomSongItem, secondSong); assert.equal(s.randomSongPending, false);
  }
});

test('only explicit confirmation adds a valid provider song, without starting playback', async () => {
  const s = fixture(); await s.pickRandomSong();
  assert.equal(s.added.length, 0); assert.equal(s.dom.randomSongChoose.disabled, false);
  assert.equal(s.dom.randomSongChoose.textContent, '就唱这首 · 加入歌单');
  s.chooseRandomSong();
  assert.deepEqual({ ...s.added[0] }, { id: firstSong.songId, title: firstSong.title, artist: firstSong.artist,
    album: firstSong.album, durationMs: firstSong.durationMs });
  assert.equal(s.played.length, 0); assert.equal(s.searched.length, 0);
});

test('missing or invalid provider ids lead to version search rather than adding an unplayable record', async () => {
  for (const songId of [undefined, '', '0', 'provider:123', '12345678901234567']) {
    const s = fixture(), item = { ...firstSong, songId };
    s.request = async () => ({ item, total: 1 }); await s.pickRandomSong();
    assert.equal(s.dom.randomSongChoose.textContent, '搜索这首 · 选择版本');
    assert.equal(s.dom.randomSongChoose.disabled, false); s.chooseRandomSong();
    assert.equal(s.searched[0], item); assert.equal(s.added.length, 0); assert.equal(s.played.length, 0);
  }
});

test('anonymous users can pick but confirmation opens the login gate without adding or playing', async () => {
  const s = fixture(); s.allowed = false; await s.pickRandomSong();
  assert.equal(s.dom.randomSongChoose.textContent, '登录后点这首');
  assert.equal(s.dom.randomSongChoose.disabled, false); s.chooseRandomSong();
  assert.deepEqual(s.tabs, ['search']); assert.match(s.toasts[0], /登录/);
  assert.equal(s.dom.accountCard.scrolled, 1); assert.equal(s.added.length, 0); assert.equal(s.played.length, 0);
});

test('pending and already-queued selections expose the existing queue state and disable duplicate confirmation', async () => {
  const s = fixture(); await s.pickRandomSong();
  s.pendingSongAdds.set(firstSong.songId, {}); s.renderRandomSongActions();
  assert.equal(s.dom.randomSongChoose.textContent, '加入中…'); assert.equal(s.dom.randomSongChoose.disabled, true);
  assert.equal(s.dom.randomSongPick.disabled, true);
  s.pendingSongAdds.clear(); s.songControl.queue.push({ id: firstSong.songId }); s.renderRandomSongActions();
  assert.equal(s.dom.randomSongChoose.textContent, '已在歌单'); assert.equal(s.dom.randomSongChoose.disabled, true);
  assert.equal(s.dom.randomSongPick.disabled, false);
});

(async () => {
  for (const [name, run] of tests) { await run(); process.stdout.write('ok ' + name + '\n'); }
  process.stdout.write(`${tests.length} random song UI tests passed\n`);
})().catch(error => { console.error(error); process.exitCode = 1; });
