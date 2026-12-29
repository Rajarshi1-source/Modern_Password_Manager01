import { loadDefaultEstimator } from './adaptive/adaptiveFeatures';

// Upper bounds, in powers of ten of the guesses an attacker needs. Stricter than
// zxcvbn's own bands, which end at 10^10: a stolen vault envelope can be guessed
// offline, where only Argon2id slows each guess down.
const BANDS = [[6, 'very_weak'], [8, 'weak'], [10, 'moderate'], [14, 'strong'], [Infinity, 'very_strong']];
const PREDICTABLE = new Set(['spatial', 'sequence', 'repeat', 'date', 'regex']);

/**
 * How hard a password is to guess, worked out on this device. A strength check
 * must never send the password anywhere: it is often the master password.
 *
 * @param {string} password
 * @returns {Promise<{strength: string, features: Object, recommendations: string[]}>}
 */
export async function estimatePasswordStrength(password) {
  const { guessesLog10, sequence } = (await loadDefaultEstimator())(password);
  const strength = BANDS.find(([limit]) => guessesLog10 < limit)[1];
  const guessable = guessesLog10 < 10;
  const predictable = sequence.some((match) => PREDICTABLE.has(match.pattern));
  // Words are a weakness only in a guessable password: a good passphrase is all words.
  const commonWords = guessable && sequence.some((match) => match.pattern === 'dictionary');
  const features = {
    length: password.length,
    has_uppercase: /[A-Z]/.test(password),
    has_lowercase: /[a-z]/.test(password),
    has_numbers: /\d/.test(password),
    has_special: /[^A-Za-z0-9]/.test(password),
    contains_common_patterns: predictable || commonWords,
    guesses_log10: guessesLog10,
  };

  const recommendations = [];
  if (guessable) {
    if (password.length < 12) recommendations.push('Use at least 12 characters');
    if (predictable) recommendations.push('Avoid dates, repeats and keyboard patterns');
    if (commonWords) {
      recommendations.push('Avoid common words and passwords, even with numbers or symbols added');
    }
    recommendations.push('Try a passphrase of four or more unrelated words');
  }
  return { strength, features, recommendations };
}
