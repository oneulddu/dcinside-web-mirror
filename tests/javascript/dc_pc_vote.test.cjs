const assert = require('node:assert/strict');
const path = require('node:path');
const zlib = require('node:zlib');
const { test } = require('node:test');

const load = () => import(path.resolve(__dirname, '../../dc_app/pc_vote.mjs'));

function crc32(buffer) {
  let crc = 0xffffffff;
  for (const byte of buffer) {
    crc ^= byte;
    for (let k = 0; k < 8; k += 1) crc = crc & 1 ? 0xedb88320 ^ (crc >>> 1) : crc >>> 1;
  }
  return (crc ^ 0xffffffff) >>> 0;
}
function chunk(type, data) {
  const head = Buffer.alloc(8);
  head.writeUInt32BE(data.length, 0);
  head.write(type, 4, 'latin1');
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([head.subarray(4), data])), 0);
  return Buffer.concat([head, data, crc]);
}
// 2x1 팔레트 PNG: 0번 흰 바탕, 1번 파란 글자(불투명), 2번 노이즈(반투명)
function palettePng() {
  const header = Buffer.alloc(13);
  header.writeUInt32BE(3, 0); header.writeUInt32BE(1, 4); header[8] = 8; header[9] = 3;
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', header),
    chunk('PLTE', Buffer.from([255, 255, 255, 20, 60, 160, 40, 90, 170])), chunk('tRNS', Buffer.from([255, 255, 135])),
    chunk('IDAT', zlib.deflateSync(Buffer.from([0, 0, 1, 2]))), chunk('IEND', Buffer.alloc(0))]);
}
function chunksOf(buffer) {
  const found = {};
  for (let offset = 8; offset < buffer.length;) {
    const length = buffer.readUInt32BE(offset);
    const type = buffer.toString('latin1', offset + 4, offset + 8);
    const data = buffer.subarray(offset + 8, offset + 8 + length);
    assert.equal(buffer.readUInt32BE(offset + 8 + length), crc32(buffer.subarray(offset + 4, offset + 8 + length)), type + ' CRC');
    found[type] = data;
    offset += 12 + length;
  }
  return found;
}

test('noise palette entries become opaque background white; text stays', async () => {
  const { clearTranslucentNoise } = await load();
  const cleaned = chunksOf(clearTranslucentNoise(palettePng()));
  assert.deepEqual([...cleaned.PLTE], [255, 255, 255, 20, 60, 160, 255, 255, 255]);
  assert.deepEqual([...cleaned.tRNS], [255, 255, 255]);
  const other = Buffer.from('GIF89a');
  assert.equal(clearTranslucentNoise(other), other);
});

test('view form keeps every hidden value and reads the captcha direction', async () => {
  const { parseViewForm } = await load();
  const html = '<form id="_view_form_"><input type="hidden" name="gallery_id" value="ai_utilize">'
    + '<input name="e98eab" type="hidden" value="a&amp;b"><input type="checkbox" name="skip" value="1"><input type="hidden" id="noname"></form>'
    + '<input type="hidden" name="recommend_code_use_yn" id="recommend_code_use_yn_7" value="Y" data-use-type="non_recommend">';
  assert.deepEqual(parseViewForm(html, 7), { fields: [['gallery_id', 'ai_utilize'], ['e98eab', 'a&b']], captcha: 'non_recommend' });
  assert.equal(parseViewForm('<form id="_view_form_"></form>', 7).captcha, 'none');
  assert.throws(() => parseViewForm('<html></html>', 7));
});

test('captcha session cookies, form values and answer are sent once to the PC vote endpoint', async t => {
  const { pcVoteCaptcha, pcVote } = await load();
  const calls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    const headers = new Headers();
    if (String(url).includes('/board/view/')) {
      headers.append('set-cookie', 'ci_c=token123; path=/');
      headers.append('set-cookie', 'PHPSESSID=sess; path=/');
      return new Response('<form id="_view_form_"><input type="hidden" name="e_s_n_o" value="xyz"></form>', { status: 200, headers });
    }
    if (String(url).includes('/kcaptcha/')) return new Response(palettePng(), { status: 200, headers: { 'content-type': 'image/png' } });
    return new Response('true||12||3||true', { status: 200 });
  };
  try {
    const base = { gallery: 'ai_utilize', no: 126474, galltype: 'M', key: 'a'.repeat(16) };
    const image = await pcVoteCaptcha(base);
    assert.equal(image.content_type, 'image/png');
    assert.equal(image.captcha, 'none');
    assert.equal(calls[0].url, 'https://gall.dcinside.com/mgallery/board/view/?id=ai_utilize&no=126474');
    assert.match(calls[1].init.headers.get('cookie'), /ci_c=token123/);
    t.mock.method(Date, 'now', () => 9999999999999); // wall clock jumps do not expire a session
    const result = await pcVote({ gallery: 'ai_utilize', no: 126474, pc: { key: 'a'.repeat(16), code: ' ab12 ', galltype: 'M' } }, 'D');
    assert.deepEqual(result, { result: true, count: 12 });
    const vote = calls[2];
    assert.equal(vote.url, 'https://gall.dcinside.com/board/recommend/vote');
    const body = new URLSearchParams(String(vote.init.body));
    assert.deepEqual(Object.fromEntries(body), { e_s_n_o: 'xyz', ci_t: 'token123', id: 'ai_utilize', no: '126474', mode: 'D',
      code_recommend: 'ab12', _GALLTYPE_: 'M', link_id: 'ai_utilize' });
    assert.match(vote.init.headers.get('cookie'), /ai_utilize126474_Firstcheck_down=Y/);
    // 한 번 쓴 문자는 다시 쓰지 않는다. DC에 보내기 전에 새 문자를 요구한다.
    await assert.rejects(pcVote({ gallery: 'ai_utilize', no: 126474, pc: { key: 'a'.repeat(16), code: 'ab12', galltype: 'M' } }, 'U'),
      error => error.name === 'CaptchaRequiredError' && error.sent === false);
    assert.equal(calls.length, 3);
  } finally {
    globalThis.fetch = original;
  }
});

test('PC vote rejections keep DC wording and wrong answers ask for a new captcha', async () => {
  const { pcVoteCaptcha, pcVote } = await load();
  const original = globalThis.fetch;
  let answer = '';
  globalThis.fetch = async url => {
    if (String(url).includes('/board/view/')) return new Response('<form id="_view_form_"></form>', { status: 200, headers: { 'set-cookie': 'ci_c=t' } });
    if (String(url).includes('/kcaptcha/')) return new Response(palettePng(), { status: 200, headers: { 'content-type': 'image/png' } });
    return new Response(answer, { status: 200 });
  };
  try {
    const run = async text => {
      answer = text;
      await pcVoteCaptcha({ gallery: 'g', no: 1, galltype: 'G', key: 'b'.repeat(16) });
      return pcVote({ gallery: 'g', no: 1, pc: { key: 'b'.repeat(16), code: 'x', galltype: 'G' } }, 'U').catch(error => error);
    };
    const wrong = await run('false||자동입력 방지코드가 일치하지 않습니다.');
    assert.equal(wrong.name, 'CaptchaRequiredError');
    const daily = await run('false||추천은 1일 1회만 가능합니다.');
    assert.deepEqual([daily.name, daily.cause], ['ApiError', '추천은 1일 1회만 가능합니다.']);
    const member = await run('false||nomember||멤버만 이용할 수 있습니다.||0||x');
    assert.equal(member.cause, '멤버만 이용할 수 있습니다.');
    const odd = await run('<html>error</html>');
    assert.equal(odd.name, 'HTTPError');
  } finally {
    globalThis.fetch = original;
  }
});

test('view and image reads cancel oversized chunked bodies without trusting Content-Length', async t => {
  const {pcVoteCaptcha} = await load();
  let target, cancelled;
  t.mock.method(globalThis, 'fetch', async url => {
    if (target === 'image' && String(url).includes('/view/')) return new Response('<form id="_view_form_"></form>');
    let left = 20;
    return new Response(new ReadableStream({
      pull(controller) {
        if (left-- > 0) controller.enqueue(new Uint8Array(128 * 1024));
        else controller.close();
      },
      cancel() { cancelled = true; },
    }), {headers:{'Content-Type':target === 'image' ? 'image/png' : 'text/html'}});
  });
  for (target of ['view', 'image']) {
    cancelled = false;
    await assert.rejects(pcVoteCaptcha({gallery:'g', no:1, galltype:'G', key:'a'.repeat(16)}), /too large/);
    assert(cancelled);
  }
});

test('helper path sends one JSON request per call and keeps cookies across processes', async t => {
  const { pcVoteCaptcha, pcVote } = await load();
  const originalFetch = globalThis.fetch;
  globalThis.fetch = () => { throw new Error('fetch must not be used when the helper is configured'); };
  t.after(() => { globalThis.fetch = originalFetch; });
  const python = path.join(require('node:os').tmpdir(), `pc-helper-${process.pid}.cjs`);
  require('node:fs').writeFileSync(python, `#!/usr/bin/env node
const fs = require('node:fs');
const request = JSON.parse(fs.readFileSync(0, 'utf8'));
fs.appendFileSync(process.env.PC_HELPER_LOG, JSON.stringify(request) + '\\n');
const b64 = buffer => Buffer.from(buffer).toString('base64');
if (request.url.includes('/board/view/')) {
  process.stdout.write(JSON.stringify({ status: 200, content_type: 'text/html; charset=utf-8',
    headers: { 'content-type': 'text/html; charset=utf-8' }, set_cookie: ['ci_c=token123; path=/', 'PHPSESSID=sess; path=/'],
    body: b64('<form id="_view_form_"><input type="hidden" name="e_s_n_o" value="xyz"></form>') }));
} else if (request.url.includes('/kcaptcha/')) {
  process.stdout.write(JSON.stringify({ status: 200, content_type: 'image/png', headers: { 'content-type': 'image/png' },
    set_cookie: [], body: b64(Buffer.from(process.env.PC_HELPER_PNG, 'base64')) }));
} else {
  process.stdout.write(JSON.stringify({ status: 200, content_type: '', headers: {}, set_cookie: [], body: b64('true||12||3||true') }));
}
`, { mode: 0o755 });
  t.after(() => require('node:fs').rmSync(python, { force: true }));
  const log = path.join(require('node:os').tmpdir(), `pc-helper-${process.pid}.log`);
  t.after(() => require('node:fs').rmSync(log, { force: true }));
  process.env.MIRROR_DC_PC_PYTHON = python;
  process.env.PC_HELPER_LOG = log;
  process.env.PC_HELPER_PNG = palettePng().toString('base64');
  process.env.HTTPS_PROXY = 'http://relay:secret@100.64.0.2:8899';
  t.after(() => { for (const key of ['MIRROR_DC_PC_PYTHON', 'PC_HELPER_LOG', 'PC_HELPER_PNG', 'HTTPS_PROXY']) delete process.env[key]; });
  const base = { gallery: 'ai_utilize', no: 126474, galltype: 'M', key: 'a'.repeat(16) };
  const image = await pcVoteCaptcha(base);
  assert.equal(image.content_type, 'image/png');
  assert.equal(image.captcha, 'none');
  const result = await pcVote({ gallery: 'ai_utilize', no: 126474, pc: { key: 'a'.repeat(16), code: ' ab12 ', galltype: 'M' } }, 'D');
  assert.deepEqual(result, { result: true, count: 12 });
  const sent = require('node:fs').readFileSync(log, 'utf8').trim().split('\n').map(line => JSON.parse(line));
  assert.equal(sent.length, 3);
  assert.equal(sent[0].url, 'https://gall.dcinside.com/mgallery/board/view/?id=ai_utilize&no=126474');
  assert.equal(sent[0].method, 'GET');
  assert.equal(sent[0].proxy, 'http://relay:secret@100.64.0.2:8899');
  assert.match(new Headers(sent[0].headers).get('user-agent'), /Chrome\/140/);
  assert.equal(sent[0].limit, 2 * 1024 * 1024);
  assert.equal(sent[1].limit, 200 * 1024);
  assert.equal(sent[2].limit, 64 * 1024);
  assert.equal(new Headers(sent[1].headers).get('referer'), sent[0].url);
  assert.equal(sent[1].cookies.ci_c, 'token123');
  assert.equal(sent[2].url, 'https://gall.dcinside.com/board/recommend/vote');
  assert.equal(sent[2].method, 'POST');
  assert.match(Buffer.from(sent[2].body, 'base64').toString('utf8'), /code_recommend=ab12/);
  assert.match(Buffer.from(sent[2].body, 'base64').toString('utf8'), /ci_t=token123/);
  assert.equal(sent[2].cookies.ai_utilize126474_Firstcheck_down, 'Y');
  assert.equal(new Headers(sent[2].headers).get('x-requested-with'), 'XMLHttpRequest');
});

test('helper process is killed when the operation aborts', async t => {
  const { pcVoteCaptcha } = await load();
  const python = path.join(require('node:os').tmpdir(), `pc-helper-slow-${process.pid}.cjs`);
  const pidFile = path.join(require('node:os').tmpdir(), `pc-helper-pid-${process.pid}`);
  require('node:fs').writeFileSync(python, `#!/usr/bin/env node
require('node:fs').writeFileSync(process.env.PC_HELPER_PID, String(process.pid));
setTimeout(() => {}, 60000);
`, { mode: 0o755 });
  t.after(() => { require('node:fs').rmSync(python, { force: true }); require('node:fs').rmSync(pidFile, { force: true }); });
  process.env.MIRROR_DC_PC_PYTHON = python;
  process.env.PC_HELPER_PID = pidFile;
  t.after(() => { delete process.env.MIRROR_DC_PC_PYTHON; delete process.env.PC_HELPER_PID; });
  const operation = new AbortController();
  const pending = pcVoteCaptcha({ gallery: 'g', no: 1, galltype: 'G', key: 'd'.repeat(16) }, operation.signal);
  const deadline = Date.now() + 3000;
  while (!require('node:fs').existsSync(pidFile) && Date.now() < deadline) await new Promise(r => setTimeout(r, 20));
  operation.abort(new Error('operation expired'));
  await assert.rejects(pending, /operation expired/);
  const pid = Number(require('node:fs').readFileSync(pidFile, 'utf8'));
  let alive = true;
  for (let i = 0; i < 50 && alive; i += 1) {
    try { process.kill(pid, 0); await new Promise(r => setTimeout(r, 20)); } catch { alive = false; }
  }
  assert.equal(alive, false);
});

test('helper path rejects bodies over the per-request limit without transferring them', async t => {
  const { pcVoteCaptcha } = await load();
  const python = path.join(require('node:os').tmpdir(), `pc-helper-large-${process.pid}.cjs`);
  require('node:fs').writeFileSync(python, `#!/usr/bin/env node
const fs = require('node:fs');
const request = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify({ status: 200, content_type: request.url.includes('/kcaptcha/') ? 'image/png' : 'text/html',
  headers: {}, set_cookie: [], error: 'too_large' }));
`, { mode: 0o755 });
  t.after(() => require('node:fs').rmSync(python, { force: true }));
  process.env.MIRROR_DC_PC_PYTHON = python;
  t.after(() => { delete process.env.MIRROR_DC_PC_PYTHON; });
  await assert.rejects(pcVoteCaptcha({ gallery: 'g', no: 1, galltype: 'G', key: 'e'.repeat(16) }), /too large/);
});

test('helper path rejects oversized captcha images too', async t => {
  const { pcVoteCaptcha } = await load();
  const python = path.join(require('node:os').tmpdir(), `pc-helper-bigimg-${process.pid}.cjs`);
  require('node:fs').writeFileSync(python, `#!/usr/bin/env node
const fs = require('node:fs');
const request = JSON.parse(fs.readFileSync(0, 'utf8'));
const b64 = buffer => Buffer.from(buffer).toString('base64');
if (request.url.includes('/board/view/')) {
  process.stdout.write(JSON.stringify({ status: 200, content_type: 'text/html', headers: {}, set_cookie: ['ci_c=t'],
    body: b64('<form id="_view_form_"></form>') }));
} else {
  process.stdout.write(JSON.stringify({ status: 200, content_type: 'image/png', headers: {}, set_cookie: [], error: 'too_large' }));
}
`, { mode: 0o755 });
  t.after(() => require('node:fs').rmSync(python, { force: true }));
  process.env.MIRROR_DC_PC_PYTHON = python;
  t.after(() => { delete process.env.MIRROR_DC_PC_PYTHON; });
  await assert.rejects(pcVoteCaptcha({ gallery: 'g', no: 1, galltype: 'G', key: 'f'.repeat(16) }), /too large/);
});

test('PC view and image share the operation deadline', async t => {
  const {pcVoteCaptcha} = await load();
  const operation = new AbortController();
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (String(url).includes('/view/')) {
      operation.abort(new Error('operation expired'));
      return new Response('<form id="_view_form_"></form>');
    }
    init.signal.throwIfAborted();
    return new Response(palettePng(), {headers:{'content-type':'image/png'}});
  });
  await assert.rejects(pcVoteCaptcha({gallery:'g', no:1, galltype:'G', key:'c'.repeat(16)}, operation.signal),
    /operation expired/);
});
