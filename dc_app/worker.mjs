import { APP, DCInside, captchaUrl, decodeHtml } from '@green-1052/dcinside.js';
import { readFile, mkdir, open, rename, unlink, chmod } from 'node:fs/promises';
import { basename, dirname, isAbsolute, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { randomBytes, createHash } from 'node:crypto';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';
import { pcVote, pcVoteCaptcha } from './pc_vote.mjs';

const statePath = process.env.MIRROR_DC_APP_STATE || resolve(dirname(fileURLToPath(import.meta.url)), '../instance/dc_app_credentials.json');
// DC rejects the library's old app identity; both app_id and GCM read APP at request time.
APP.versionCode = '100190';
APP.versionName = '5.3.20';
const dc = new DCInside({ http: { timeout: 45000 } });
// One line runs to completion before the next can use this mutable client.
let operationSignal;
const fetchApp = dc.http.fetch;
dc.http.fetch = function (url, init = {}) {
  if (!operationSignal) return fetchApp.call(this, url, init);
  return fetchApp.call(this, url, { ...init, signal: AbortSignal.any([
    operationSignal, init.signal ?? AbortSignal.timeout(45000),
  ]) });
};
function checkNotSent() {
  if (operationSignal?.aborted) throw Object.assign(new Error('Deadline'), { name: 'TimeoutError', sent: false });
}
function interrupted(error) {
  return operationSignal?.aborted && ['AbortError', 'TimeoutError'].includes(error.name);
}
// certification_login is an answered rejection, not a transport failure.
// Returning false makes Http.send throw rather than replay the mutation.
dc.http.context.relogin = async () => false;
// 2026-10-23 앱 업데이트 이후 디시는 multipart POST를 "최신 버전으로 업데이트" 로 거절한다.
// 공식 앱 5.3.20은 app.dcinside.com POST를 urlencoded 폼으로 보낸다(업로드만 multipart).
// app_id 발급 요청과 app.dcinside.com 요청에 옵션을 덧붙이고, Blob은 urlencoded 인코더가 버리므로 multipart로 남긴다.
const sendPost = dc.http.post;
let writeNoRepost = null; // Serialized request scope; never applied to modify.
dc.http.post = function (url, fields, options) {
  const text = String(url);
  if (writeNoRepost !== null && new URL(text).host === 'upload.dcinside.com'
      && new URL(text).pathname === '/_app_write_api.php') {
    fields = { ...fields, not_allowed_pum: writeNoRepost ? '1' : '0' };
  }
  const urlencoded = text.endsWith('/auth/mobile_app_verification')
    || (new URL(text).host === 'app.dcinside.com'
      && !Object.values(fields ?? {}).some(value => value instanceof Blob));
  return urlencoded
    ? sendPost.call(this, url, fields, { ...options, urlencoded: true })
    : sendPost.call(this, url, fields, options);
};
const accounts = Object.fromEntries(['1', '2'].map(account => {
  const suffix = account === '1' ? '' : '_2';
  return [account, {
    id: process.env[`MIRROR_DC_LOGIN_ID${suffix}`] || '',
    password: process.env[`MIRROR_DC_LOGIN_PASSWORD${suffix}`] || '',
    session: null, otpToken: undefined, blocked: false, reason: null, dccons: null,
  }];
}));
let lastLoginAttempt = null;
let loginAttempted = false; // Reset for each serialized request, including lazy login.
const LOGIN_INTERVAL_MS = 10000;
const ACCOUNT_MUTATIONS = new Set(['upvote', 'downvote', 'write', 'comment', 'delete', 'comment_delete', 'modify']);
function captchaRejection(value) {
  return [value?.cause, value?.message, value?.msg].some(text => typeof text === 'string'
    && /captcha|보안\s?(?:코드|문자)|자동\s?입력|코드가\s?설정된\s?갤러리|코드를\s?입력/i.test(text));
}
function isCaptchaError(error) {
  return error.name === 'CaptchaRequiredError' || (error.name === 'ApiError' && captchaRejection(error));
}
function updateRequired(value) {
  return value?.reason === 'update_required'
    || [value?.cause, value?.message].some(text => typeof text === 'string' && /최신\s?버전으로\s?업데이트/.test(text));
}
function diagnostic(input, cause) {
  if (input?.session?.type !== 'login' || loginAttempted || !ACCOUNT_MUTATIONS.has(input.op)
      || typeof cause !== 'string' || !cause) return {};
  // Longest first: slot 2 credentials may contain the slot 1 value.
  const secrets = Object.values(accounts).flatMap(state => [state.id, state.password])
    .filter(Boolean).sort((a, b) => b.length - a.length);
  for (const secret of secrets) cause = cause.replaceAll(secret, '***');
  return { diag_cause: [...cause].slice(0, 200).join('') };
}
function accountFields(account) {
  const state = accounts[account];
  return { configured: Boolean(state.id && state.password), logged_in: state.session !== null,
    user_id: state.session?.userId ?? null, name: state.session?.result?.name ?? null,
    blocked: state.blocked, reason: state.reason };
}
function accountStatus() {
  return { ...accountFields('1'), accounts: Object.fromEntries(
    ['1', '2'].filter(account => accountFields(account).configured)
      .map(account => [account, accountFields(account)])) };
}
function selectedAccount(input) {
  const account = Object.hasOwn(input, 'account') ? input.account : '1';
  if (!['1', '2'].includes(account) || !accountFields(account).configured) {
    throw Object.assign(new Error('Invalid account'), { name: 'AccountInvalid', sent: false });
  }
  return account;
}
function loginNeeded(reason, account) {
  return Object.assign(new Error('Login needed'), { name: 'LoginNeeded', reason, account, sent: false,
    ...(reason === 'captcha' ? { captcha_key: randomBytes(8).toString('hex') } : {}) });
}
async function accountLogin(input = {}) {
  const account = selectedAccount(input);
  const state = accounts[account];
  // Both explicit and lazy login share this clock. Rejection must not change
  // the session/failure state or extend the interval.
  const now = performance.now();
  const remaining = lastLoginAttempt === null ? 0 : LOGIN_INTERVAL_MS - (now - lastLoginAttempt);
  if (remaining > 0) throw Object.assign(new Error('Login cooldown'), {
    name: 'LoginCooldown', retry_after: Math.ceil(remaining / 1000), sent: false,
  });
  lastLoginAttempt = now;
  loginAttempted = true;
  state.session = null;
  state.dccons = null;
  try {
    await settled();
    state.session = await dc.auth.login(state.id, state.password, {
      otp: input.otp, captcha: input.captcha, otpToken: state.otpToken,
    });
    state.otpToken = state.session.result?.otp_token ?? state.otpToken;
    state.blocked = false;
    state.reason = null;
    return { result: true, account, ...accountFields(account) };
  } catch (error) {
    if (interrupted(error)) {
      error.sent = false; // Explicit or lazy login has not submitted the mutation.
      throw error;
    }
    state.blocked = true;
    state.reason = updateRequired(error) ? 'update_required' : error.name === 'OtpRequiredError' ? 'otp'
      : isCaptchaError(error) ? 'captcha' : 'failed';
    throw loginNeeded(state.reason, account);
  }
}
const sleep = ms => delay(ms, undefined, { signal: operationSignal });
const MAX_IMAGE = 200 * 1024;
const MAX_UPLOAD = 10 * 1024 * 1024;
const IMAGE_TYPES = new Set(['image/jpeg', 'image/png', 'image/gif', 'image/webp']);
const IMAGE_NAME = /^[A-Za-z0-9_-]+\.(jpg|png|gif|webp)$/;
const COMMENT_MAX = 400;
const MAX_WRITE_ICONS = 20;
let observedIssuedAt;
let issuedTick;
function appIdAge() {
  const issued = dc.auth.exportCredentials()?.appIdIssuedAt;
  if (!Number.isFinite(issued) || !issued) return Infinity;
  const now = performance.now();
  if (observedIssuedAt !== issued) {
    observedIssuedAt = issued;
    issuedTick = now - Math.max(0, Date.now() - issued);
  }
  return now - issuedTick;
}
try {
  const credentials = JSON.parse(await readFile(statePath, 'utf8'));
  dc.auth.importCredentials(credentials);
  appIdAge();
  await chmod(statePath, 0o600);
} catch (error) {
  if (error.code !== 'ENOENT') process.stderr.write('DC credential restore failed\n');
}

async function saveCredentials() {
  const credentials = dc.auth.exportCredentials();
  if (!credentials) return;
  await mkdir(dirname(statePath), { recursive: true, mode: 0o700 });
  const temporary = `${statePath}.${process.pid}.${randomBytes(8).toString('hex')}.tmp`;
  let file;
  try {
    file = await open(temporary, 'wx', 0o600);
    await file.writeFile(JSON.stringify(credentials));
    await file.sync();
    await file.close();
    file = null;
    await rename(temporary, statePath);
  } finally {
    if (file) await file.close();
    await unlink(temporary).catch(() => {});
  }
}

async function settled() {
  await dc.auth.appId();
  await saveCredentials();
  const wait = 8000 - appIdAge();
  if (wait > 0) await sleep(wait);
}

// Http's app_id refresh normally sleeps inside the library for a recently
// issued ID. Use the same settle policy with an interruptible, bounded wait.
dc.http.context.refreshAppId = async () => {
  const wait = dc.auth.appIdSettleMs - appIdAge();
  if (dc.auth.appIdValue && wait > 0) {
    await sleep(wait);
    return dc.auth.appIdValue;
  }
  // The library's refresh helper would recheck wall time and reuse the rejected ID.
  dc.auth.appIdValue = null;
  return dc.auth.appId();
};

async function captchaImage(input) {
  if (!['article', 'comment', 'recommend', 'login'].includes(input.kind) || !/^[0-9a-f]{16}$/.test(input.key)
      || (input.kind !== 'login' && !/^[A-Za-z0-9_]{1,80}$/.test(input.gallery))) throw new Error('Invalid captcha request');
  const response = await dc.http.fetch(captchaUrl(input.kind, input.key, input.gallery), { redirect: 'error' });
  const contentType = (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
  if (!response.ok || !/^image\/[a-z0-9.+-]+$/.test(contentType) || Number(response.headers.get('content-length')) > MAX_IMAGE) {
    await response.body?.cancel();
    throw new Error('Invalid captcha image');
  }
  const chunks = [];
  let size = 0;
  for await (const chunk of response.body) {
    size += chunk.length;
    if (size > MAX_IMAGE) throw new Error('Captcha image too large');
    chunks.push(chunk);
  }
  if (!size) throw new Error('Empty captcha image');
  return { content_type: contentType, base64: Buffer.concat(chunks).toString('base64') };
}

async function uploadedImages(input) {
  const images = [];
  try {
    const uploads = input.images ?? [];
    if (!Array.isArray(uploads) || uploads.length > 10) throw new Error('Invalid image');
    for (const image of uploads) {
      if (!image || typeof image.path !== 'string' || !isAbsolute(image.path)
          || !IMAGE_NAME.test(basename(image.path)) || !IMAGE_TYPES.has(image.type)
          || typeof image.name !== 'string' || !IMAGE_NAME.test(image.name)) throw new Error('Invalid image');
      const buffer = await readFile(image.path);
      if (!buffer.length || buffer.length > MAX_UPLOAD) throw new Error('Invalid image');
      images.push({ type: 'image', file: new File([buffer], image.name, { type: image.type }) });
    }
  } catch {
    // No DC calls have happened. Do not expose filesystem paths or original errors.
    throw Object.assign(new Error('Invalid image'), { sent: false });
  }
  return images;
}

async function writeContent(input) {
  const images = await uploadedImages(input);
  const icons = input.dccons ?? [];
  if (!Array.isArray(icons) || icons.length > MAX_WRITE_ICONS || (icons.length && input.session?.type !== 'login') || icons.some(icon =>
    !icon || !Number.isSafeInteger(icon.package_idx) || icon.package_idx < 1
      || !Number.isSafeInteger(icon.detail_idx) || icon.detail_idx < 1)) throw invalidMutation();
  const videos = input.videos ?? [];
  const textBlock = text => input.html === true ? { type: 'html', html: text } : text;
  // 서버가 본문의 [사진 N] 줄로 나눈 순서. 사진마다 정확히 한 번씩 써야 한다.
  if (input.blocks !== undefined) {
    const used = new Set();
    const count = images.length + icons.length + videos.length;
    if (!Array.isArray(input.blocks) || input.blocks.length > count * 2 + 1) throw Object.assign(new Error('Invalid blocks'), { sent: false });
    const content = input.blocks.map(block => {
      if (!block || Object.keys(block).length !== 1) throw invalidMutation();
      if (typeof block.text === 'string' && block.text.trim()) return textBlock(block.text);
      for (const [key, entries] of [['image', images], ['dccon', icons], ['video', videos]]) {
        const index = block[key];
        if (Number.isInteger(index) && index >= 0 && index < entries.length && !used.has(`${key}:${index}`)) {
          used.add(`${key}:${index}`);
          return key === 'image' ? images[index] : key === 'video'
            ? { type: 'html', html: `Dc_App_Movie_${index}` } : { dccon: index };
        }
      }
      throw Object.assign(new Error('Invalid blocks'), { sent: false });
    });
    if (used.size !== count) throw Object.assign(new Error('Invalid blocks'), { sent: false });
    return content;
  }
  if (icons.length || videos.length) throw invalidMutation();
  const text = typeof input.body === 'string' && input.body.trim() ? [textBlock(input.body)] : [];
  return input.image_position === 'bottom' ? [...text, ...images] : [...images, ...text];
}

async function uploadedVideos(input) {
  const videos = input.videos ?? [];
  if (!Array.isArray(videos) || videos.length > 3) throw invalidMutation();
  try {
    const files = [];
    for (const video of videos) {
      if (!video || typeof video.path !== 'string' || !isAbsolute(video.path)
          || !/^[A-Za-z0-9_-]+\.mp4$/.test(basename(video.path))
          || typeof video.name !== 'string' || !/^[A-Za-z0-9_-]+\.mp4$/.test(video.name)
          || video.type !== 'video/mp4') throw invalidMutation();
      const bytes = await readFile(video.path);
      if (bytes.length < 16 || bytes.length > 20 * 1024 * 1024 || bytes.toString('ascii', 4, 8) !== 'ftyp'
          || !['isom', 'iso2', 'mp41', 'mp42', 'avc1', 'M4V '].includes(bytes.toString('ascii', 8, 12))) throw invalidMutation();
      files.push(new File([bytes], video.name, { type: video.type }));
    }
    return files;
  } catch {
    throw invalidMutation();
  }
}

function acceptedPrestep(result) {
  if ([false, 'false'].includes(result?.result)) {
    throw Object.assign(new Error('DC rejected preparation'), { name: 'ApiError', cause: result.cause, sent: false });
  }
  return result;
}

async function prepareWrite(input, content, videos) {
  try {
    const options = input.options ?? {};
    const extra = { secret: options.secret ? options.secret_password ?? true : false,
      autoDeleteTime: options.auto_delete };
    // Insert calls use the pinned login session, but content follows marker order.
    const icons = [];
    for (const icon of input.dccons ?? []) {
      const result = acceptedPrestep(await dc.dccons.insert({ package_idx: icon.package_idx, detail_idx: icon.detail_idx }));
      if (typeof result.img_tag !== 'string' || !result.img_tag) throw invalidMutation();
      icons.push({ type: 'dccon', tag: result.img_tag, detailIdx: icon.detail_idx, packageIdx: icon.package_idx });
    }
    content = content.map(block => Number.isInteger(block?.dccon) ? icons[block.dccon] : block);
    if (input.poll) {
      const poll = input.poll;
      const result = acceptedPrestep(await dc.articles.createPoll({ gallery: input.gallery, title: poll.title,
        items: poll.items, multiple: poll.multiple, preview: poll.preview, endDate: poll.end_date, permission: 'A' }));
      if (typeof result.cause !== 'string' || !result.cause) throw invalidMutation();
      extra.vote = result.cause;
      // Official h6 write builder emits a separate raw memo block at poll position.
      // The form has one post-level poll, so place that block after the body.
      content.push({ type: 'html', html: 'Dc_App_Vote' });
    }
    if (videos.length) {
      extra.movies = [];
      for (const video of videos) {
        const upload = acceptedPrestep(await dc.uploads.movie(input.gallery, video));
        if (!upload.file_no || !upload.thum_url_arr?.[0] || !(upload.width > 0) || !(upload.height > 0)) {
          if (upload.msg) throw Object.assign(new Error('Movie rejected'), { name: 'ApiError', cause: upload.msg });
          throw invalidMutation();
        }
        const info = acceptedPrestep(await dc.uploads.movieInfo({ gallery: input.gallery,
          thumbnail: upload.thum_url_arr[0], width: upload.width, height: upload.height, allowDownload: false }));
        if (!info.mv_no || !info.mv_token) throw invalidMutation();
        extra.movies.push(`${info.mv_no}|${info.mv_token}|${upload.file_no}`);
      }
    }
    return { ...extra, content };
  } catch (error) {
    error.sent = false;
    throw error;
  }
}

async function dcconPackages(account) {
  const state = accounts[account];
  if (state.dccons && state.dccons.expires > performance.now()) return state.dccons.data;
  const result = acceptedPrestep(await dc.dccons.list());
  const groups = new Map();
  // Charge each projected record (including JSON escaping and separators)
  // once. Leave room in Python's 400000-byte frame for the IPC envelope.
  let remaining = 399900;
  const charge = record => {
    remaining -= Buffer.byteLength(JSON.stringify(record)) + 1;
    if (remaining < 0) throw Object.assign(new Error('DCcon list too large'), { name: 'ReplyTooLarge', sent: false });
  };
  for (const tab of result.tab ?? []) {
    if (!Number.isSafeInteger(tab.package_idx) || tab.package_idx < 1 || groups.has(tab.package_idx)) continue;
    const pack = { package_idx: tab.package_idx, title: tab.title ?? '', icons: [] };
    charge(pack);
    groups.set(tab.package_idx, pack);
  }
  for (const row of result.list ?? []) {
    for (const icon of Array.isArray(row) ? row : [row]) {
      const pack = groups.get(icon.package_idx);
      if (!pack || !Number.isSafeInteger(icon.detail_idx) || icon.detail_idx < 1 || typeof icon.img !== 'string') continue;
      const entry = { detail_idx: icon.detail_idx, title: icon.title ?? '', image_url: icon.img };
      charge(entry);
      pack.icons.push(entry);
    }
  }
  const data = { result: true, packages: [...groups.values()] };
  state.dccons = { expires: performance.now() + 180000, data };
  return data;
}

// 댓글 요청을 디시에 보내기 전에 확인한다. 답글은 부모 댓글 번호와 그 작성자 아이디(유동은 빈 값)를 쓴다.
function commentArgs(input) {
  const invalid = () => Object.assign(new Error('Invalid comment'), { sent: false });
  if (!/^[A-Za-z0-9_]{1,80}$/.test(input.gallery) || !Number.isSafeInteger(input.no) || input.no < 1) throw invalid();
  if (typeof input.content !== 'string' || !input.content.trim() || [...input.content].length > COMMENT_MAX) throw invalid();
  if ((input.mention !== undefined && typeof input.mention !== 'boolean') || (input.mention && !input.parent)) throw invalid();
  if (input.parent === undefined || input.parent === null) return { content: input.content, parent: undefined };
  const { comment_no: commentNo, user_id: userId } = input.parent;
  if (!Number.isSafeInteger(commentNo) || commentNo < 1 || typeof userId !== 'string' || !/^[A-Za-z0-9_]{0,40}$/.test(userId)) throw invalid();
  return { content: input.content, parent: { comment_no: commentNo, user_id: userId } };
}

const invalidMutation = () => Object.assign(new Error('Invalid request'), { sent: false });
const staleMutation = () => Object.assign(new Error('Stale snapshot'), { name: 'WorkerError', cause: 'stale', sent: false });

function mutationArgs(input) {
  const session = input.session;
  if (typeof input.gallery !== 'string' || !/^[A-Za-z0-9_]{1,80}$/.test(input.gallery)
      || !Number.isSafeInteger(input.no) || input.no < 1
      || (session?.type !== 'login' && (session?.type !== 'anonymous' || typeof session.nickname !== 'string'
      || !session.nickname.trim() || [...session.nickname].length > 20
      || typeof session.password !== 'string' || !session.password.trim()
      || [...session.password].length < 2 || [...session.password].length > 20))) throw invalidMutation();
  if (input.op === 'comment_delete' && (!Number.isSafeInteger(input.comment_no) || input.comment_no < 1)) throw invalidMutation();
  if (input.op !== 'modify') return;
  if (typeof input.subject !== 'string' || !input.subject.trim() || [...input.subject].length > 40
      || typeof input.fingerprint !== 'string' || !/^[a-f0-9]{64}$/i.test(input.fingerprint)
      || !Array.isArray(input.blocks) || !input.blocks.length) throw invalidMutation();
  if (input.head != null && (!Number.isSafeInteger(input.head.no) || input.head.no < 0
      || typeof input.head.name !== 'string' || input.head.name.length > 80)) throw invalidMutation();
  if (input.captcha != null && (typeof input.captcha.key !== 'string' || !/^[a-f0-9]{16}$/.test(input.captcha.key)
      || typeof input.captcha.code !== 'string' || !input.captcha.code.trim() || [...input.captcha.code].length > 10)) throw invalidMutation();
  const keeps = new Set(), images = new Set();
  let textLength = 0;
  for (const block of input.blocks) {
    if (!block || typeof block !== 'object' || Object.keys(block).length !== 1) throw invalidMutation();
    if (typeof block.text === 'string' && block.text.trim()) textLength += [...block.text].length;
    else if (Number.isSafeInteger(block.keep) && block.keep >= 0 && !keeps.has(block.keep)) keeps.add(block.keep);
    else if (Number.isSafeInteger(block.image) && block.image >= 0 && !images.has(block.image)) images.add(block.image);
    else throw invalidMutation();
  }
  const uploads = input.images ?? [];
  if (textLength > 10000 || !Array.isArray(uploads) || images.size !== uploads.length
      || [...images].some(index => index >= uploads.length)) throw invalidMutation();
}

function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === 'object') return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]));
  return value;
}

function isPhotoBlock(html, files) {
  // Provisional: the live photo memo/file sample decides this format.
  return /<img\b/i.test(html);
}

function deletedFiles(info, removedPhotoBlockIndexes) {
  // Provisional: the live photo memo/file sample decides file IDs. Never guess deletions.
  return [];
}

function modifySnapshot(info) {
  const memo = info.memo ?? [], files = info.file ?? [];
  const htmlBlocks = memo.flatMap(block => Object.entries(block))
    .filter(([key]) => /^memo_block_\d+$/.test(key))
    .sort(([a], [b]) => Number(a.slice(11)) - Number(b.slice(11)))
    .map(([, value]) => decodeHtml(value));
  const blocks = htmlBlocks.map((html, index) => {
    if (isPhotoBlock(html, files)) {
      const src = /<img\b[^>]*?\s+src\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/i.exec(html);
      return { kind: 'photo', index, url: src ? decodeHtml(src[1] ?? src[2] ?? src[3]) : null };
    }
    const plain = /^<div>((?:[^<]|<br\s*\/?>)*)<\/div>$/i.exec(html);
    if (plain) return { kind: 'text', text: decodeHtml(plain[1].replace(/<br\s*\/?>/gi, '\n')) };
    return { kind: 'html', index, preview: [...decodeHtml(html.replace(/<[^>]*>/g, ''))].slice(0, 80).join('') };
  });
  const reason = [true, 'true', 1, '1'].includes(info.secret) ? 'secret'
    : info.poll?.length ? 'poll' : info.movie?.length ? 'movie' : info.aiImg?.length ? 'ai_image' : null;
  const fingerprint = createHash('sha256').update(JSON.stringify(canonical({ subject: info.subject ?? '', memo, file: files }))).digest('hex');
  const head = Array.isArray(info.head_text) ? info.head_text.find(entry => entry?.no === info.headid) : null;
  return {
    htmlBlocks,
    normalized: { result: true, subject: info.subject ?? '', head_id: Number.isInteger(info.headid) ? info.headid : null,
      head_name: typeof head?.name === 'string' ? head.name : null,
      blocks, fingerprint, editable: reason === null, reason },
  };
}

async function modifyContent(input, images) {
  let info;
  try {
    info = await dc.articles.modifyInfo(input.gallery, input.no);
  } catch (error) {
    // Loading the snapshot is not a mutation, even if its transport fails.
    error.sent = false;
    throw error;
  }
  if ([false, 'false'].includes(info.result)) return { rejection: info };
  const snapshot = modifySnapshot(info);
  if (!snapshot.normalized.editable || snapshot.normalized.fingerprint !== input.fingerprint.toLowerCase()) throw staleMutation();
  const kept = new Set();
  const content = input.blocks.map(block => {
    if (block.text !== undefined) return block.text;
    if (block.image !== undefined) return images[block.image];
    if (block.keep >= snapshot.htmlBlocks.length) throw invalidMutation();
    kept.add(block.keep);
    return { type: 'html', html: snapshot.htmlBlocks[block.keep] };
  });
  const removed = snapshot.normalized.blocks.filter(block => block.kind === 'photo' && !kept.has(block.index)).map(block => block.index);
  return { content, deleteFiles: deletedFiles(info, removed), autoDeleteTime: info.auto_del_time,
    ...([true, 'true', 1, '1'].includes(info.fix) ? { fix: true } : {}) };
}

async function handle(input) {
  try {
    return await dispatch(input);
  } catch (error) {
    if (input.session?.type === 'login' && error.name === 'AuthExpiredError' && error.kind === 'login') {
      const account = selectedAccount(input.session);
      accounts[account].session = null;
      accounts[account].dccons = null;
      accounts[account].reason = 'expired';
      throw loginNeeded('expired', account);
    }
    throw error;
  } finally {
    dc.session = null;
  }
}

async function dispatch(input) {
  const account = input.session?.type === 'login' ? selectedAccount(input.session) : null;
  if (input.op === 'ping') return { ready: true };
  if (input.op === 'account_status') return accountStatus();
  if (input.op === 'account_login') return accountLogin(input);
  if (input.op === 'captcha') return captchaImage(input);
  if (input.op === 'pc_vote_captcha') return pcVoteCaptcha(input, operationSignal);
  // 글 하나를 앱 API로 열어 이 갤러리의 추천 설정만 읽는다. 투표는 보내지 않는다.
  if (input.op === 'vote_info') {
    if (!/^[A-Za-z0-9_]{1,80}$/.test(input.gallery) || !Number.isSafeInteger(input.no) || input.no < 1) throw new Error('Invalid vote info request');
    try {
      const response = await dc.articles.read(input.gallery, input.no);
      if ([false, 'false'].includes(response.result)) return response;
      const info = response.view_info || {};
      const main = response.view_main || {};
      return {
        // 이름과 달리 nonrecomm_use가 true면 비추천을 끈 갤러리다(PC 화면의 비추천 버튼과 대조함).
        down: main.nonrecomm_use !== true,
        captcha: info.recommend_captcha === true,
      };
    } finally {
      await saveCredentials().catch(() => process.stderr.write('DC credential save failed\n'));
    }
  }
  if (input.op === 'gallery_info') {
    if (!/^[A-Za-z0-9_]{1,80}$/.test(input.gallery)) throw new Error('Invalid gallery request');
    try {
      const response = await dc.articles.list({ gallery: input.gallery, page: 1 });
      if ([false, 'false'].includes(response.result)) return response;
      const info = response.gall_info?.[0] || {};
      const heads = (Array.isArray(info.head_text) ? info.head_text : [])
        .filter(head => head && Number.isInteger(head.no) && typeof head.name === 'string' && Number.isInteger(head.level))
        .map(({ no, name, level }) => ({ no, name, level }));
      return { heads, no_write: Boolean(info.no_write), captcha: Boolean(info.captcha) };
    } finally {
      await saveCredentials().catch(() => process.stderr.write('DC credential save failed\n'));
    }
  }
  const mutation = ['delete', 'comment_delete', 'modify_info', 'modify'].includes(input.op);
  if (!['write', 'comment', 'upvote', 'downvote', 'dccons'].includes(input.op) && !mutation) throw new Error('Unsupported operation');
  if (input.op === 'dccons' && !account) throw invalidMutation();
  // PC 쿠키 세션은 유동 추천만 지원한다. 계정 추천을 유동으로 보내면 안 된다.
  if (input.pc !== undefined && ['upvote', 'downvote'].includes(input.op)) {
    if (account) throw invalidMutation();
    return pcVote(input, input.op === 'upvote' ? 'U' : 'D', operationSignal);
  }
  let content;
  let comment;
  let images;
  let videos = [];
  let preparedWrite;
  if (mutation) {
    if (input.op === 'modify' && ['html', 'options', 'poll', 'dccons', 'videos'].some(key => Object.hasOwn(input, key))) throw invalidMutation();
    mutationArgs(input);
    if (input.op === 'modify') images = await uploadedImages(input);
  }
  if (input.op === 'write' || input.op === 'comment' || mutation) {
    if (!['anonymous', 'login'].includes(input.session?.type)) throw new Error('Unsupported session');
    if (input.op === 'write') {
      videos = await uploadedVideos(input);
      content = await writeContent(input);
    }
    else if (input.op === 'comment') comment = commentArgs(input);
    if (!account) dc.useAnonymous(input.session.nickname, input.session.password);
  }
  if (account) {
    const state = accounts[account];
    if (state.blocked) throw loginNeeded(state.reason, account);
    if (!state.session) await accountLogin({ account });
    dc.session = state.session;
  }
  try {
    try {
      await settled();
    } catch (error) {
      error.sent = false;
      throw error;
    }
    if (input.op === 'dccons') return await dcconPackages(account);
    if (input.op === 'modify_info') {
      const info = await dc.articles.modifyInfo(input.gallery, input.no);
      return [false, 'false'].includes(info.result) ? info : modifySnapshot(info).normalized;
    }
    if (input.op === 'modify') {
      let prepared;
      try {
        prepared = await modifyContent(input, images);
      } catch (error) {
        error.sent = false;
        throw error;
      }
      if (prepared.rejection) return prepared.rejection;
      checkNotSent();
      return await dc.articles.write({ gallery: input.gallery, articleNo: input.no, subject: input.subject,
        headText: input.head, captcha: input.captcha, useGalleryNickname: false, ...prepared });
    }
    if (input.op === 'write') {
      preparedWrite = await prepareWrite(input, content, videos);
      writeNoRepost = input.options?.no_repost === true;
    }
    const send = () => {
      checkNotSent();
      if (input.op === 'delete') return dc.articles.delete(input.gallery, input.no);
      if (input.op === 'comment_delete') return dc.comments.delete(input.gallery, input.no, input.comment_no);
      if (input.op === 'write') return dc.articles.write({ gallery: input.gallery, subject: input.subject, ...preparedWrite, headText: input.head, captcha: input.captcha, validateOnly: input.validateOnly === true, useGalleryNickname: false });
      if (input.op === 'comment') return dc.comments.write(input.gallery, input.no, comment.content, { parent: comment.parent, mention: input.mention, captcha: input.captcha ?? undefined, useGalleryNickname: false })
        .then(result => input.session?.type === 'login'
          ? { ...result, author: { name: accounts[account].session.result?.name ?? null, user_id: accounts[account].session.userId } } : result);
      return input.op === 'upvote'
        ? dc.articles.upvote(input.gallery, input.no, input.captcha)
        : dc.articles.downvote(input.gallery, input.no, input.captcha);
    };
    try {
      return await send();
    } catch (error) {
      // 새로 받은 app_id가 자리 잡기 전이면 디시가 이 문구로 거절한다. 받지 않은 요청이라 한 번만 다시 보낸다.
      if (error.cause !== '잠시후 다시 이용해주세요.' || appIdAge() >= 20000) throw error;
      try {
        await sleep(3000);
      } catch (waitError) {
        waitError.sent = false; // The first send received a definite rejection.
        throw waitError;
      }
      return await send();
    }
  } finally {
    writeNoRepost = null;
    dc.session = null;
    // A persistence failure after a successful write must not invite a duplicate write.
    await saveCredentials().catch(() => process.stderr.write('DC credential save failed\n'));
  }
}

// Await each line: the package holds a mutable session shared by all operations.
for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  let input;
  let result;
  loginAttempted = false;
  try {
    input = JSON.parse(line);
    if (Number.isFinite(input.budget_ms)) {
      const ms = Math.min(input.budget_ms, (input.expires_ms ?? Infinity) - Date.now());
      operationSignal = ms > 0 ? AbortSignal.timeout(ms) : AbortSignal.abort();
      checkNotSent();
    }
    let data = await handle(input);
    if ([false, 'false'].includes(data?.result)) {
      if (updateRequired(data)) throw Object.assign(new Error('Update required'), { reason: 'update_required' });
      if (input.session?.type === 'login' && captchaRejection(data)) {
        throw Object.assign(new Error('Captcha required'), { name: 'CaptchaRequiredError' });
      }
      if (input.session?.type === 'login') {
        const cause = ['stale', '잠시후 다시 이용해주세요.', '잠시 후 다시 시도해 주세요.'].includes(data.cause)
          ? data.cause : '디시에서 요청을 받지 않았어요.';
        data = { result: false, cause, ...diagnostic(input, data.cause),
          ...([true, 'true', 1, '1'].includes(data.carrier_vpn_ban) ? { carrier_vpn_ban: true } : {}) };
      }
    }
    result = { id: input.id, ok: true, data };
  } catch (error) {
    if (interrupted(error)) {
      result = { id: input.id, ok: false, error: { name: 'WorkerError', reason: 'deadline',
        ...(!ACCOUNT_MUTATIONS.has(input.op) || error.sent === false ? { sent: false } : {}) } };
    } else if (updateRequired(error)) {
      // Only a fixed category crosses the login/error sanitization boundary.
      result = { id: input?.id ?? null, ok: false, error: { name: 'WorkerError', reason: 'update_required' } };
    } else if (input?.session?.type === 'login' && isCaptchaError(error)) {
      result = { id: input.id, ok: false, error: { name: 'CaptchaRequiredError', cause: '보안 코드를 입력해 주세요.',
        ...(error.sent === false ? { sent: false } : {}) } };
    } else {
      const apiError = ['ApiError', 'CaptchaRequiredError', 'AuthExpiredError'].includes(error.name);
      const raw = Array.isArray(error.response) ? error.response[0] : error.response;
      const vpnBan = apiError && raw && typeof raw === 'object' && [true, 'true', 1, '1'].includes(raw.carrier_vpn_ban);
      const account = input?.session?.type === 'login';
      result = { id: input?.id ?? null, ok: false, error: {
        name: apiError || ['HTTPError', 'ReplyTooLarge'].includes(error.name) ? error.name : 'WorkerError',
        cause: apiError && typeof error.cause === 'string' ? error.cause
          : error.name === 'WorkerError' && error.sent === false && error.cause === 'stale' ? 'stale' : '',
        status: Number.isInteger(error.status) ? error.status : null,
        ...(vpnBan ? { vpn_ban: true } : {}),
        ...(error.sent === false ? { sent: false } : {}),
        ...diagnostic(input, error.cause),
      } };
      if (account && apiError && !['잠시후 다시 이용해주세요.', '잠시 후 다시 시도해 주세요.'].includes(result.error.cause)) {
        result.error.cause = '디시에서 요청을 받지 않았어요.';
      }
      if (error.name === 'LoginNeeded') result.error = {
        name: 'LoginNeeded', reason: error.reason, account: error.account, sent: false,
        ...(error.captcha_key ? { captcha_key: error.captcha_key } : {}),
      };
      if (error.name === 'LoginCooldown') result.error = {
        name: 'LoginCooldown', retry_after: error.retry_after, sent: false,
      };
      if (error.name === 'AccountInvalid') result.error = { name: 'AccountInvalid', sent: false };
    }
  }
  operationSignal = undefined;
  process.stdout.write(`${JSON.stringify(result)}\n`);
}
