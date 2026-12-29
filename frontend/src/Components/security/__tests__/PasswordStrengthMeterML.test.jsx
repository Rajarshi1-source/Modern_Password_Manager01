import { afterEach, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import axios from 'axios';
import * as adaptive from '../../../services/adaptive/adaptiveFeatures';
import PasswordStrengthMeterML from '../PasswordStrengthMeterML';

const SECRET = 'xK9#mQ2$vL7&pW4!';

afterEach(() => vi.restoreAllMocks());

it('shows the strength without sending the password', async () => {
  const request = vi.spyOn(axios.Axios.prototype, 'request').mockResolvedValue({ data: {} });
  render(<PasswordStrengthMeterML password={SECRET} />);
  expect(await screen.findByText('Very Strong', {}, { timeout: 15000 })).toBeInTheDocument();
  expect(screen.getByText('Length: 16')).toBeInTheDocument();
  expect(screen.getByText(/^Guesses needed: 10\^\d+$/)).toBeInTheDocument();
  expect(screen.getByTestId('password-strength-status')).toBeInTheDocument();
  expect(request).not.toHaveBeenCalled();
}, 20000);

it('says so when the check cannot load', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(adaptive, 'loadDefaultEstimator').mockRejectedValue(new Error(`chunk ${SECRET}`));
  render(<PasswordStrengthMeterML password={SECRET} />);
  expect(await screen.findByText('Password strength is unavailable right now', {}, { timeout: 5000 })).toBeInTheDocument();
  expect(document.body.textContent).not.toContain(SECRET);
});
