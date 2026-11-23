// Screenshot the download-check review page (scripts/check_web.py) and
// report layout problems, for checking the page after a change.
//
// Pages: the overview, the "Needs a look", "Pass" and "All downloads"
// lists, and the detail page of the first folder in "Needs a look" (or of
// the first folder at all when nothing needs a look). Each is taken at
// desktop (1280x900) and phone (390x844) width, with the browser set to
// light and to dark. A theme saved with the page's round theme button
// (Light or Dark) overrides the browser setting, so then both look alike.
//
// For every shot it prints the page, any sideways scrolling, and any
// console errors, then a summary. Exit status: 0 when no page scrolls
// sideways and none logs a console error, 1 otherwise.
//
// Run with the playwright skill's runner, which provides Playwright:
//   node ~/.claude/skills/playwright-skill/run.js tools/review-screenshots.js
// Settings (environment):
//   REVIEW_URL       page address (default http://127.0.0.1:18772)
//   PW_ARTIFACT_DIR  where screenshots go (default ./review-screenshots)
//   PW_HEADLESS      true to run without a visible browser

const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const baseUrl = (process.env.REVIEW_URL || 'http://127.0.0.1:18772').replace(/\/$/, '');
const outDir = path.resolve(process.env.PW_ARTIFACT_DIR || 'review-screenshots');
const headless = process.env.PW_HEADLESS === 'true';
const viewports = [
  { name: 'desktop', width: 1280, height: 900 },
  { name: 'phone', width: 390, height: 844 },
];
const schemes = ['light', 'dark'];

// Find a folder detail page to include: the first that needs a look,
// otherwise the first download listed at all.
async function pickFolder(page) {
  for (const filter of ['flagged', 'all']) {
    await page.goto(`${baseUrl}/list?filter=${filter}`);
    const link = page.locator('.list tbody a').first();
    if (await link.count()) {
      return new URL(await link.getAttribute('href'), baseUrl).toString();
    }
  }
  return null;
}

(async () => {
  fs.mkdirSync(outDir, { recursive: true });
  const browser = await chromium.launch({ headless });
  const problems = [];
  try {
    const probe = await browser.newPage();
    const pages = [
      ['overview', `${baseUrl}/`],
      ['needs-a-look', `${baseUrl}/list?filter=flagged`],
      ['pass', `${baseUrl}/list?filter=pass`],
      ['all', `${baseUrl}/list?filter=all`],
    ];
    const folder = await pickFolder(probe);
    if (folder) {
      pages.push(['folder', folder]);
    }
    await probe.close();

    for (const scheme of schemes) {
      for (const vp of viewports) {
        const context = await browser.newContext({
          viewport: { width: vp.width, height: vp.height }, colorScheme: scheme });
        for (const [name, url] of pages) {
          const page = await context.newPage();
          const errors = [];
          page.on('console', (msg) => { if (msg.type() === 'error') errors.push(msg.text()); });
          page.on('pageerror', (err) => errors.push(err.message));
          const response = await page.goto(url);
          await page.locator('main h1').waitFor();
          const sideways = await page.evaluate(
            () => document.documentElement.scrollWidth > window.innerWidth);
          const file = path.join(outDir, `${name}-${scheme}-${vp.name}.png`);
          await page.screenshot({ path: file, fullPage: true });
          const status = response ? response.status() : 'no response';
          const notes = [];
          if (status !== 200) notes.push(`HTTP ${status}`);
          if (sideways) notes.push('scrolls sideways');
          if (errors.length) notes.push(`console errors: ${errors.join(' | ')}`);
          if (notes.length) problems.push(`${name} ${scheme} ${vp.name}: ${notes.join('; ')}`);
          console.log(`${name} ${scheme} ${vp.name}: ${notes.length ? notes.join('; ') : 'ok'}`);
          await page.close();
        }
        await context.close();
      }
    }
  } finally {
    await browser.close();
  }
  console.log(`\nScreenshots in ${outDir}`);
  if (problems.length) {
    console.log(`${problems.length} problem(s):\n  ${problems.join('\n  ')}`);
    process.exitCode = 1;
  } else {
    console.log('No problems found.');
  }
})();
