import { readFile } from 'node:fs/promises';
import vm from 'node:vm';
import test from 'node:test';
import assert from 'node:assert/strict';

test('imported replay shortens inactive gaps and keeps video IDs out of card labels', async () => {
  const html = await readFile(new URL('../debug/pipeline-dashboard.html', import.meta.url), 'utf8');
  const elements = new Map([...html.matchAll(/id="([^"]+)"/g)].map(([, id]) => [id, {
    style: {}, classList: { add() {}, remove() {}, toggle() {} },
  }]));
  let frame;
  const context = vm.createContext({
    document: { getElementById: id => elements.get(id) }, window: {},
    requestAnimationFrame: callback => { frame = callback; },
    performance: { now: () => 0 },
  });
  for (const [, file] of html.matchAll(/<script src="([^"]+)"/g)) {
    vm.runInContext(await readFile(new URL('../debug/' + file, import.meta.url), 'utf8'), context);
  }
  const id = '7709839847650123456:export';
  const events = [
    { t: 0, video: id, stage: 'feed', state: 'done' },
    { t: 90, video: id, stage: 'captions', state: 'done' },
    { t: 7200, video: 'second', stage: 'feed', state: 'done' },
    { t: 7208, video: 'second', stage: 'captions', state: 'done' },
  ];
  await elements.get('import').onchange({
    target: { files: [{ text: async () => JSON.stringify(events) }] },
  });
  frame(0);
  assert.equal(elements.get('sSeen').textContent, 2);
  assert.equal(elements.get('clock').textContent, '1m 40s');
  const grid = elements.get('grid').innerHTML;
  assert.match(grid, /title="7709839847650123456:export"/);
  assert.match(grid, /class="t"[^>]*>Video 1</);
  assert.doesNotMatch(grid, /class="t"[^>]*>[^<]*7709839847650123456/);
});


test('extension opens in Live and Reset clears the worker history', async () => {
  const html = await readFile(new URL('../debug/pipeline-dashboard.html', import.meta.url), 'utf8');
  const elements = new Map([...html.matchAll(/id="([^"]+)"/g)].map(([, id]) => [id, {
    style: {}, classList: { add() {}, remove() {}, toggle() {} },
  }]));
  const frames = [];
  const ports = [];
  const runtime = {
    id: 'test-extension',
    connect() {
      const port = { onMessage: { addListener(fn) { port.receive = fn; } },
        onDisconnect: { addListener(fn) { port.close = fn; } }, disconnect() { port.close(); }, postMessage(message) { port.sent = message; } };
      ports.push(port);
      return port;
    },
    async sendMessage() { return { ok: true, settings: { enableDashboardEvents: true } }; },
  };
  let writes = 0;
  let grid = '';
  Object.defineProperty(elements.get('grid'), 'innerHTML', {
    set(value) { grid = value; writes++; },
  });
  const context = vm.createContext({
    chrome: { runtime }, document: { getElementById: id => elements.get(id) }, window: {},
    requestAnimationFrame: callback => { frames.push(callback); return frames.length; },
    performance: { now: () => 0 }, setTimeout, clearTimeout,
  });
  for (const [, file] of html.matchAll(/<script src="([^"]+)"/g)) {
    vm.runInContext(await readFile(new URL('../debug/' + file, import.meta.url), 'utf8'), context);
  }
  assert.equal(elements.get('liveCtl').style.display, 'flex');
  assert.doesNotMatch(html.match(/<section class="ctl" id="replayCtl">[\s\S]*?<\/section>/)[0], /id="restart"/);
  ports[0].receive([
    { t: 0, video: '1', stage: 'feed', state: 'done' },
    { t: 1, video: '1', stage: 'analysis', state: 'done', note: 'Assessment: Assessment inconclusive' },
  ]);
  frames.shift()(0);
  assert.equal(frames.length, 0);
  assert.equal(writes, 1);
  assert.match(grid, /Assessment inconclusive/);
  assert.doesNotMatch(grid, /No badge/);
  ports[0].receive([{ t: 2, video: '1', stage: 'badge', state: 'nobadge' }]);
  frames.shift()(0);
  assert.match(grid, /Assessment inconclusive[\s\S]*No badge/);
  assert.equal(frames.length, 0);
  assert.equal(elements.get('restart').textContent, 'Reset');
  elements.get('restart').onclick();
  assert.equal(ports.length, 1);
  assert.equal(ports[0].sent.type, 'reset');
  frames.shift()(0);
  assert.equal(elements.get('sSeen').textContent, 0);
  ports[0].receive({ reset: [{ t: 0, video: '2', stage: 'feed', state: 'done' }] });
  frames.shift()(0);
  assert.equal(elements.get('sSeen').textContent, 1);
  ports[0].close();
  elements.get('restart').onclick();
  assert.equal(ports.length, 2);
});
