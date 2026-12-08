const assert = require('node:assert/strict');
const { spawn, execFileSync } = require('node:child_process');
const { mkdtempSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const { chromium } = require('playwright');

const directory = mkdtempSync(join(tmpdir(), 'lector-browser-'));
const audioFixture = process.env.LECTOR_TEST_MIC;
const server = spawn(process.env.PYTHON || 'python3', ['app.py', '--port', '0'], {
  cwd: join(__dirname, '..'), env: { ...process.env, LECTOR_DATA: directory,
    ...(!audioFixture && { LECTOR_VOSK_MODEL: join(directory, 'no-model') }) },
  stdio: ['ignore', 'pipe', 'inherit'],
});

const fixture = name => execFileSync(process.env.PYTHON || 'python3',
  ['-c', `import sys; sys.path.insert(0, 'tests'); import fixtures; sys.stdout.buffer.write(fixtures.${name}())`]);

(async () => {
  let browser;
  try {
    const url = await new Promise((resolve, reject) => {
      server.stdout.once('data', chunk => resolve(chunk.toString().trim()));
      server.once('error', reject);
      server.once('exit', () => reject(new Error('El servidor se cerró prematuramente.')));
    });
    const foreign = await fetch(url + '/progress', { method: 'POST', headers: { Origin: 'http://example.invalid' }, body: '{}' });
    assert.equal(foreign.status, 403);
    const args = ['--no-sandbox'];
    if (audioFixture) args.push('--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
      '--use-file-for-fake-audio-capture=' + audioFixture);
    browser = await chromium.launch({ executablePath: process.env.CHROMIUM || '/usr/bin/chromium', args });
    const page = await browser.newPage({ permissions: audioFixture ? ['microphone'] : [] });
    const exceptions = [];
    page.on('pageerror', error => exceptions.push(error.message));
    await page.addInitScript(() => {
      window.played = 0;
      const play = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = async function () {
        await play.call(this);
        window.played++;
      };
    });
    await page.goto(url);
    await page.locator('#title').getByText('Una pregunta cambia la lectura').waitFor();
    const file = page.locator('#file');
    await file.setInputFiles({ name: 'prueba.pdf', mimeType: 'application/pdf', buffer: fixture('pdf') });
    await page.getByRole('heading', { name: 'prueba' }).waitFor();
    await page.waitForFunction(() => document.querySelector('#document img')?.naturalWidth > 0);
    await page.getByRole('button', { name: 'Ver texto' }).click();
    await page.locator('#document').getByRole('button', { name: 'La segunda frase.' }).click();
    await page.reload();
    await page.waitForFunction(() => document.querySelector('#fragment').textContent === 'La segunda frase.');
    await file.setInputFiles({ name: 'prueba.epub', mimeType: 'application/epub+zip', buffer: fixture('epub') });
    await page.getByRole('heading', { name: 'Libro de prueba' }).waitFor();
    await page.getByRole('button', { name: 'Página o sección siguiente' }).click();
    const fragment = page.locator('#fragment');
    assert.equal(await fragment.textContent(), 'Segundo capítulo.');
    await page.locator('#play').click();
    await page.waitForFunction(() => window.played === 1);
    await page.keyboard.press('q');
    if (audioFixture) {
      await page.waitForFunction(() => document.querySelector('#status').textContent === 'Escuchando');
      await page.waitForTimeout(4500);
      await page.getByRole('button', { name: 'Terminar grabación' }).click();
      await page.waitForFunction(() => /hola|pregunta|libro/.test(document.querySelector('#input').value));
    }
    await page.getByRole('status').getByText('Lectura interrumpida').waitFor();
    assert.equal(await fragment.textContent(), 'Segundo capítulo.');
    for (const [index, question] of ['¿Qué dice el segundo capítulo?', '¿Y el primer capítulo?'].entries()) {
      await page.getByLabel('Tu pregunta').fill(question);
      await page.getByRole('button', { name: 'Enviar' }).click();
      await page.locator('.turn').getByText(question, { exact: true }).waitFor();
      await page.waitForFunction(count => window.played === count, index + 2);
      await page.getByRole('status').getByText('Lectura interrumpida').waitFor({ timeout: 20000 });
    }
    await page.getByRole('button', { name: 'Retomar lectura' }).click();
    assert.equal(await fragment.textContent(), 'Segundo capítulo.');
    await page.waitForFunction(() => window.played === 4);
    await page.getByRole('status').getByText('Lectura finalizada').waitFor();
    assert.deepEqual(exceptions, []);
    console.log('Chromium: PDF renderizado, EPUB, persistencia, TTS real, interrupción con Q, dos respuestas y reanudación.');
    if (audioFixture) console.log('Chromium: captura WebM desde micrófono virtual y transcripción local en español.');
  } finally {
    await browser?.close();
    server.kill();
    rmSync(directory, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
