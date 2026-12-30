/**
 * What Sentry may receive. Errors: the same allowlist as the reports of errorTracker,
 * so no messages, page URLs or object contents. Traces: timings and cleaned paths.
 */
import { defaultStackParser } from '@sentry/react';
import { stackFrames } from './errorTracker';

const SPAN_FIELDS = [
  'trace_id', 'span_id', 'parent_span_id', 'segment_id', 'is_segment', 'op', 'origin', 'status',
  'start_timestamp', 'timestamp', 'exclusive_time', 'measurements',
];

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

const onlyUserAgent = (request) => ({ headers: { 'User-Agent': request?.headers?.['User-Agent'] } });

const withoutOrigin = (url) => url.replace(/^https?:\/\/[^/?#]*/, '');

/**
 * '/reset-password/MQ/d3x-9f' keeps only '/reset-password': other parts become a star,
 * because links carry tokens in the path, the query or the fragment. The length limit
 * catches a token of letters only: reset tokens have 39 characters, the others 43.
 */
export const cleanPath = (url) => withoutOrigin(url).replace(/[?#].*$/s, '')
  .split('/').map((part) => (/^[a-z_-]{0,30}$/.test(part) ? part : '*')).join('/');

/** Whether an address holds more than plain words, such as a token from an emailed link. */
export const isPrivateUrl = (url) => withoutOrigin(url) !== cleanPath(url);

/** Keeps the timings. Descriptions can quote labels, and data can hold whole URLs. */
export function cleanSpan({ description, data, ...span }) {
  const [, method = '', url] = description?.match(/^([A-Z]+ )?(\/.*|https?:.*)$/s) || [];
  return {
    ...Object.fromEntries(SPAN_FIELDS.map((field) => [field, span[field]])),
    description: url && method + cleanPath(url),
    data: Object.fromEntries(Object.entries(data || {}).filter(([, value]) => typeof value === 'number')),
  };
}

export function cleanTransaction(event) {
  return {
    ...event,
    transaction: cleanPath(event.transaction || ''),
    contexts: { trace: cleanSpan(event.contexts.trace) },
    user: undefined,
    extra: undefined,
    request: onlyUserAgent(event.request),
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
    request: onlyUserAgent(event.request),
  };
}
