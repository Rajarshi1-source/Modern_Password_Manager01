/** Error reports carry only fields that cannot hold a secret. */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import axios, { AxiosError } from 'axios';
import { errorTracker, stackFrames } from '../errorTracker';

const SECRET = 'Sup3rSecret-Passw0rd!';
const sent = () => axios.post.mock.calls.map(([, body]) => body);

function failedRequest() {
  const error = new AxiosError('Request failed with status code 500', 'ERR_BAD_RESPONSE',
    { url: '/api/x/', data: JSON.stringify({ password: SECRET }), headers: { Authorization: SECRET } });
  error.response = { status: 500, data: { echoed: SECRET } };
  return error;
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(axios, 'post').mockResolvedValue({});
  vi.spyOn(errorTracker, 'originalConsoleError').mockImplementation(() => {});
  window.history.replaceState(null, '', `/reset-password/MQ/${SECRET}?t=${SECRET}`);
});

describe('what an error report sends', () => {
  it.each([
    ['a logged request error', () => console.error('Failed:', failedRequest())],
    ['a logged string and object', () => console.error(`Bad value ${SECRET}`, { password: SECRET })],
    ['a JSON.parse error', () => { try { JSON.parse(SECRET); } catch (e) { errorTracker.captureError(e, 'Vault'); } }],
    ['a multi-line message', () => errorTracker.captureError(new Error(`x\n    at ${SECRET} (a.js:1:2)`), 'Vault')],
    ['an API error', () => errorTracker.captureAPIError(failedRequest(), '/api/x/', { password: SECRET })],
    ['a validation error', () => errorTracker.captureValidationError('Too short', 'password', SECRET)],
    ['a component error', () => errorTracker.captureComponentError(new Error('x'), 'Form', { password: SECRET })],
    ['caller metadata', () => errorTracker.captureError(new Error('x'), 'Auth', { email: SECRET })],
    ['an unhandled rejection', () => window.dispatchEvent(
      Object.assign(new Event('unhandledrejection'), { reason: failedRequest() }))],
  ])('has no secret for %s', (_name, fail) => {
    errorTracker.setUserContext({ email: SECRET });
    fail();
    expect(sent()).toHaveLength(1);
    expect(JSON.stringify(sent())).not.toContain(SECRET);
    expect(Object.keys(sent()[0]).sort()).toEqual(['error', 'session', 'type']);
  });

  it('keeps no request or argument in the local log', () => {
    errorTracker.clearErrors();
    errorTracker.clearUserContext();
    window.history.replaceState(null, '', '/');
    console.error('Failed:', failedRequest());
    expect(JSON.stringify(errorTracker.getErrors())).not.toContain(SECRET);
  });

  it('still says what failed and where', () => {
    console.error('Failed:', failedRequest());
    expect(sent()[0].error).toMatchObject({ type: 'AxiosError', status: 500, context: 'ConsoleError', severity: 'warning' });
    expect(sent()[0].error.frames.join()).toMatch(/errorTracker\.privacy\.test/);
  });
});

it('does not take a message with an address for a Safari frame', () => {
  expect(stackFrames(new Error(`note ${SECRET}@https://a.b/x:1:2`)).join()).not.toContain(SECRET);
});

it('reads Chrome and Firefox frames, without URL queries or fragments', () => {
  const frames = (stack) => stackFrames({ message: 'boom', stack });
  expect(frames('Error: boom\n    at f (https://a.b/x.js?v=1:2:3)\n    at https://a.b/y#t:4:5'))
    .toEqual(['    at f (https://a.b/x.js:2:3)', '    at https://a.b/y:4:5']);
  expect(frames('f@https://a.b/x.js?v=1:2:3\n@https://a.b/y.js:4:5\n'))
    .toEqual(['f@https://a.b/x.js:2:3', '@https://a.b/y.js:4:5']);
  expect(stackFrames(undefined)).toEqual([]);
});

it.each([
  ['a query with a bracket', `at f (https://a.b/x.js?t=(${SECRET})z:2:3)`, 'at f (https://a.b/x.js:2:3)'],
  ['a Firefox query with a bracket', `f@https://a.b/x.js?t=${SECRET})z:2:3`, 'f@https://a.b/x.js:2:3'],
  ['a query that looks like a location', `at f (https://a.b/x.js?t=1:2)${SECRET}:2:3)`, 'at f (https://a.b/x.js:2:3)'],
  ['an eval frame', `at eval (eval at f (https://a.b/x.js?t=${SECRET}:2:3), <anonymous>:1:1)`,
    'at eval (eval at f (https://a.b/x.js:2:3), <anonymous>:1:1)'],
  ['a private method', `at A.#bar (https://a.b/x.js#${SECRET}:2:3)`, 'at A.#bar (https://a.b/x.js:2:3)'],
  ['a Firefox private method', `#bar@https://a.b/x.js?u=a@${SECRET}:2:3`, '#bar@https://a.b/x.js:2:3'],
  ['Safari top-level code', `global code@https://a.b/x.js?t=${SECRET}:2:3`, 'global code@https://a.b/x.js:2:3'],
  ['a nameless Firefox frame', `@https://a.b/x.js#a@${SECRET}:2:3`, '@https://a.b/x.js:2:3'],
])('removes the query or fragment from %s', (_name, line, expected) => {
  expect(stackFrames({ message: 'boom', stack: line })).toEqual([expected]);
});

it('never edits a frame that happens to contain the message', () => {
  const frame = 'f@https://a.b/x.js:2:3';
  for (const message of ['x', 'f', '3', '', frame.slice(0, 9)]) {
    expect(stackFrames({ message, stack: `${frame}\n` })).toEqual([frame]);
  }
  expect(stackFrames({ message: 'x', stack: 'Error: x\n    at x (https://a.b/x.js:2:3)' }))
    .toEqual(['    at x (https://a.b/x.js:2:3)']);
});

it.each([
  ['a nameless one-line message', `at ${SECRET}:1:2`, ''],
  ['a multi-line message', `x\n${SECRET}@a.js:1:2`, 'Error: '],
])('drops %s that looks like a frame', (_name, message, prefix) => {
  expect(stackFrames({ message, stack: `${prefix}${message}\n    at f (https://a.b/y.js:2:3)` }))
    .toEqual(['    at f (https://a.b/y.js:2:3)']);
});
