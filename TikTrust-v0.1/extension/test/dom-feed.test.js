import test from 'node:test';
import assert from 'node:assert/strict';
import '../capture/feed-core.js';
import { rawItem } from './_helpers.js';

test('rendered feed recovery reads only the item owned by the card', () => {
  const item = rawItem(1);
  const unrelated = rawItem(99);
  const card = {
    __reactFiber$test: {
      memoizedProps: { item },
      return: { memoizedProps: { unrelatedRecommendations: [unrelated] } },
    },
    getAttribute: () => '0',
    querySelector: selector => selector.startsWith('a[') ? { getAttribute: () => '/@example_user' } : null,
  };
  const found = globalThis.TTFeedCore.itemsForCard(card, globalThis.TTFeedCore.unwrapItem);
  assert.equal(found.id, item.id);
  assert.equal(found.tracks.length, 1);
  card.__reactFiber$test.memoizedProps = { item: unrelated };
  card.__reactFiber$test.return = null;
  card.querySelector = selector => selector.startsWith('a[') ? { getAttribute: () => '/@different_creator' } : null;
  assert.equal(globalThis.TTFeedCore.itemsForCard(card, globalThis.TTFeedCore.unwrapItem), null);
});

test('rendered creator links with language query parameters still match', () => {
  const item = rawItem(4);
  const card = {
    __reactProps$test: { item },
    getAttribute: () => '0',
    querySelector: selector => selector.startsWith('a[') ? { getAttribute: () => '/@example_user?lang=en' } : null,
  };
  assert.equal(globalThis.TTFeedCore.itemsForCard(card, globalThis.TTFeedCore.unwrapItem).id, item.id);
});

test('rendered ordered lists preserve wrapped first items and match cover renditions', () => {
  const item = rawItem(5);
  item.video.cover = 'https://p16.tiktokcdn.com/object/cover~resize.jpeg?token=synthetic';
  const card = {
    __reactProps$test: { itemList: [{ itemStruct: item }, { itemStruct: rawItem(6) }] },
    getAttribute: () => '0',
    querySelector: selector => selector.startsWith('a[')
      ? { getAttribute: () => '/@example_user?lang=en' }
      : selector === 'img[alt]'
        ? { getAttribute: () => 'https://p19.tiktokcdn.com/object/cover~crop.webp' }
        : null,
  };
  assert.equal(globalThis.TTFeedCore.itemsForCard(card, globalThis.TTFeedCore.unwrapItem).id, item.id);
  card.querySelector = selector => selector === 'img[alt]'
    ? { getAttribute: () => 'https://p19.tiktokcdn.com/object/another-cover~crop.webp' }
    : null;
  assert.equal(globalThis.TTFeedCore.itemsForCard(card, globalThis.TTFeedCore.unwrapItem), null);
});

test('preloaded primary list is recovered even when its first card cannot be matched by cover', () => {
  const items = Array.from({ length: 4 }, (_, i) => rawItem(i + 20));
  const card = {
    __reactFiber$test: { memoizedProps: { itemList: items.map(item => ({ video: item })) } },
    getAttribute: () => '0',
    querySelector: () => null,
  };
  const recovered = TTFeedCore.primaryItemsForCard(card);
  assert.deepEqual(recovered.map(item => item.id), items.map(item => item.id));
  assert.deepEqual(recovered.map(item => item.index), [0, 1, 2, 3]);
  assert.ok(recovered.every(item => item.tracks.length === 1));
});

test('preload recovery ignores unrelated arrays on ancestor components', () => {
  const card = { __reactProps$test: { recommendations: [rawItem(99)] } };
  assert.deepEqual(TTFeedCore.primaryItemsForCard(card), []);
});
