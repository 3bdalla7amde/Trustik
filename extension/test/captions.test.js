import test from 'node:test';
import assert from 'node:assert/strict';
import { createNativeCaptions, pickTrack, hostAllowed } from '../extractors/native-captions.js';
import { VTT } from './_helpers.js';

const video = { metadata: { caption_tracks: [{ language: 'eng-US' }] } };
const track = (o = {}) => ({ language: 'eng-US', source: 'ASR', format: 'webvtt', url: 'https://v16.tiktokcdn.com/c/1.vtt', ...o });
const ctx = (tracks, extra = {}) => ({ getUrls: () => tracks, getSettings: () => ({ preferredLanguages: [] }), signal: new AbortController().signal, ...extra });
const make = (fetchImpl, o = {}) => createNativeCaptions({ fetchImpl, sleepImpl: async () => {}, baseBackoffMs: 1, ...o });

test('hostAllowed matches suffixes exactly, not substrings', () => {
  assert.ok(hostAllowed('v16.tiktokcdn.com'));
  assert.ok(hostAllowed('tiktok.com'));
  assert.ok(!hostAllowed('eviltiktok.com'));
  assert.ok(!hostAllowed('tiktok.com.evil.example'));
  assert.ok(!hostAllowed('127.0.0.1'));
});

test('pickTrack: preference is strict (no silent wrong-language pick); default avoids MT', () => {
  const tracks = [track({ language: 'fra-FR', source: 'MT' }), track({ language: 'eng-US', source: 'ASR' })];
  assert.equal(pickTrack(tracks, ['ara']), null);
  assert.equal(pickTrack(tracks, ['eng']).language, 'eng-US');
  assert.equal(pickTrack(tracks, []).language, 'eng-US');
  assert.equal(pickTrack([], []), null);
});

test('no tracks: none with an honest reason', async () => {
  const e = make(async () => { throw new Error('no fetch expected'); });
  assert.deepEqual(await e.run({ metadata: { caption_tracks: [] } }, ctx([])), { outcome: 'none', reason: 'no_caption_track' });
  assert.equal((await e.run(video, ctx([]))).reason, 'caption_urls_unavailable');
});

test('disallowed host fails fast without fetching', async () => {
  let fetched = false;
  const e = make(async () => { fetched = true; return new Response(VTT); });
  const r = await e.run(video, ctx([track({ url: 'https://cdn.example.net/x.vtt' })]));
  assert.equal(r.outcome, 'failed');
  assert.equal(r.reason, 'host_not_allowed:cdn.example.net');
  assert.ok(!fetched);
});

test('success returns a complete native transcript', async () => {
  const r = await make(async () => new Response(VTT)).run(video, ctx([track()]));
  assert.equal(r.outcome, 'ok');
  assert.equal(r.transcript.text, 'Hello example world. Second line here.');
  assert.equal(r.transcript.completeness, 'complete');
  assert.equal(r.transcript.language, 'eng-US');
});

test('an HTTP partial caption response reports truncated even if it parses', async () => {
  for (const init of [{ status: 206 }, { headers: { 'Content-Range': 'bytes 0-20/100' } }]) {
    const result = await make(async () => new Response(VTT, init)).run(video, ctx([track()]));
    assert.equal(result.outcome, 'ok');
    assert.equal(result.transcript.completeness, 'truncated');
  }
});

test('salvaged caption text has unknown completeness when the structure is incomplete', async () => {
  for (const raw of [VTT.replace('WEBVTT\n\n', ''), `${VTT}\n00:00:05.000 -->`,
    JSON.stringify({ captions: [{ text: 'First cue', start_time: 0, end_time: 1000 }, { text: 'Second cue' }] }),
  ]) {
    const result = await make(async () => new Response(raw)).run(video, ctx([track()]));
    assert.equal(result.outcome, 'ok');
    assert.equal(result.transcript.completeness, 'unknown');
  }
});

test('403 is final (no retry); empty file is none; unparsable is failed', async () => {
  let n = 0;
  assert.equal((await make(async () => { n++; return new Response('', { status: 403 }); }).run(video, ctx([track()]))).reason, 'http_403');
  assert.equal(n, 1);
  assert.equal((await make(async () => new Response('WEBVTT\n\n')).run(video, ctx([track()]))).reason, 'caption_empty');
  assert.equal((await make(async () => new Response('{bad json')).run(video, ctx([track()]))).reason, 'caption_parse_error');
});

test('429/5xx are retried with backoff then succeed; persistent failure gives up after maxAttempts', async () => {
  let n = 0;
  const r = await make(async () => (++n < 3 ? new Response('', { status: 429, headers: { 'Retry-After': '0' } }) : new Response(VTT))).run(video, ctx([track()]));
  assert.equal(r.outcome, 'ok');
  assert.equal(n, 3);
  let m = 0;
  const f = await make(async () => { m++; return new Response('', { status: 500 }); }).run(video, ctx([track()]));
  assert.equal(f.outcome, 'failed');
  assert.equal(f.reason, 'http_500');
  assert.equal(m, 3);
});
