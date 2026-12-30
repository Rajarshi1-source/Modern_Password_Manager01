/**
 * Opens the built app (dist/) in Chrome and fails if it does not start. `vite build`
 * can succeed and still produce an app that stops on its first import, and the
 * E2E tests do not notice because they use the dev server. It also checks that no
 * source map is published and that index.html pins the files it loads.
 */
import { readFileSync, readdirSync } from 'node:fs';
import { chromium } from '@playwright/test';
import { preview } from 'vite';

// The first page, and one that loads its own chunk.
const PAGES = [['/', 'Login'], ['/reset-password/uid/token', 'Reset your sign-in password']];

const server = await preview({ preview: { port: 4173, strictPort: true, open: false } });
const { CHROME_PATH } = process.env;
const browser = await chromium.launch(CHROME_PATH ? { executablePath: CHROME_PATH } : { channel: 'chrome' });
const unpinned = readFileSync('dist/index.html', 'utf8').match(/<(?:script|link)[^>]*"\/assets\/[^>]*>/g)
  .filter((tag) => !tag.includes('integrity="sha384-'));
const exposed = [...unpinned, ...readdirSync('dist', { recursive: true }).filter((file) => file.endsWith('.map'))];
if (exposed.length) console.log('FAIL unpinned files or source maps:', exposed);
let failed = exposed.length > 0;

for (const [path, text] of PAGES) {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.goto(`http://localhost:4173${path}`);
  const shown = await page.getByText(text).first().waitFor({ timeout: 20000 }).then(() => true, () => false);
  if (!shown) errors.push(`"${text}" did not appear`);
  console.log(`${errors.length ? 'FAIL' : 'ok  '} ${path}`, errors.join('\n     '));
  failed ||= errors.length > 0;
  await page.close();
}

await browser.close();
await server.close();
process.exit(failed ? 1 : 0);
