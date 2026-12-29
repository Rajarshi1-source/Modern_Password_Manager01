import { describe, expect, it } from 'vitest';
import { estimatePasswordStrength } from '../passwordStrength';

describe('estimatePasswordStrength (real zxcvbn)', () => {
  it.each([
    ['password', 'very_weak'],
    ['Password123!', 'very_weak'],
    ['19900112', 'very_weak'],
    ['Summer2024!', 'weak'],
    ['xK9#mQ2$vL7&', 'strong'],
    ['correct horse battery staple', 'very_strong'],
  ])('rates %s as %s', async (password, strength) => {
    expect((await estimatePasswordStrength(password)).strength).toBe(strength);
  });

  it('gives advice that fits the weakness, and none for a strong password', async () => {
    const date = await estimatePasswordStrength('19900112');
    expect(date.features.contains_common_patterns).toBe(true);
    expect(date.recommendations.join()).toMatch(/dates/);
    expect((await estimatePasswordStrength('Password123!')).recommendations.join()).toMatch(/common words/);
    expect((await estimatePasswordStrength('correct horse battery staple')).recommendations).toEqual([]);
  });
});
