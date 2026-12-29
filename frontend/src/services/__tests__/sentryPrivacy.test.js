/** Sentry gets the kind of an error and where it happened, never what it says. */
import * as Sentry from '@sentry/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanBreadcrumb, cleanErrorEvent } from '../sentryPrivacy';

const SECRET = 'Sup3rSecret-Passw0rd!';
let sent;

beforeEach(() => {
  sent = [];
  window.history.replaceState(null, '', `/reset-password/MQ/${SECRET}?t=${SECRET}`);
  vi.spyOn(document, 'referrer', 'get').mockReturnValue(`https://app.example/?t=${SECRET}`);
  Sentry.init({
    dsn: 'https://key@sentry.example/1',
    beforeBreadcrumb: cleanBreadcrumb,
    beforeSend: cleanErrorEvent,
    transport: (options) => Sentry.createTransport(options, async ({ body }) => {
      sent.push(body);
      return {};
    }),
  });
});

afterEach(async () => {
  await Sentry.close();
  vi.restoreAllMocks();
});

const report = async (error, extra = {}) => {
  Sentry.withScope((scope) => {
    scope.setExtras(extra);
    Sentry.captureException(error);
  });
  await Sentry.flush(1000);
  const body = sent.map(String).find((text) => text.includes('"exception"'));
  return { body, event: JSON.parse(body.split('\n')[2]) };
};

describe('what an error sends to Sentry', () => {
  it.each([
    ['a message', () => new TypeError(`Bad value ${SECRET}`)],
    ['a message that looks like a frame', () => new Error(`x\n    at ${SECRET} (a.js:1:2)`)],
    ['a cause', () => new Error('x', { cause: new Error(SECRET) })],
    ['a thrown object', () => ({ password: SECRET })],
    ['a thrown string', () => SECRET],
  ])('has no secret from %s or the page', async (_name, make) => {
    const { body } = await report(make(), { url: window.location.href });
    expect(body).not.toContain(SECRET);
  });

  it.each([['object', { password: SECRET }], ['string', SECRET]])('says where a thrown %s was caught', async (_name, thrown) => {
    const { body, event } = await report(thrown);
    expect(body).not.toContain(SECRET);
    expect(event.exception.values[0].stacktrace.frames.at(-1).filename).toContain('sentryPrivacy.test.js');
  });

  it('still says what failed and where', async () => {
    const error = new TypeError('x');
    error.stack = 'TypeError: x\n    at save (https://app.example/a.js?t=1:20:7)';
    const { event } = await report(error, { componentStack: '\n    at Vault' });
    expect(event.exception.values[0]).toMatchObject({
      type: 'TypeError',
      stacktrace: { frames: [{ function: 'save', filename: 'https://app.example/a.js', lineno: 20, colno: 7 }] },
    });
    expect(event.extra).toEqual({ componentStack: '\n    at Vault' });
  });

  it('keeps the kind of each step before the error, not its text or address', async () => {
    Sentry.addBreadcrumb({ category: 'console', message: SECRET });
    Sentry.addBreadcrumb({ category: 'ui.click', message: `div[aria-label="${SECRET}"]` });
    Sentry.addBreadcrumb({ category: 'navigation', data: { from: `/a?t=${SECRET}`, to: '/b' } });
    Sentry.addBreadcrumb({ category: 'xhr', data: { method: 'GET', url: `/api/${SECRET}/`, status_code: 500 } });
    const { body, event } = await report(new Error('x'));
    expect(body).not.toContain(SECRET);
    const steps = event.breadcrumbs.map((step) => step.category);
    expect(steps).toEqual(expect.arrayContaining(['ui.click', 'navigation', 'xhr']));
    expect(steps).not.toContain('console');
    expect(event.breadcrumbs.find((step) => step.category === 'xhr').data).toEqual({ method: 'GET', status_code: 500 });
  });
});
