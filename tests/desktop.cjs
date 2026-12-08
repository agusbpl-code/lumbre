const assert = require('node:assert/strict');
const { execFileSync, spawn } = require('node:child_process');
const { mkdtempSync, readFileSync, rmSync, writeFileSync } = require('node:fs');
const { join } = require('node:path');
const { once } = require('node:events');
const { setTimeout: sleep } = require('node:timers/promises');
const { chromium } = require('playwright');

async function waitForFile(path, ready) {
  for (let attempt = 0; attempt < 100; attempt++) {
    try {
      const value = readFileSync(path, 'utf8').trim();
      if (ready(value)) return value;
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    await sleep(100);
  }
  throw new Error(`Timed out waiting for ${path}`);
}

function ownsBrowser(pid, directory) {
  if (pid <= 1) return false;
  try {
    return ` ${readFileSync(`/proc/${pid}/cmdline`, 'utf8').replaceAll('\0', ' ')} `
      .includes(` --user-data-dir=${join(directory, 'profile')} `);
  } catch (error) {
    if (error.code === 'ENOENT' || error.code === 'ESRCH') return false;
    throw error;
  }
}

(async () => {
  const directory = mkdtempSync(join(process.env.TMPDIR || '/tmp', 'lector-desktop-'));
  const env = { ...process.env, PATH: `${directory}:${process.env.PATH}`,
    LECTOR_DATA: join(directory, 'data'), XDG_CONFIG_HOME: join(directory, 'config'), SMOKE_DIR: directory,
    SMOKE_CHROMIUM: process.env.CHROMIUM || '/usr/bin/chromium' };
  delete env.LECTOR_PORT;
  delete env.CHROMIUM_USER_FLAGS;
  const relay = process.env.LECTOR_TEST_RELAY === '1';
  const profile = join(directory, 'profile');
  const debugging = () => waitForFile(join(profile, 'DevToolsActivePort'),
    value => /^\d+\n\/devtools\/browser\/.+/.test(value));
  writeFileSync(join(directory, 'chromium'), `#!/bin/sh
printf '%s\\n' "$$" > "$SMOKE_DIR/pid"
printf '%s\\n' "\${1#--app=}" > "$SMOKE_DIR/url"
exec "$SMOKE_CHROMIUM" "$@" --ozone-platform=wayland --no-first-run --disable-background-networking \\
  --user-data-dir="$SMOKE_DIR/profile" --remote-debugging-port=0
`, { mode: 0o700 });
  let original, launcher, exited, browser;
  try {
    if (relay) {
      original = spawn(env.SMOKE_CHROMIUM, ['--ozone-platform=wayland', '--no-first-run', '--disable-background-networking',
        `--user-data-dir=${profile}`, '--remote-debugging-port=0', 'about:blank'], { env, stdio: 'inherit' });
      await debugging();
    }
    launcher = spawn('./lector', { cwd: join(__dirname, '..'), env, stdio: 'inherit' });
    exited = once(launcher, 'exit');
    const url = await waitForFile(join(directory, 'url'), value => value.length);
    assert.match(url, /^http:\/\/127\.0\.0\.1:\d+$/);
    const [port] = (await debugging()).split('\n');
    browser = await chromium.connectOverCDP(`http://127.0.0.1:${port}`);
    const context = browser.contexts()[0];
    let page;
    for (let attempt = 0; !page && attempt < 100; attempt++) {
      page = context.pages().find(tab => tab.url() === `${url}/`);
      if (!page) await sleep(100);
    }
    assert.ok(page, `Chromium did not open ${url}`);
    await page.waitForURL(`${url}/`, { timeout: 10000 });
    if (relay) {
      const pid = Number(readFileSync(join(directory, 'pid'), 'utf8'));
      for (let attempt = 0; attempt < 30 && ownsBrowser(pid, directory); attempt++) await sleep(100);
      assert.equal(ownsBrowser(pid, directory), false, 'Chromium did not relay and exit');
      assert.equal(original.exitCode, null);
    }
    await page.locator('#title').getByText('Una pregunta cambia la lectura').waitFor({ timeout: 10000 });
    assert.equal(await page.evaluate(() => document.visibilityState), 'visible');
    await page.evaluate(() => {
      const play = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = async function () {
        await play.call(this);
        window.narration = this;
      };
    });
    const spoken = page.waitForResponse(response => response.url() === `${url}/speak`, { timeout: 10000 });
    await page.locator('#play').click();
    const response = await spoken;
    assert.equal(response.request().method(), 'POST');
    assert.equal(response.status(), 200);
    assert.equal(response.headers()['content-type'], 'audio/wav');
    const wav = await response.body();
    assert.equal(wav.subarray(0, 4).toString(), 'RIFF');
    if (process.env.LECTOR_TEST_PIPER === '1') {
      const { text } = response.request().postDataJSON();
      const fallback = execFileSync('espeak-ng', ['-v', env.LECTOR_VOICE ?? 'es-419',
        '-s', env.LECTOR_SPEED ?? '165', '--stdout', '--stdin'], { input: text, env });
      assert.equal(wav.readUInt32LE(4), wav.length - 8, 'expected a finalized RIFF');
      for (const audio of [wav, fallback]) {
        assert.equal(audio.subarray(36, 40).toString(), 'data');
        assert.equal(audio.readUInt16LE(32), 2, 'expected mono 16-bit PCM');
      }
      const frames = (wav.length - 44) / 2;
      const fallbackFrames = (fallback.length - 44) / 2;
      assert.notEqual(frames, fallbackFrames, 'expected different PCM from eSpeak for the same text');
      console.log(`Piper WAV: ${wav.readUInt32LE(24)} Hz, ${frames} frames; eSpeak baseline: ${fallbackFrames} frames.`);
    }
    await page.waitForFunction(() => window.narration?.currentTime > 0, null, { timeout: 10000 });
    assert.equal(launcher.exitCode, null);
    console.log(`Visible Wayland Chromium${relay ? ' (relay)' : ''}: ${url}; sample opened, POST /speak returned 200 audio/wav, and narration played.`);
  } finally {
    try {
      const cdp = await browser?.newBrowserCDPSession();
      await cdp?.send('Browser.close').catch(() => {});
      const pid = original?.pid ?? Number(readFileSync(join(directory, 'pid'), 'utf8'));
      if (ownsBrowser(pid, directory)) process.kill(pid, 'SIGTERM');
      for (let attempt = 0; attempt < 20 && ownsBrowser(pid, directory); attempt++) await sleep(100);
      if (ownsBrowser(pid, directory)) process.kill(pid, 'SIGKILL');
    } catch (error) {
      if (!['ENOENT', 'ESRCH'].includes(error.code)) throw error;
    } finally {
      await browser?.close();
      launcher?.kill('SIGTERM');
      await exited;
      rmSync(directory, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
    }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
