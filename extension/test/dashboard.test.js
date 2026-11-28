import test from 'node:test';
import assert from 'node:assert/strict';
import '../debug/dashboard-events.js';
const { parseEvents } = globalThis.TrustikDashboardEvents;
import { createDashboardBus } from '../core/dashboard-bus.js';

test('rejects invalid imported events', () => {
  assert.throws(() => parseEvents('[{"t":0,"video":"1","stage":"unknown","state":"done"}]'));
  assert.throws(() => parseEvents('[{"t":0,"video":"1","stage":"badge","state":"done"}]'));
  assert.equal(parseEvents('[{"t":0,"video":"1","stage":"feed","state":"done"}]').length, 1);
});

test('rejects private fields and HTTP strings', () => {
  const event = { t: 0, video: '1', stage: 'feed', state: 'done' };
  for (const field of ['url', 'token', 'key', 'transcript', 'text']) {
    assert.throws(() => parseEvents(JSON.stringify([{ ...event, [field]: 'private' }])));
  }
  assert.throws(() => parseEvents(JSON.stringify([{ ...event, note: 'https://example.com' }])));
  const bus = createDashboardBus({ enabled: () => true });
  bus.emit('1', 'feed', 'done', 'https://example.com');
  assert.deepEqual(bus.events(), []);
});

test('skip preserves running extract and suppresses downstream starts', () => {
  const bus = createDashboardBus({ enabled: () => true });
  bus.emit('1:1', 'extract', 'running');
  bus.skip('1:1');
  bus.emit('1:1', 'serper', 'running');
  bus.emit('1:1', 'extract', 'done');
  assert.deepEqual(bus.events().map(({ stage, state }) => [stage, state]), [
    ['extract', 'running'], ['visit', 'skipped'], ['extract', 'done'],
    ...['serper', 'fetch', 'crawl', 'analysis', 'badge'].map(stage => [stage, 'skipped']),
  ]);
  bus.emit('1:2', 'extract', 'running');
  assert.equal(bus.events().at(-1).video, '1:2');
});

test('dashboard bus is off by default', () => {
  const bus = createDashboardBus();
  bus.emit('1', 'feed', 'done');
  assert.deepEqual(bus.events(), []);
});


test('late polling preserves the skip boundary until all in-flight searches finish', () => {
  const bus = createDashboardBus({ enabled: () => true });
  bus.emit('v:1', 'extract', 'queued');
  bus.observe('v:1');
  bus.skip('v:1');
  for (const [stage, state] of [
    ['extract', 'running'], ['extract', 'done'],
    ['serper', 'running'], ['serper', 'running'], ['visit', 'skipped'],
    ['serper', 'done'], ['serper', 'done'],
  ]) bus.serverStage('v:1', stage, state);
  const events = bus.events();
  const afterSkip = events.slice(events.findIndex(event => event.stage === 'visit') + 1);
  assert.deepEqual(afterSkip.map(event => event.state), ['done', 'done', 'skipped', 'skipped', 'skipped', 'skipped']);
});

test('replay reads the dashboard export without importing raw records', () => {
  const event = { t: 2.125, video: '1', stage: 'extract', state: 'running' };
  const saved = { format: 'trustik-dashboard-v1', records: [{ transcript: 'private' }], events: [event] };
  assert.deepEqual(parseEvents(JSON.stringify(saved)), [event]);
  assert.throws(() => parseEvents(JSON.stringify({ ...saved, events: [{ ...event, url: 'private' }] })));
});

test('late backend observations retain source times and badge decision time', () => {
  let time = 100;
  const bus = createDashboardBus({ enabled: () => true, clock: () => time });
  bus.emit('1', 'feed', 'done');
  bus.observe('1');
  time = 106;
  bus.emit('1', 'badge', 'nobadge');
  time = 120;
  bus.serverStage('1', 'extract', 'running', 101.125);
  bus.serverStage('1', 'extract', 'done', 105.375);
  bus.serverStage('1', null, null);
  assert.deepEqual(bus.events().map(({ t }) => t), [0, 1.125, 5.375, 6]);
});

test('a new feed drops old rows and late events; a manual reset lets running work reappear', () => {
  let time = 100;
  const bus = createDashboardBus({ enabled: () => true, clock: () => time });
  bus.emit('1:preload', 'feed', 'done');
  bus.emit('1:preload', 'extract', 'running');
  bus.emit('2:preload', 'feed', 'done');
  bus.reset({ newFeed: true });
  bus.emit('1:preload', 'extract', 'done');
  assert.deepEqual(bus.snapshot(), { start: undefined, events: [] });
  time = 500;
  bus.emit('1:preload', 'feed', 'done');
  bus.emit('1:preload', 'extract', 'running');
  assert.deepEqual(bus.events().map(({ t, stage }) => [t, stage]), [[0, 'feed'], [0, 'extract']]);
  bus.reset();
  bus.emit('1:preload', 'extract', 'done');
  assert.deepEqual(bus.events().map(({ stage }) => stage), ['extract']);
});
