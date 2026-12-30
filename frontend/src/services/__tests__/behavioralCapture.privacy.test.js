/** The typing recorder must never hold or store what was typed. */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { BehavioralCaptureEngine } from '../behavioralCapture/BehavioralCaptureEngine';
import { KeystrokeDynamics } from '../behavioralCapture/KeystrokeDynamics';

const SECRET = 'Zq7!vK#x';
const OLD_KEY = 'behavioral_profile_data';

let recorder;

const field = (attributes) => {
  const input = Object.assign(document.createElement('input'), attributes);
  document.body.appendChild(input);
  return input;
};

const type = (element, text) => [...text].forEach((key) => {
  element.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }));
  element.dispatchEvent(new KeyboardEvent('keyup', { key, bubbles: true }));
});

/** Everything the recorder holds, Maps included. */
const dump = (value) => JSON.stringify(value, (_, v) => (v instanceof Map ? [...v] : v));

beforeEach(() => {
  recorder = new KeystrokeDynamics();
  recorder.attach();
});

afterEach(() => {
  recorder.detach();
  document.body.innerHTML = '';
  localStorage.clear();
});

describe('KeystrokeDynamics', () => {
  it.each([
    ['a password field', { type: 'password', name: 'password' }],
    ['a password field with an ordinary name', { type: 'password', name: 'username' }],
    ['a revealed password field', { type: 'text', name: 'password' }],
    ['a card number revealed before typing', { type: 'text', name: 'cardNumber' }],
    ['a security code revealed before typing', { type: 'text', name: 'cvv' }],
    ['a recovery key', { type: 'text', id: 'recovery-key' }],
    ['a field with no name, such as a two-factor code', { type: 'text' }],
  ])('records nothing from %s', (_, attributes) => {
    type(field(attributes), SECRET);

    expect(recorder.stats.totalKeys).toBe(0);
    expect(recorder.stats.pressDurations).toEqual([]);
    expect(recorder.stats.flightTimes).toEqual([]);
  });

  it('does not measure the time spent in a password field', () => {
    const username = field({ type: 'text', name: 'username' });
    type(username, 'a');
    type(field({ type: 'password' }), SECRET);
    type(username, 'b');

    expect(recorder.stats.totalKeys).toBe(2);
    expect(recorder.stats.flightTimes).toEqual([]);
  });

  it('records no Tab press that starts in one field and ends in another', () => {
    const username = field({ type: 'text', name: 'username' });
    const password = field({ type: 'password' });
    const send = (element, event) => element.dispatchEvent(
      new KeyboardEvent(event, { key: 'Tab', code: 'Tab', bubbles: true }),
    );
    send(username, 'keydown');
    send(password, 'keyup');
    expect(recorder.keyDownTimes.size).toBe(0);

    type(password, SECRET);
    send(password, 'keydown');
    send(username, 'keyup');
    expect(recorder.stats.totalKeys).toBe(0);
    expect(recorder.stats.pressDurations).toEqual([]);
  });

  it('keeps each recorded field separate', () => {
    const username = field({ type: 'text', name: 'username' });
    const url = field({ type: 'url', name: 'url' });
    const send = (element, event) => element.dispatchEvent(
      new KeyboardEvent(event, { key: 'Tab', code: 'Tab', bubbles: true }),
    );
    send(username, 'keydown');
    send(url, 'keyup');
    expect(recorder.stats.totalKeys).toBe(0);

    type(username, 'a');
    type(url, 'b');
    expect(recorder.stats.totalKeys).toBe(2);
    expect(recorder.stats.flightTimes).toEqual([]);

    type(url, 'c');
    expect(recorder.stats.flightTimes).toHaveLength(1);
  });

  it('pairs a capital letter when Shift is released first', () => {
    const username = field({ type: 'text', name: 'username' });
    const send = (event, key) => username.dispatchEvent(
      new KeyboardEvent(event, { key, code: 'KeyA', bubbles: true }),
    );
    send('keydown', 'A');
    send('keyup', 'a');

    expect(recorder.stats.pressDurations).toHaveLength(1);
    expect(recorder.keyDownTimes.size).toBe(0);
  });

  it('keeps timings but no letters from an ordinary field', async () => {
    const username = field({ type: 'text', name: 'username' });
    for (let i = 0; i < 6; i += 1) type(username, SECRET);
    const features = await recorder.getFeatures();

    expect(features.total_samples).toBe(SECRET.length * 6);
    expect(features.press_duration_mean).toBeGreaterThanOrEqual(0);
    expect(features.data_quality_score).toBeGreaterThan(0);

    const held = dump([features, recorder.stats, recorder]);
    for (let i = 1; i < SECRET.length; i += 1) {
      expect(held).not.toContain(SECRET.slice(i - 1, i + 1));
    }
    // No text values at all, in case a later feature stores single letters.
    expect(Object.values(features).filter((v) => typeof v !== 'number')).toEqual([]);
  });
});

describe('BehavioralCaptureEngine', () => {
  it('deletes the profile that older versions stored', () => {
    localStorage.setItem(OLD_KEY, JSON.stringify({ samples: [{ typing: { top_trigrams: ['Zq7'] } }] }));

    new BehavioralCaptureEngine({ autoStart: false });

    expect(localStorage.getItem(OLD_KEY)).toBeNull();
  });

  it('forgets the whole profile when cleared, as on sign-out', () => {
    const engine = new BehavioralCaptureEngine();
    engine.keystrokeDynamics.stats.totalKeys = 5;
    engine.semanticBehaviors.trackPasswordCopy();
    engine.clearProfile();

    expect(engine.keystrokeDynamics.stats.totalKeys).toBe(0);
    expect(engine.semanticBehaviors.stats.passwordCopies).toBe(0);
  });

  it('writes no profile to browser storage, not even when capture stops', async () => {
    const engine = new BehavioralCaptureEngine({ autoStart: false, enableAmbientIngest: false });
    // This collector throws today (it lacks _mean), which hides everything a
    // snapshot would save. Stub it so the test still holds once that is fixed.
    engine.semanticBehaviors.getFeatures = async () => ({});
    engine.startCapture();
    type(field({ type: 'text', name: 'username' }), SECRET);
    await engine.createSnapshot();
    engine.stopCapture();
    await new Promise((resolve) => { setTimeout(resolve, 0); });

    expect(engine.samples).toHaveLength(1);
    expect(localStorage).toHaveLength(0);
    expect(sessionStorage).toHaveLength(0);
  });
});
