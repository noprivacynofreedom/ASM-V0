import test from 'node:test';
import assert from 'node:assert/strict';
import { timeAgo } from './timeAgo.ts';

const NOW = Date.parse('2026-12-01T12:00:00Z');
const back = (seconds: number) => NOW - seconds * 1000;

test('counts in the largest whole unit', () => {
  assert.equal(timeAgo(back(0), NOW), '0s ago');
  assert.equal(timeAgo(back(59), NOW), '59s ago');
  assert.equal(timeAgo(back(60), NOW), '1m ago');
  assert.equal(timeAgo(back(3599), NOW), '59m ago');
  assert.equal(timeAgo(back(3600), NOW), '1h ago');
  assert.equal(timeAgo(back(86399), NOW), '23h ago');
  assert.equal(timeAgo(back(86400 * 3), NOW), '3d ago');
});

test('reads an ISO time', () => {
  assert.equal(timeAgo('2026-12-01T11:55:00Z', NOW), '5m ago');
});

test('a time just ahead of this clock is not negative', () => {
  assert.equal(timeAgo(back(-5), NOW), '0s ago');
});

test('no time or an unreadable time gives nothing', () => {
  // 9e15 is past the last date JavaScript can hold: toISOString would throw on it.
  for (const value of [null, undefined, 0, '', 'not a time', 9e15, Number.NaN]) assert.equal(timeAgo(value, NOW), '');
});
