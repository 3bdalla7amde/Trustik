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

