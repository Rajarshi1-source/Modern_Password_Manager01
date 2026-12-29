/**
 * What Sentry may receive with an error: the same allowlist as the reports of
 * errorTracker, so no messages, page URLs or object contents.
 */
import { defaultStackParser } from '@sentry/react';
import { stackFrames } from './errorTracker';

/**
 * Keeps what kind of step it was. Console steps hold whatever was logged, such as an
 * Axios error with its request body, and click steps quote labels with vault item names.
 */
export function cleanBreadcrumb({ type, category, level, timestamp, data }) {
  if (category === 'console') return null;
  return {
    type, category, level, timestamp,
    data: { method: data?.method, status_code: data?.status_code },
  };
}

/** Sentry's own frames can come from lines of the message, so they are read again. */
export function cleanErrorEvent(event, hint) {
  const thrown = event.exception?.values?.at(-1);
  // A thrown object has no stack; Sentry's synthetic error then says where it was caught.
  const lines = [hint?.originalException, hint?.syntheticException].map(stackFrames).find((found) => found.length) || [];
  const frames = defaultStackParser(lines.join('\n'));
  return {
    ...event,
    message: undefined,
    logentry: undefined,
    transaction: undefined, // the page path
    user: undefined,
    exception: thrown && {
      values: [{ type: thrown.type, mechanism: thrown.mechanism, stacktrace: { frames } }],
    },
    extra: { componentStack: event.extra?.componentStack },
    request: { headers: { 'User-Agent': event.request?.headers?.['User-Agent'] } },
  };
}
