/** Traces keep their timings; tokens in page and request addresses stay out. */
import * as Sentry from '@sentry/react';
import { afterEach, expect, it } from 'vitest';
import { cleanSpan, cleanTransaction, isPrivateUrl } from '../sentryPrivacy';

// The length of a Django reset token, in the worst case: letters only.
const TOKEN = `abcdef-${'abcdefab'.repeat(4)}`;

afterEach(() => Sentry.close());

it('sends timings and plain paths, not tokens or labels', async () => {
  const sent = [];
  window.history.replaceState(null, '', `/reset-password/MQ/${TOKEN}?t=${TOKEN}`);
  Sentry.init({
    dsn: 'https://key@sentry.example/1',
    tracesSampleRate: 1,
    beforeSendTransaction: cleanTransaction,
    beforeSendSpan: cleanSpan,
    transport: (options) => Sentry.createTransport(options, async ({ body }) => {
      sent.push(body);
      return {};
    }),
  });
  const child = (name, op, attributes = {}) => Sentry.startSpan({ name, op, attributes }, () => {});
  Sentry.startSpan({ name: `/reset-password/MQ/${TOKEN}`, op: 'pageload', attributes: { 'sentry.source': 'url', url: window.location.href } }, () => {
    child(`GET /api/invite/${TOKEN}/?q=${TOKEN}`, 'http.client', { url: `/${TOKEN}`, 'http.response.status_code': 404 });
    child(`https://app.example/x#${TOKEN}`, 'browser.request');
    child(`button[aria-label="Copy ${TOKEN}"]`, 'ui.interaction.click');
  });
  await Sentry.flush(1000);

  const body = sent.map(String).find((text) => text.includes('"type":"transaction"'));
  expect(body).not.toContain(TOKEN);
  const event = JSON.parse(body.split('\n')[2]);
  expect(event.transaction).toBe('/reset-password/*/*');
  expect(event.contexts.trace.op).toBe('pageload');
  expect(event.spans.map((span) => span.description)).toEqual(['GET /api/invite/*/', '/x', undefined]);
  expect(event.spans[0]).toMatchObject({ op: 'http.client', data: { 'http.response.status_code': 404 } });
  expect(event.spans[0].timestamp).toBeGreaterThanOrEqual(event.spans[0].start_timestamp);
});

it.each([
  ['', false],
  ['https://app.example/', false],
  ['https://app.example/settings/security', false],
  [`https://app.example/reset-password/MQ/${TOKEN}`, true],
  [`https://app.example/recovery/cancel?notice=${TOKEN}`, true],
  [`https://app.example/recovery/guardian-invite#${TOKEN}`, true],
])('knows whether %s may hold a token: %s', (url, expected) => {
  expect(isPrivateUrl(url)).toBe(expected);
});
