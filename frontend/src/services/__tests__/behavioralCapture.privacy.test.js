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
    ['a password field', { type: 'password' }],
    ['a revealed password field', { type: 'text', name: 'password' }],
    ['a one-time code', { type: 'text', autocomplete: 'one-time-code' }],
    ['a card security code', { type: 'text', autocomplete: 'cc-csc' }],
  ])('records nothing from %s', (_, attributes) => {
    type(field(attributes), SECRET);

    expect(recorder.stats.totalKeys).toBe(0);
    expect(recorder.stats.pressDurations).toEqual([]);
    expect(recorder.stats.flightTimes).toEqual([]);
  });

  it('keeps ignoring a password field after "show password"', () => {
    const input = field({ type: 'password' });
    type(input, 'a');
    input.type = 'text';
    type(input, SECRET);

    expect(recorder.stats.totalKeys).toBe(0);
  });

  it('does not measure the time spent in a password field', () => {
    const notes = field({ type: 'text' });
    type(notes, 'a');
    type(field({ type: 'password' }), SECRET);
    type(notes, 'b');

    expect(recorder.stats.totalKeys).toBe(2);
    expect(recorder.stats.flightTimes).toEqual([]);
  });

  it('keeps timings but no letters from an ordinary field', async () => {
    const notes = field({ type: 'text' });
    for (let i = 0; i < 6; i += 1) type(notes, SECRET);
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
    type(field({ type: 'text' }), SECRET);
    await engine.createSnapshot();
    engine.stopCapture();
    await new Promise((resolve) => { setTimeout(resolve, 0); });

    expect(engine.samples).toHaveLength(1);
    expect(localStorage).toHaveLength(0);
    expect(sessionStorage).toHaveLength(0);
  });
});
