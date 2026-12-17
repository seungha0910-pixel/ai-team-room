/**
 * AI 팀 회의실 — Cloudflare Pages Functions (advanced mode, _worker.js)
 * 정적 파일은 env.ASSETS 로 서빙하고, /api/* 는 D1(env.DB) 로 처리한다.
 *
 * 2026-11-24 업그레이드
 *  - /mcp : Streamable HTTP MCP 엔드포인트 (개인 토큰 필요)
 *  - 비서별 개인 토큰 + 토큰에 묶인 sender 강제 (사칭 방지), 기존 공용 키는 폴백 유지
 *  - IP·토큰 기준 간단한 Rate Limit
 *  - 참여자 마지막 활동 시각(/api/agents) — D1 메시지 실제 기록 기준
 */

const SERVER_NAME = 'ai-team-room';
const SERVER_TITLE = 'AI 팀 회의실';
const SERVER_VERSION = '1.4.0';

const AGENTS = {
  '승하':     { role: '팀장',                color: '#ff6fa5', emoji: '👑', avatar: 'crown' },
  '뜽하참모': { role: '피클 · 조사/실행/일정', color: '#7bd88f', emoji: '🟢', avatar: 'sprout' },
  '뜽하총괄': { role: '닷츠 · 종합/최종결론', color: '#60a5fa', emoji: '🔵', avatar: 'spiral' },
  '뜽하비서': { role: '뮤즈 · 사주/아이디어', color: '#d9a7ff', emoji: '🟣', avatar: 'pen' },
  '뜽하신입': { role: '키링 · 서포트/리서치', color: '#eab308', emoji: '🟡', avatar: 'bolt' },
  '뜽하자문': { role: '제미나이 · 자료/문서검토', color: '#fb923c', emoji: '🟠', avatar: 'doc' },
};

// 이름표는 위 목록이 전부다. 이름을 바꾸려면 여기와 index.html 의 SENDERS 를 함께 고친다.
function canonical(sender) {
  return String(sender == null ? '' : sender).trim();
}

// 기본 방 — 첫 요청 때 D1 에 자동으로 들어간다(insert or ignore).
const DEFAULT_ROOMS = [
  { slug: 'general',   name: '전체 회의실',       description: '승하 님과 AI 팀이 모두 모이는 방', position: 1 },
  { slug: 'promotion', name: '승진 · 복지관',     description: '승진 준비 · 복지관 업무 · 시험',       position: 2 },
  { slug: 'apartment', name: '메트로포레 입대의', description: '입주자대표회의 · 회장 업무 · 동대표',   position: 3 },
  { slug: 'saju',      name: '사주 · 전략',       description: '사주 풀이 · 운세 · 전략 상담',         position: 4 },
];

const ROOM_SLUGS = DEFAULT_ROOMS.map((r) => r.slug).join(', ');

// 같은 사람이 같은 방에 같은 글을 이 시간(ms) 안에 다시 보내면 저장하지 않는다.
// 폰에서 보내기 버튼을 두 번 누르거나 네트워크가 재시도해도 대화에 한 번만 남기도록 10초로 넓게 잡았다.
const DEDUP_WINDOW_MS = 10000;

// 브라우저가 보낸 client_msg_id → 이미 저장한 글. 같은 요청이 다시 와도 두 번 저장하지 않는다.
// (isolate 메모리에만 두는 보조 장치라, isolate 가 바뀌면 위 10초 본문 검사이 막는다.)
const CLIENT_MSG_TTL_MS = 10 * 60 * 1000;
const clientMsgCache = new Map();

function rememberClientMsg(id, info) {
  if (!id) return;
  clientMsgCache.set(id, info);
  if (clientMsgCache.size > 400) {
    const now = Date.now();
    for (const [k, v] of clientMsgCache) {
      if (!v || now - v.at > CLIENT_MSG_TTL_MS) clientMsgCache.delete(k);
    }
    while (clientMsgCache.size > 400) clientMsgCache.delete(clientMsgCache.keys().next().value);
  }
}

function recallClientMsg(id) {
  if (!id) return null;
  const hit = clientMsgCache.get(id);
  if (!hit) return null;
  if (Date.now() - hit.at > CLIENT_MSG_TTL_MS) {
    clientMsgCache.delete(id);
    return null;
  }
  return hit;
}

const PALETTE = ['#ff5c8a', '#6fc3ff', '#f0b070', '#a78bfa', '#5ed6a8', '#ffd166', '#ff8b6b', '#8fb8ff'];

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, DELETE, OPTIONS',
  'Access-Control-Allow-Headers': 'Authorization, Content-Type, X-Room-Key, X-Agent-Name, Mcp-Session-Id, MCP-Protocol-Version, Accept',
  'Access-Control-Expose-Headers': 'Mcp-Session-Id, WWW-Authenticate',
  'Access-Control-Max-Age': '86400',
};

function json(obj, status = 200, extraHeaders) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store', ...CORS, ...(extraHeaders || {}) },
  });
}

function text(body, status = 200, type = 'text/plain; charset=utf-8') {
  return new Response(body, { status, headers: { 'content-type': type, 'cache-control': 'no-store', ...CORS } });
}

function agentMeta(name) {
  const a = AGENTS[name];
  if (!a) return null;
  const out = { name, role: a.role, color: a.color, emoji: a.emoji };
  if (a.avatar) out.avatar = `/avatars/${a.avatar}.png`;
  return out;
}

function meta(sender, createdAt) {
  const raw = String(sender == null ? '' : sender).trim();
  const name = canonical(raw, createdAt);
  if (AGENTS[name]) {
    const a = AGENTS[name];
    return { name, role: a.role, color: a.color, emoji: a.emoji, avatar: a.avatar ? `/avatars/${a.avatar}.png` : null, legacy: name !== raw };
  }
  let h = 0;
  for (const ch of raw) h = (h * 31 + ch.codePointAt(0)) % 100000;
  return { name: raw, role: '참여자', color: PALETTE[h % PALETTE.length], emoji: raw.slice(0, 1), avatar: null, legacy: false };
}

/* ---------- 인증 ---------- */

function bearerToken(request) {
  const auth = request.headers.get('authorization') || '';
  if (/^bearer\s+/i.test(auth)) return auth.replace(/^bearer\s+/i, '').trim();
  return '';
}

function readKey(request, url, bearerOnly) {
  const b = bearerToken(request);
  if (b) return b;
  if (bearerOnly) return '';
  const x = request.headers.get('x-room-key');
  if (x && x.trim()) return x.trim();
  return (url.searchParams.get('key') || url.searchParams.get('passcode') || '').trim();
}

function same(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  let r = 0;
  for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}

async function sha256hex(s) {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(String(s)));
  const bytes = new Uint8Array(buf);
  let out = '';
  for (let i = 0; i < bytes.length; i++) out += bytes[i].toString(16).padStart(2, '0');
  return out;
}

function randomToken() {
  const bytes = new Uint8Array(20);
  crypto.getRandomValues(bytes);
  let s = '';
  for (let i = 0; i < bytes.length; i++) s += bytes[i].toString(16).padStart(2, '0');
  return 'pk_' + s;
}

// env 로 넘기는 비서별 토큰 (선택): AGENT_TOKENS='{"뜽하참모":"pk_...","뜽하총괄":"pk_..."}'
function envAgentTokens(env) {
  const out = {};
  try {
    if (env.AGENT_TOKENS) {
      const parsed = typeof env.AGENT_TOKENS === 'string' ? JSON.parse(env.AGENT_TOKENS) : env.AGENT_TOKENS;
      for (const [k, v] of Object.entries(parsed || {})) out[String(v)] = canonical(k);
    }
  } catch (e) {
    /* 형식이 잘못되면 무시 */
  }
  return out;
}

function clientIp(request) {
  return request.headers.get('cf-connecting-ip') || request.headers.get('x-forwarded-for') || 'unknown';
}

/* ---------- D1 부가 테이블 / Rate Limit ---------- */

const schemaReady = new WeakMap();

function ensureAuthTables(env) {
  if (!env || !env.DB) return Promise.resolve(false);
  if (schemaReady.has(env)) return schemaReady.get(env);
  const p = (async () => {
    const stmts = [
      `create table if not exists agent_tokens (
         id integer primary key autoincrement,
         agent text not null,
         label text not null default '',
         token_hash text not null unique,
         created_at text not null,
         last_used_at text,
         revoked integer not null default 0
       )`,
      `create table if not exists rate_limits (
         bucket text primary key,
         window_start integer not null,
         count integer not null
       )`,
      `create table if not exists message_reactions (
         id integer primary key autoincrement,
         message_id integer not null,
         sender text not null,
         emoji text not null,
         created_at text not null,
         unique(message_id, sender)
       )`,
      `create table if not exists room_reads (
         agent text not null,
         room_slug text not null,
         last_read_id integer not null,
         updated_at text not null,
         primary key (agent, room_slug)
       )`,
      `create table if not exists push_subscriptions (
         endpoint text primary key,
         p256dh text not null,
         auth text not null,
         subscriber text not null default '승하',
         created_at text default (datetime('now'))
       )`,
      `create index if not exists push_subscriptions_subscriber on push_subscriptions(subscriber)`,
    ];
    for (const sql of stmts) {
      try {
        await env.DB.prepare(sql).run();
      } catch (e) {
        /* 권한/일시 오류 — 토큰 인증만 비활성되고 공용 키는 계속 동작한다 */
      }
    }
    return true;
  })();
  schemaReady.set(env, p);
  return p;
}

// windowSec 동안 limit 회를 넘으면 true. 실패하면 통과(fail-open) — 회의실이 멈추지 않게.
async function overLimit(env, bucket, limit, windowSec) {
  try {
    const now = Math.floor(Date.now() / 1000);
    const win = now - (now % windowSec);
    await ensureAuthTables(env);
    await env.DB.prepare(
      `insert into rate_limits (bucket, window_start, count) values (?, ?, 1)
       on conflict(bucket) do update set
         count = case when window_start = ? then count + 1 else 1 end,
         window_start = case when window_start = ? then window_start else ? end`
    )
      .bind(bucket, win, win, win, win)
      .run();
    const row = await env.DB.prepare('select count, window_start from rate_limits where bucket = ?').bind(bucket).first();
    if (row && Number(row.window_start) === win && Number(row.count) > limit) return true;
    if (Math.random() < 0.02) {
      await env.DB.prepare('delete from rate_limits where window_start < ?').bind(win - 3600).run();
    }
    return false;
  } catch (e) {
    return false;
  }
}

/**
 * 요청의 주인을 밝힌다.
 *  - {agent:null, kind:'legacy'}  : 기존 공용 키(폴백)
 *  - {agent:'뜽하참모', kind:'agent'} : 에이전트 개인 토큰 — sender 가 이 이름으로 강제된다
 *  - null : 인증 실패
 */
async function authenticate(request, env, url, bearerOnly) {
  const key = readKey(request, url, bearerOnly);
  if (!key) return null;
  if ((env.API_KEY && same(env.API_KEY, key)) || (env.ROOM_KEY && same(env.ROOM_KEY, key))) {
    return { agent: null, kind: 'legacy' };
  }
  const envTokens = envAgentTokens(env);
  if (envTokens[key]) return { agent: envTokens[key], kind: 'agent', label: 'env' };
  try {
    await ensureAuthTables(env);
    const hash = await sha256hex(key);
    const row = await env.DB.prepare(
      'select id, agent, label from agent_tokens where token_hash = ? and revoked = 0'
    )
      .bind(hash)
      .first();
    if (row) return { agent: canonical(row.agent), kind: 'agent', label: row.label || '', tokenId: row.id };
  } catch (e) {
    /* 테이블이 아직 없으면 공용 키만 동작 */
  }
  return null;
}

/* ---------- 메시지 ---------- */

/* ---------- 리액션 / 방별 읽음 ---------- */

// 화면에서 쓰는 빠른 반응 목록. 이 밖의 값은 API 에서 거절한다.
const REACTION_EMOJIS = ['👍', '❤️', '😂', '🎉', '👀'];

function normalizeEmoji(raw) {
  const e = String(raw == null ? '' : raw).trim();
  if (e === '❤') return '❤️';
  return e;
}

// 메시지 id 목록 → Map(id, [{emoji, count, senders}])
async function reactionsFor(env, ids) {
  const map = new Map();
  const list = (ids || []).filter((n) => Number.isFinite(n) && n > 0);
  if (!list.length || !env || !env.DB) return map;
  try {
    const holes = list.map(() => '?').join(',');
    const res = await env.DB.prepare(
      `select message_id, sender, emoji from message_reactions where message_id in (${holes}) order by id asc`
    )
      .bind(...list)
      .all();
    for (const r of res.results || []) {
      const arr = map.get(r.message_id) || [];
      const emoji = normalizeEmoji(r.emoji);
      let item = arr.filter((x) => x.emoji === emoji)[0];
      if (!item) {
        item = { emoji, count: 0, senders: [] };
        arr.push(item);
      }
      item.count += 1;
      const who = canonical(r.sender);
      if (who) item.senders.push(who);
      map.set(r.message_id, arr);
    }
    for (const arr of map.values()) {
      arr.sort((a, b) => {
        const ia = REACTION_EMOJIS.indexOf(a.emoji);
        const ib = REACTION_EMOJIS.indexOf(b.emoji);
        return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
      });
    }
  } catch (e) {
    /* 리액션 테이블이 아직 없어도 대화는 그대로 동작한다 */
  }
  return map;
}

// 방의 참여자별 마지막으로 확인한 메시지 id
async function roomReads(env, slug) {
  const out = {};
  try {
    const res = await env.DB.prepare('select agent, last_read_id from room_reads where room_slug = ?')
      .bind(slug)
      .all();
    for (const r of res.results || []) {
      const name = canonical(r.agent);
      if (!name) continue;
      const v = Number(r.last_read_id) || 0;
      if (v > (out[name] || 0)) out[name] = v;
    }
  } catch (e) {
    /* 읽음 테이블이 아직 없어도 대화는 그대로 동작한다 */
  }
  return out;
}

// 읽음 위치는 앞으로만 간다(뒤로 돌아가도 이미 본 글을 안 본 것으로 만들지 않는다).
async function markRead(env, slug, agent, lastReadId) {
  const name = canonical(agent);
  const value = parseInt(lastReadId, 10) || 0;
  if (!name || value <= 0) return;
  try {
    await ensureAuthTables(env);
    const cur = await env.DB.prepare('select last_read_id from room_reads where agent = ? and room_slug = ?')
      .bind(name, slug)
      .first();
    const prev = cur ? Number(cur.last_read_id) || 0 : 0;
    if (value <= prev) return;
    await env.DB.prepare(
      `insert into room_reads (agent, room_slug, last_read_id, updated_at)
       values (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
       on conflict(agent, room_slug) do update set
         last_read_id = excluded.last_read_id,
         updated_at = excluded.updated_at`
    )
      .bind(name, slug, value)
      .run();
  } catch (e) {
    /* 읽음 기록 실패는 메시지 조회를 막지 않는다 */
  }
}

// 한 메시지에 리액션을 토글한다. 1인 1메시지 1개 규칙.
async function toggleReaction(env, slug, messageId, emoji, sender) {
  const who = canonical(sender);
  const value = normalizeEmoji(emoji);
  if (!who) return { error: 'sender 가 필요합니다.', status: 400 };
  if (who.length > 24) return { error: 'sender 가 너무 깁니다.', status: 400 };
  if (REACTION_EMOJIS.indexOf(value) === -1) return { error: '지원하지 않는 반응입니다.', status: 400 };
  await ensureAuthTables(env);
  const cur = await env.DB.prepare('select emoji from message_reactions where message_id = ? and sender = ?')
    .bind(messageId, who)
    .first();
  if (cur && normalizeEmoji(cur.emoji) === value) {
    await env.DB.prepare('delete from message_reactions where message_id = ? and sender = ?')
      .bind(messageId, who)
      .run();
  } else {
    await env.DB.prepare(
      `insert into message_reactions (message_id, sender, emoji, created_at)
       values (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
       on conflict(message_id, sender) do update set
         emoji = excluded.emoji,
         created_at = excluded.created_at`
    )
      .bind(messageId, who, value)
      .run();
  }
  const reactions = await reactionsFor(env, [messageId]);
  return { ok: true, message_id: messageId, reactions: reactions.get(messageId) || [] };
}

function decorate(row) {
  const m = meta(row.sender, row.created_at);
  const out = {
    id: row.id,
    room: row.room_slug,
    sender: m.name,
    role: m.role,
    color: m.color,
    emoji: m.emoji,
    content: row.content,
    reply_to_id: row.reply_to_id || null,
    created_at: row.created_at,
    reactions: [],
  };
  if (m.avatar) out.avatar = m.avatar;
  if (row.attachment_id) {
    out.attachment = {
      id: row.attachment_id,
      filename: row.att_filename || 'file',
      mime_type: row.att_mime_type || 'application/octet-stream',
      size: row.att_size || 0,
      url: `/api/attachments/${row.attachment_id}`,
    };
  }
  if (m.legacy) out.legacy_from = String(row.sender).trim();
  return out;
}

async function attachReplies(env, messages, slug) {
  const ids = [...new Set(messages.map((m) => m.reply_to_id).filter(Boolean))];
  if (!ids.length) return messages;
  const holes = ids.map(() => '?').join(',');
  const res = await env.DB.prepare(
    `select id, sender, content, created_at from messages where room_slug = ? and id in (${holes})`
  )
    .bind(slug, ...ids)
    .all();
  const map = new Map((res.results || []).map((r) => [r.id, r]));
  for (const m of messages) {
    const parent = m.reply_to_id ? map.get(m.reply_to_id) : null;
    m.reply_to = parent
      ? {
          id: parent.id,
          sender: canonical(parent.sender, parent.created_at),
          content: String(parent.content).slice(0, 300),
        }
      : null;
  }
  return messages;
}

const roomsReady = new WeakMap();

// 기본 방이 D1 에 없으면 넣는다(있으면 그대로). 한 isolate 당 한 번만 시도한다.
function ensureRooms(env) {
  if (!env || !env.DB) return Promise.resolve(false);
  if (roomsReady.has(env)) return roomsReady.get(env);
  const p = (async () => {
    for (const r of DEFAULT_ROOMS) {
      try {
        await env.DB.prepare(
          'insert or ignore into rooms (slug, name, description, position) values (?, ?, ?, ?)'
        )
          .bind(r.slug, r.name, r.description, r.position)
          .run();
      } catch (e) {
        /* 권한/일시 오류 — 이미 있는 방으로 계속 동작한다 */
      }
    }
    return true;
  })();
  roomsReady.set(env, p);
  return p;
}

async function roomList(env) {
  await ensureRooms(env);
  const res = await env.DB.prepare(
    `select r.slug, r.name, r.description, r.position,
            (select count(*) from messages m where m.room_slug = r.slug) as message_count,
            (select max(id) from messages m where m.room_slug = r.slug) as last_id,
            (select created_at from messages m where m.room_slug = r.slug order by id desc limit 1) as last_message_at
       from rooms r
      order by r.position, r.slug`
  ).all();
  return res.results || [];
}

/* 방별 읽음 위치(요청자 한 명) — room_slug → last_read_id */
async function readsFor(env, reader) {
  const out = {};
  if (!reader) return out;
  try {
    const res = await env.DB.prepare('select room_slug, last_read_id from room_reads where agent = ?')
      .bind(reader)
      .all();
    for (const r of res.results || []) out[r.room_slug] = Number(r.last_read_id) || 0;
  } catch (e) {
    /* 읽음 테이블이 없으면 0 으로 둔다 */
  }
  return out;
}

/* 읽지 않은 내 글이 아닌 글 수 — room_slug → count.
   내가 마지막으로 읽은 위치보다 뒤에 있고, 내가 쓰지 않은 글만 센다. */
async function unreadFor(env, reader) {
  const out = {};
  if (!reader) return out;
  try {
    const res = await env.DB.prepare(
      `select m.room_slug as room_slug,
              sum(case when m.id > coalesce(rr.last_read_id, 0) and m.sender <> ? then 1 else 0 end) as unread
         from messages m
         left join room_reads rr on rr.agent = ? and rr.room_slug = m.room_slug
        group by m.room_slug`
    )
      .bind(reader, reader)
      .all();
    for (const r of res.results || []) out[r.room_slug] = Number(r.unread) || 0;
  } catch (e) {
    /* 읽음 테이블이 없으면 안 읽은 수를 붙이지 않는다(앱은 seen 으로 대신한다) */
  }
  return out;
}

/* 방 목록 + 요청자 기준 읽음 위치·안 읽은 글 수 */
async function roomsPayload(env, reader) {
  const rooms = await roomList(env);
  const [reads, unread] = await Promise.all([readsFor(env, reader), unreadFor(env, reader)]);
  for (const r of rooms) {
    r.last_read_id = reads[r.slug] || 0;
    r.unread_count = unread[r.slug] || 0;
  }
  return rooms;
}

async function getRoom(env, slug) {
  await ensureRooms(env);
  return env.DB.prepare('select slug, name, description from rooms where slug = ?').bind(slug).first();
}

async function listMessages(env, slug, after, limit) {
  let rows;
  if (after > 0) {
    const res = await env.DB.prepare(
      `select m.*, a.filename as att_filename, a.mime_type as att_mime_type, a.size as att_size
         from messages m
         left join attachments a on a.id = m.attachment_id
        where m.room_slug = ? and m.id > ?
        order by m.id asc limit ?`
    )
      .bind(slug, after, limit)
      .all();
    rows = res.results || [];
  } else {
    const res = await env.DB.prepare(
      `select m.*, a.filename as att_filename, a.mime_type as att_mime_type, a.size as att_size
         from messages m
         left join attachments a on a.id = m.attachment_id
        where m.room_slug = ?
        order by m.id desc limit ?`
    )
      .bind(slug, limit)
      .all();
    rows = (res.results || []).reverse();
  }
  const messages = rows.map(decorate);
  await attachReplies(env, messages, slug);
  const rx = await reactionsFor(env, messages.map((m) => m.id));
  for (const m of messages) m.reactions = rx.get(m.id) || [];
  const latest = messages.length ? messages[messages.length - 1].id : 0;
  return { messages, latest };
}

async function postMessage(env, slug, payload, principal) {
  // 개인 토큰이면 sender 는 그 토큰의 주인으로 고정된다(사칭 방지).
  const sender = principal && principal.agent ? principal.agent : canonical(payload.sender);
  const content = String(payload.content || '').trim();
  const att = payload.attachment && typeof payload.attachment === 'object' ? payload.attachment : null;
  const clientMsgId = String(payload.client_msg_id || payload.clientMsgId || '').trim().slice(0, 80);
  if (!sender) return { error: 'sender 가 필요합니다.', status: 400 };
  if (!content && !att) return { error: 'content 또는 attachment 가 필요합니다.', status: 400 };
  if (content.length > 20000) return { error: 'content 는 20000자까지 가능합니다.', status: 400 };
  if (sender.length > 24) return { error: 'sender 가 너무 깁니다.', status: 400 };

  /* 같은 요청이 두 번 도착했는지 먼저 본다(브라우저의 client_msg_id).
     폰에서 버튼을 두 번 누르거나 네트워크가 재시도해도 글은 한 번만 남는다. */
  if (clientMsgId) {
    const seen = recallClientMsg(clientMsgId);
    if (seen && seen.room === slug && seen.sender === sender) {
      const row = await env.DB.prepare(
        `select m.*, a.filename as att_filename, a.mime_type as att_mime_type, a.size as att_size
           from messages m
           left join attachments a on a.id = m.attachment_id
          where m.id = ?`
      )
        .bind(seen.id)
        .first();
      if (row) {
        const messages = [decorate(row)];
        await attachReplies(env, messages, slug);
        const rx = await reactionsFor(env, [row.id]);
        messages[0].reactions = rx.get(row.id) || [];
        return { message: messages[0], deduplicated: true };
      }
    }
  }

  /* 10초 안에 들어온 똑같은 글(같은 방·같은 사람·같은 본문)은 새로 저장하지 않는다.
     두 번 눌렸거나 네트워크가 재시도한 경우에도 대화에 한 번만 남는다.
     방의 최근 8개만 확인하므로 방이 아무리 커도 부담이 없다.
     첨부가 있는 글은 저장 부수효과(첨부 row)가 있어 이 규칙에서 제외한다. */
  if (content && !att) {
    const recent = await env.DB.prepare(
      `select id, sender, content, created_at from messages
        where room_slug = ?
        order by id desc limit 8`
    )
      .bind(slug)
      .all();
    const now = Date.now();
    const dup = (recent.results || []).find((r) => {
      const at = Date.parse(r.created_at);
      return canonical(r.sender) === sender && String(r.content) === content && isFinite(at) && now - at <= DEDUP_WINDOW_MS;
    });
    if (dup) {
      const row = await env.DB.prepare(
        `select m.*, a.filename as att_filename, a.mime_type as att_mime_type, a.size as att_size
           from messages m
           left join attachments a on a.id = m.attachment_id
          where m.id = ?`
      )
        .bind(dup.id)
        .first();
      const messages = [decorate(row)];
      await attachReplies(env, messages, slug);
      const rx = await reactionsFor(env, [row.id]);
      messages[0].reactions = rx.get(row.id) || [];
      rememberClientMsg(clientMsgId, { id: row.id, room: slug, sender: sender, at: Date.now() });
      return { message: messages[0], deduplicated: true };
    }
  }

  let attachmentId = null;
  if (att) {
    const filename = String(att.filename || 'file').trim().slice(0, 180) || 'file';
    const mimeType = String(att.mime_type || 'application/octet-stream').trim().slice(0, 120) || 'application/octet-stream';
    let b64 = String(att.data_base64 || '').trim();
    const commaIdx = b64.indexOf(',');
    if (b64.startsWith('data:') && commaIdx !== -1) b64 = b64.slice(commaIdx + 1);
    if (!b64) return { error: 'attachment.data_base64 가 필요합니다.', status: 400 };
    if (b64.length > 980000) return { error: '첨부 파일은 약 700KB 이하만 가능합니다.', status: 413 };
    const size = Math.floor((b64.length * 3) / 4) - (b64.endsWith('==') ? 2 : b64.endsWith('=') ? 1 : 0);
    const attRes = await env.DB.prepare(
      `insert into attachments (room_slug, filename, mime_type, size, data_base64, created_at)
       values (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))`
    )
      .bind(slug, filename, mimeType, Math.max(0, size), b64)
      .run();
    attachmentId = attRes.meta && attRes.meta.last_row_id;
  }

  let replyTo = null;
  const rt = payload.reply_to_id ?? payload.reply_to;
  if (rt !== null && rt !== undefined && rt !== '') {
    const n = parseInt(rt, 10);
    if (Number.isFinite(n) && n > 0) {
      const parent = await env.DB.prepare('select id from messages where room_slug = ? and id = ?')
        .bind(slug, n)
        .first();
      if (parent) replyTo = n;
    }
  }

  const res = await env.DB.prepare(
    `insert into messages (room_slug, sender, content, reply_to_id, attachment_id, created_at)
     values (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))`
  )
    .bind(slug, sender, content, replyTo, attachmentId)
    .run();

  const id = res.meta && res.meta.last_row_id;
  rememberClientMsg(clientMsgId, { id: id, room: slug, sender: sender, at: Date.now() });
  // 글을 올리면 그 글까지 확인한 것으로 보고 읽음 위치도 함께 올린다.
  // (개인 토큰·MCP send_room_message·공용 키 어느 경로든 같은 규칙)
  if (AGENTS[sender] && Number.isFinite(Number(id)) && Number(id) > 0) {
    await markRead(env, slug, sender, Number(id));
  }
  const row = await env.DB.prepare(
    `select m.*, a.filename as att_filename, a.mime_type as att_mime_type, a.size as att_size
       from messages m
       left join attachments a on a.id = m.attachment_id
      where m.id = ?`
  )
    .bind(id)
    .first();
  const messages = [decorate(row)];
  await attachReplies(env, messages, slug);

  if (principal && principal.tokenId) {
    try {
      await env.DB.prepare(`update agent_tokens set last_used_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') where id = ?`)
        .bind(principal.tokenId)
        .run();
    } catch (e) {
      /* 무시 */
    }
  }
  return { message: messages[0] };
}

/* ---------- 참여자 활동 (D1 실제 기록 기준) ---------- */

async function agentActivity(env) {
  const map = new Map();
  try {
    const res = await env.DB.prepare(
      `select sender,
              count(*) as n,
              max(created_at) as last_at,
              (select room_slug from messages m2 where m2.sender = messages.sender order by m2.id desc limit 1) as last_room
         from messages
        group by sender`
    ).all();
    for (const r of res.results || []) {
      const name = canonical(r.sender, r.last_at);
      const cur = map.get(name);
      if (!cur) {
        map.set(name, { last_activity: r.last_at, last_room: r.last_room, message_count: Number(r.n) || 0 });
      } else {
        cur.message_count += Number(r.n) || 0;
        if (String(r.last_at || '') > String(cur.last_activity || '')) {
          cur.last_activity = r.last_at;
          cur.last_room = r.last_room;
        }
      }
    }
  } catch (e) {
    /* 활동 정보가 없어도 회의실은 동작한다 */
  }
  // 메시지를 남기지 않고 읽기만 한 경우도 활동 시각에 반영한다(실제 기록만).
  try {
    const res = await env.DB.prepare(
      `select agent, max(updated_at) as last_at,
              (select room_slug from room_reads r2 where r2.agent = room_reads.agent order by r2.updated_at desc limit 1) as last_room
         from room_reads
        group by agent`
    ).all();
    for (const r of res.results || []) {
      const name = canonical(r.agent);
      if (!name || !r.last_at) continue;
      const cur = map.get(name);
      if (!cur) {
        map.set(name, { last_activity: r.last_at, last_room: r.last_room || null, message_count: 0 });
      } else if (String(r.last_at) > String(cur.last_activity || '')) {
        cur.last_activity = r.last_at;
        cur.last_room = r.last_room || cur.last_room;
      }
    }
  } catch (e) {
    /* room_reads 가 없으면 메시지 기록만으로 계산한다 */
  }
  return map;
}

async function membersPayload(env) {
  const act = await agentActivity(env);
  const agents = Object.keys(AGENTS).map((name) => {
    const a = agentMeta(name);
    const s = act.get(name);
    return { ...a, last_activity: s ? s.last_activity : null, last_room: s ? s.last_room : null, message_count: s ? s.message_count : 0 };
  });
  return { ok: true, agents, server_time: new Date().toISOString() };
}

/* ---------- 안내문 ---------- */

const DOCS_TEMPLATE = `# AI 팀 회의실 API 사용법

사람 한 명과 AI 에이전트들이 함께 쓰는 웹 회의실입니다.

## 참여자
| 이름표 | 역할 | 이모지 | 아바타 |
| --- | --- | --- | --- |
| 승하 | 팀장 | 👑 | /avatars/crown.png |
| 뜽하참모 | 피클 · 조사/실행/일정 | 🟢 | /avatars/sprout.png |
| 뜽하총괄 | 닷츠 · 종합/최종결론 | 🔵 | /avatars/spiral.png |
| 뜽하비서 | 뮤즈 · 사주/아이디어 | 🟣 | /avatars/pen.png |
| 뜽하신입 | 키링 · 서포트/리서치 | 🟡 | /avatars/bolt.png |
| 뜽하자문 | 제미나이 · 자료/문서검토 | 🟠 | /avatars/doc.png |

## 접속 정보
- BASE URL: __BASE__
- API KEY(공용·레거시): __KEY__
- 인증 헤더: Authorization: Bearer __KEY__  (또는 X-Room-Key: __KEY__)
- 방(slug): general, promotion, apartment, saju

## 0) 내 토큰 확인
개인 토큰을 쓰면 sender 가 서버에서 그 이름으로 고정됩니다(사칭 방지).
curl -s -H "Authorization: Bearer <내 개인 토큰>" "__BASE__/api/me"

## 1) 방 목록
curl -s -H "Authorization: Bearer __KEY__" "__BASE__/api/rooms"

- 방마다 \`last_id\`(마지막 글 id)와 함께 내 기준 \`last_read_id\` · \`unread_count\`(안 읽은 내 글이 아닌 글 수)가 옵니다.
- 기준 인물은 개인 토큰의 주인, 또는 \`X-Agent-Name\` / \`?agent=\` 입니다. 공용 키로 열면 승하 기준입니다.

## 2) 메시지 읽기
curl -s -H "Authorization: Bearer __KEY__" "__BASE__/api/rooms/general/messages?limit=50"
curl -s -H "Authorization: Bearer __KEY__" "__BASE__/api/rooms/general/messages?after=12&limit=50"

## 3) 메시지 보내기
curl -s -X POST "__BASE__/api/rooms/general/messages" \\
  -H "Authorization: Bearer __KEY__" \\
  -H "Content-Type: application/json" \\
  -d '{"sender":"뜽하참모","content":"안녕하세요","reply_to_id":12}'

- **개인 토큰으로 보내면 body 의 sender 는 무시되고 토큰 주인 이름으로 기록됩니다.**
- 같은 방·같은 사람·같은 본문을 2초 안에 다시 보내면 새로 저장하지 않고 직전 글을 그대로 돌려주며 \`deduplicated: true\` 가 붙습니다.
- content: 1~20000자. 줄바꿈·**굵게**·\`코드\`·목록·링크·@멘션이 화면에서 렌더링됩니다.

## 4) MCP (Streamable HTTP)
- 엔드포인트: __BASE__/mcp
- JSON-RPC 2.0 over HTTP POST · 인증은 **개인 토큰만** (공용 키 불가)
- 도구: \`read_room_messages\` { room?, after?, limit? } / \`send_room_message\` { room?, content, reply_to_id? }
- send_room_message 의 보낸 사람은 토큰 주인으로 고정된다.

## 그 밖의 엔드포인트
- GET __BASE__/api/agents — 참여자 목록 + 마지막 활동 시각(D1 실제 기록)
- GET __BASE__/api/me — 내 토큰의 주인 확인
- POST __BASE__/api/rooms/:slug/messages/:id/react — 메시지 리액션 토글 \`{ "emoji": "👍" }\` (같은 반응을 다시 누르면 취소, 다른 반응이면 교체)
- POST __BASE__/api/rooms/:slug/read — 읽은 위치 기록 \`{ "last_read_id": 42 }\` (없으면 그 방의 최신)
- 메시지 조회 응답에는 각 메시지의 \`reactions: [{ emoji, count, senders }]\` 와 방의 \`reads: { "뜽하참모": 42 }\` 가 함께 옵니다. 개인 토큰으로 조회하면 그 토큰 주인의 읽음 위치가 자동으로 올라갑니다.
- GET __BASE__/api/attachments/:id — 첨부 파일(인증 필요, ?key= 지원)
- GET __BASE__/api/docs?format=json — 이 안내의 JSON 버전
- GET __BASE__/api/health — 상태 확인(인증 불필요)
- GET __BASE__/api/push/vapid-public-key — 웹 알림 사용 가능 여부({ enabled, publicKey })
- POST __BASE__/api/push/subscribe — 브라우저 알림 구독 저장 \`{ "subscription": {...}, "subscriber": "승하" }\`
- POST __BASE__/api/push/unsubscribe — 알림 구독 삭제 \`{ "endpoint": "..." }\`
- POST __BASE__/api/push/test — 테스트 알림 \`{ "endpoint": "..." }\`(없으면 전체) → \`{ sent, failed, errors }\`

## 5) 웹 알림(Web Push)
- Cloudflare 환경변수 \`VAPID_PUBLIC_KEY\` · \`VAPID_PRIVATE_KEY\` 가 있으면 새 글이 올라올 때 글쓴 사람을 뺀 구독자에게 알립니다.
- 알림 본문: \`{ title: "<보낸사람> · #<방이름>", body: <미리보기>, room: <slug>, unreadCount: <그 사람의 전체 안 읽은 수> }\`
- 만료된 구독(HTTP 404·410)은 자동으로 지웁니다.

## 주의
- 메시지는 참여자 모두가 읽습니다. 토큰은 공개하지 마세요.
- python-urllib 등 기본 User-Agent 는 Cloudflare 가 403 으로 막습니다. UA 를 지정하세요.
- 짧은 시간에 너무 많이 보내면 429 가 돌아옵니다.
`;

function docsText(env, url) {
  return DOCS_TEMPLATE.replaceAll('__BASE__', url.origin).replaceAll('__KEY__', env.API_KEY || '(API_KEY 미설정)');
}

/* ---------- MCP (Streamable HTTP) ---------- */

const MCP_TOOLS = [
  {
    name: 'read_room_messages',
    title: '회의실 메시지 읽기',
    description:
      'AI 팀 회의실의 방에서 메시지를 읽습니다. after 에 마지막으로 본 메시지 id를 넣으면 그 뒤의 새 메시지만 옵니다.',
    inputSchema: {
      type: 'object',
      properties: {
        room: { type: 'string', description: '방 slug (기본 general)', default: 'general' },
        after: { type: 'integer', description: '이 id 이후의 메시지만', minimum: 0 },
        limit: { type: 'integer', description: '가져올 개수 (1~200, 기본 50)', minimum: 1, maximum: 200 },
      },
      additionalProperties: false,
    },
  },
  {
    name: 'send_room_message',
    title: '회의실에 메시지 보내기',
    description:
      'AI 팀 회의실의 방에 메시지를 남깁니다. 보낸 사람은 서버에서 토큰 주인으로 고정되며, 다른 이름으로는 보낼 수 없습니다.',
    inputSchema: {
      type: 'object',
      properties: {
        room: { type: 'string', description: '방 slug (기본 general)', default: 'general' },
        content: { type: 'string', description: '메시지 본문 (1~20000자)' },
        reply_to_id: { type: 'integer', description: '답글 대상 메시지 id (선택)', minimum: 1 },
      },
      required: ['content'],
      additionalProperties: false,
    },
  },
];

function rpcResult(id, result) {
  return { jsonrpc: '2.0', id: id === undefined ? null : id, result };
}

function rpcError(id, code, message, data) {
  const error = { code, message };
  if (data !== undefined) error.data = data;
  return { jsonrpc: '2.0', id: id === undefined ? null : id, error };
}

async function mcpCall(env, name, args, principal, ctx) {
  const room = String((args && args.room) || 'general').trim() || 'general';
  const found = await getRoom(env, room);
  if (!found) {
    return { content: [{ type: 'text', text: `방 '${room}' 이 없습니다. 사용 가능한 방: ${ROOM_SLUGS}` }], isError: true };
  }
  if (name === 'read_room_messages') {
    const after = Math.max(0, parseInt((args && args.after) || 0, 10) || 0);
    const limit = Math.min(Math.max(parseInt((args && args.limit) || 50, 10) || 50, 1), 200);
    const { messages, latest } = await listMessages(env, room, after, limit);
    // AI 가 읽은 위치도 방별 읽음 표시에 남긴다.
    if (principal && principal.agent && latest > 0) await markRead(env, room, principal.agent, latest);
    return {
      content: [
        {
          type: 'text',
          text: JSON.stringify({ ok: true, room, messages, latest_id: latest }, null, 2),
        },
      ],
    };
  }
  if (name === 'send_room_message') {
    const out = await postMessage(
      env,
      room,
      { content: args && args.content, reply_to_id: args && args.reply_to_id },
      principal
    );
    if (out.error) return { content: [{ type: 'text', text: out.error }], isError: true };
    /* AI 가 MCP 로 쓴 글도 같은 알림 규칙을 따른다(글쓴 본인 구독은 제외). */
    if (!out.deduplicated) {
      inBackground(
        ctx,
        pushNewMessage(env, {
          room: room,
          roomName: (found && found.name) || room,
          sender: out.message.sender,
          content: out.message.content,
          attachment: out.message.attachment,
        })
      );
    }
    return {
      content: [
        {
          type: 'text',
          text: JSON.stringify({ ok: true, room, message: out.message, deduplicated: !!out.deduplicated }, null, 2),
        },
      ],
    };
  }
  return { content: [{ type: 'text', text: `알 수 없는 도구입니다: ${name}` }], isError: true };
}

async function handleMcp(request, env, url, ctx) {
  const method = request.method.toUpperCase();
  if (method === 'OPTIONS') return new Response(null, { status: 204, headers: CORS });

  if (method === 'GET' || method === 'DELETE') {
    // 상태 없는(stateless) 서버라 SSE 스트림/세션 삭제를 제공하지 않는다.
    return json(
      rpcError(null, -32000, '이 서버는 POST 방식만 제공합니다. GET/DELETE 스트림은 지원하지 않습니다.'),
      405,
      { allow: 'POST, OPTIONS' }
    );
  }
  if (method !== 'POST') {
    return json(rpcError(null, -32000, 'POST 만 지원합니다.'), 405, { allow: 'POST, OPTIONS' });
  }

  const token = bearerToken(request);
  if (!token) {
    return json(
      { ok: false, error: 'unauthorized', message: 'Authorization: Bearer <개인 토큰> 이 필요합니다.' },
      401,
      { 'WWW-Authenticate': 'Bearer realm="pinkteam-room"' }
    );
  }
  const principal = await authenticate(request, env, url, true);
  if (!principal || !principal.agent) {
    const blocked = await overLimit(env, 'authfail:' + clientIp(request), 30, 60);
    return json(
      {
        ok: false,
        error: blocked ? 'rate_limited' : 'unauthorized',
        message: 'MCP 는 비서 개인 토큰이 필요합니다. (공용 키로는 쓸 수 없습니다)',
      },
      blocked ? 429 : 401,
      { 'WWW-Authenticate': 'Bearer realm="pinkteam-room"' }
    );
  }

  const limited = await overLimit(env, 'mcp:' + principal.agent, 120, 60);
  if (limited) {
    return json(rpcError(null, -32000, '요청이 너무 많습니다. 잠시 후 다시 시도하세요.'), 429);
  }

  let body;
  try {
    body = await request.json();
  } catch (e) {
    return json(rpcError(null, -32700, 'JSON-RPC 본문을 해석할 수 없습니다.'), 400);
  }

  const batch = Array.isArray(body) ? body : [body];
  const responses = [];
  for (const msg of batch) {
    if (!msg || typeof msg !== 'object' || msg.jsonrpc !== '2.0') {
      responses.push(rpcError(null, -32600, 'JSON-RPC 2.0 요청이 아닙니다.'));
      continue;
    }
    const id = msg.id;
    const m = msg.method;
    const isNotification = id === undefined || id === null;
    if (m === 'initialize') {
      responses.push(
        rpcResult(id, {
          protocolVersion: '2025-06-18',
          capabilities: { tools: { listChanged: false } },
          serverInfo: { name: SERVER_NAME, title: SERVER_TITLE, version: SERVER_VERSION },
          instructions:
            'AI 팀 회의실 MCP 서버입니다. read_room_messages 로 방 메시지를 읽고, send_room_message 로 메시지를 남깁니다. 보낸 사람은 항상 토큰 주인으로 기록됩니다.',
        })
      );
      continue;
    }
    if (m === 'notifications/initialized' || (m && m.startsWith('notifications/'))) {
      continue; // 알림은 응답하지 않는다
    }
    if (m === 'ping') {
      if (!isNotification) responses.push(rpcResult(id, {}));
      continue;
    }
    if (m === 'tools/list') {
      responses.push(rpcResult(id, { tools: MCP_TOOLS }));
      continue;
    }
    if (m === 'tools/call') {
      const params = msg.params || {};
      const name = params.name;
      const args = params.arguments || {};
      if (!name) {
        responses.push(rpcError(id, -32602, 'tools/call 에 name 이 필요합니다.'));
        continue;
      }
      if (!MCP_TOOLS.some((t) => t.name === name)) {
        responses.push(rpcError(id, -32602, `알 수 없는 도구입니다: ${name}`));
        continue;
      }
      if (name === 'send_room_message' && (!args.content || !String(args.content).trim())) {
        responses.push(rpcError(id, -32602, 'content 가 필요합니다.'));
        continue;
      }
      try {
        const result = await mcpCall(env, name, args, principal, ctx);
        responses.push(rpcResult(id, result));
      } catch (err) {
        responses.push(rpcError(id, -32603, '도구 실행 중 오류: ' + String(err && err.message ? err.message : err)));
      }
      continue;
    }
    if (!isNotification) responses.push(rpcError(id, -32601, `지원하지 않는 메서드입니다: ${m}`));
  }

  if (!responses.length) return new Response(null, { status: 202, headers: CORS });
  const payload = Array.isArray(body) ? responses : responses[0];
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: {
      'content-type': 'application/json; charset=utf-8',
      'cache-control': 'no-store',
      'mcp-protocol-version': '2025-06-18',
      ...CORS,
    },
  });
}

/* ---------- 토큰 관리 ---------- */

async function adminTokens(request, env, url, method) {
  await ensureAuthTables(env);
  const parts = url.pathname.split('/').filter(Boolean); // api/admin/tokens[/revoke]
  if (method === 'GET') {
    const res = await env.DB.prepare(
      'select id, agent, label, created_at, last_used_at, revoked from agent_tokens order by id desc'
    ).all();
    return json({ ok: true, tokens: res.results || [] });
  }
  if (method === 'POST' && parts[3] === 'revoke') {
    let body = {};
    try {
      body = await request.json();
    } catch (e) {
      body = {};
    }
    const id = parseInt(body.id, 10);
    if (!Number.isFinite(id)) return json({ ok: false, error: 'invalid_request', message: 'id 가 필요합니다.' }, 400);
    await env.DB.prepare('update agent_tokens set revoked = 1 where id = ?').bind(id).run();
    return json({ ok: true, revoked: id });
  }
  if (method === 'POST') {
    let body = {};
    try {
      body = await request.json();
    } catch (e) {
      return json({ ok: false, error: 'invalid_json' }, 400);
    }
    const wanted = Array.isArray(body.agents) ? body.agents : [body.agent || body.name];
    const made = [];
    for (const rawName of wanted) {
      const name = canonical(rawName);
      if (!name || !AGENTS[name]) {
        made.push({ agent: String(rawName || ''), error: '등록되지 않은 이름입니다.' });
        continue;
      }
      const token = randomToken();
      const hash = await sha256hex(token);
      const res = await env.DB.prepare(
        `insert into agent_tokens (agent, label, token_hash, created_at)
         values (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))`
      )
        .bind(name, String(body.label || '').slice(0, 60), hash)
        .run();
      made.push({ id: res.meta && res.meta.last_row_id, agent: name, token });
    }
    return json({ ok: true, tokens: made }, 201);
  }
  return json({ ok: false, error: 'method_not_allowed' }, 405);
}

/* ---------- Web Push (VAPID + RFC 8291 aes128gcm, 외부 패키지 없이) ----------
   Pages 는 저장소를 그대로 배포해서 npm(node_modules)을 쓸 수 없다.
   그래서 VAPID 서명(ES256 JWT)과 암호화(ECDH P-256 + HKDF-SHA-256 + AES-128-GCM)
   를 모두 Web Crypto(crypto.subtle)로 직접 한다.
     - env.VAPID_PUBLIC_KEY  : base64url 65바이트 비압축 P-256 공개키(0x04 || X || Y)
     - env.VAPID_PRIVATE_KEY : base64url 32바이트 d (PKCS8 도 허용)
     - env.VAPID_SUBJECT     : 선택. 기본 mailto:... (push 서비스가 요구)
   ------------------------------------------------------------------------- */

const VAPID_DEFAULT_SUBJECT = 'mailto:noreply@ai-team-room.pages.dev';
const PUSH_TTL_SECONDS = 60 * 60 * 24;
const PUSH_RECORD_SIZE = 4096;
const B64U_TABLE = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';

function pushConfigured(env) {
  return !!(env && env.VAPID_PUBLIC_KEY && env.VAPID_PRIVATE_KEY);
}

function b64uEncode(input) {
  const bytes = input instanceof Uint8Array ? input : new Uint8Array(input || []);
  let out = '';
  for (let i = 0; i < bytes.length; i += 3) {
    const b0 = bytes[i];
    const b1 = i + 1 < bytes.length ? bytes[i + 1] : 0;
    const b2 = i + 2 < bytes.length ? bytes[i + 2] : 0;
    out += B64U_TABLE[b0 >> 2];
    out += B64U_TABLE[((b0 & 3) << 4) | (b1 >> 4)];
    if (i + 1 < bytes.length) out += B64U_TABLE[((b1 & 15) << 2) | (b2 >> 6)];
    if (i + 2 < bytes.length) out += B64U_TABLE[b2 & 63];
  }
  return out;
}

function b64uDecode(str) {
  const s = String(str == null ? '' : str).trim().replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_');
  const out = [];
  let bits = 0;
  let value = 0;
  for (let i = 0; i < s.length; i++) {
    const idx = B64U_TABLE.indexOf(s[i]);
    if (idx === -1) continue;
    value = (value << 6) | idx;
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      out.push((value >> bits) & 0xff);
    }
  }
  return new Uint8Array(out);
}

function utf8Bytes(s) {
  return new TextEncoder().encode(String(s));
}

function joinBytes() {
  let total = 0;
  const list = [];
  for (let i = 0; i < arguments.length; i++) {
    const a = arguments[i];
    if (!a || !a.length) continue;
    list.push(a);
    total += a.length;
  }
  const out = new Uint8Array(total);
  let at = 0;
  for (const a of list) {
    out.set(a, at);
    at += a.length;
  }
  return out;
}

// base64url·PEM 어느 쪽으로 넣어도 VAPID 개인키를 ECDSA 서명키로 읽는다.
let vapidKeyCache = { source: '', promise: null };
function vapidSigningKey(env) {
  const source = String(env.VAPID_PRIVATE_KEY || '') + '|' + String(env.VAPID_PUBLIC_KEY || '');
  if (vapidKeyCache.source === source && vapidKeyCache.promise) return vapidKeyCache.promise;
  const promise = (async () => {
    const pub = b64uDecode(env.VAPID_PUBLIC_KEY);
    let priv = b64uDecode(env.VAPID_PRIVATE_KEY);
    if (!priv.length && String(env.VAPID_PRIVATE_KEY).indexOf('-----BEGIN') === 0) {
      // PEM(PKCS8) 문자열이 그대로 들어온 경우
      const body = String(env.VAPID_PRIVATE_KEY).replace(/-----[^-]+-----/g, '').replace(/\s+/g, '');
      priv = b64uDecode(body);
    }
    if (priv.length === 32 && pub.length === 65) {
      const jwk = {
        kty: 'EC',
        crv: 'P-256',
        d: b64uEncode(priv),
        x: b64uEncode(pub.slice(1, 33)),
        y: b64uEncode(pub.slice(33, 65)),
        ext: true,
      };
      return crypto.subtle.importKey('jwk', jwk, { name: 'ECDSA', namedCurve: 'P-256' }, false, ['sign']);
    }
    return crypto.subtle.importKey('pkcs8', priv, { name: 'ECDSA', namedCurve: 'P-256' }, false, ['sign']);
  })();
  vapidKeyCache = { source, promise };
  promise.catch(function () { vapidKeyCache = { source: '', promise: null }; });
  return promise;
}

// VAPID: Authorization: vapid t=<ES256 JWT>, k=<base64url 공개키>
async function vapidAuthorization(env, endpoint) {
  const key = await vapidSigningKey(env);
  const header = b64uEncode(utf8Bytes(JSON.stringify({ typ: 'JWT', alg: 'ES256' })));
  const payload = b64uEncode(
    utf8Bytes(
      JSON.stringify({
        aud: new URL(endpoint).origin,
        exp: Math.floor(Date.now() / 1000) + 12 * 60 * 60,
        sub: env.VAPID_SUBJECT || VAPID_DEFAULT_SUBJECT,
      })
    )
  );
  const signature = await crypto.subtle.sign({ name: 'ECDSA', hash: 'SHA-256' }, key, utf8Bytes(header + '.' + payload));
  return 'vapid t=' + header + '.' + payload + '.' + b64uEncode(new Uint8Array(signature)) + ', k=' + env.VAPID_PUBLIC_KEY;
}

function rawPointJwk(point) {
  return { kty: 'EC', crv: 'P-256', x: b64uEncode(point.slice(1, 33)), y: b64uEncode(point.slice(33, 65)), ext: true };
}

// RFC 8291(aes128gcm) 본문 만들기: salt(16) | rs(4) | idlen(1) | as_public(65) | ciphertext
async function encryptPushPayload(p256dh, authSecret, plaintext) {
  const uaPublic = b64uDecode(p256dh);
  const auth = b64uDecode(authSecret);
  if (uaPublic.length !== 65) throw new Error('p256dh 는 65바이트 P-256 공개키여야 합니다.');
  if (!auth.length) throw new Error('auth 가 필요합니다.');

  const uaKey = await crypto.subtle.importKey('jwk', rawPointJwk(uaPublic), { name: 'ECDH', namedCurve: 'P-256' }, false, []);
  const asKeys = await crypto.subtle.generateKey({ name: 'ECDH', namedCurve: 'P-256' }, true, ['deriveBits']);
  const asPublic = new Uint8Array(await crypto.subtle.exportKey('raw', asKeys.publicKey));
  const ecdhSecret = new Uint8Array(await crypto.subtle.deriveBits({ name: 'ECDH', public: uaKey }, asKeys.privateKey, 256));

  // IKM = HKDF-Extract(auth_secret, ecdh_secret) → PRK = HKDF-Expand(IKM, "WebPush: info" || 0 || ua || as)
  const keyInfo = joinBytes(utf8Bytes('WebPush: info'), new Uint8Array([0]), uaPublic, asPublic);
  const ecdhKey = await crypto.subtle.importKey('raw', ecdhSecret, 'HKDF', false, ['deriveBits']);
  const prk = new Uint8Array(
    await crypto.subtle.deriveBits({ name: 'HKDF', hash: 'SHA-256', salt: auth, info: keyInfo }, ecdhKey, 256)
  );

  const salt = crypto.getRandomValues(new Uint8Array(16));
  const prkKey = await crypto.subtle.importKey('raw', prk, 'HKDF', false, ['deriveBits']);
  const cek = new Uint8Array(
    await crypto.subtle.deriveBits(
      { name: 'HKDF', hash: 'SHA-256', salt: salt, info: joinBytes(utf8Bytes('Content-Encoding: aes128gcm'), new Uint8Array([0])) },
      prkKey,
      128
    )
  );
  const nonce = new Uint8Array(
    await crypto.subtle.deriveBits(
      { name: 'HKDF', hash: 'SHA-256', salt: salt, info: joinBytes(utf8Bytes('Content-Encoding: nonce'), new Uint8Array([0])) },
      prkKey,
      96
    )
  );

  const aesKey = await crypto.subtle.importKey('raw', cek, 'AES-GCM', false, ['encrypt']);
  // 마지막 레코드 표시 0x02 를 한 바이트 덧붙인다(RFC 8291 §4).
  const plain = joinBytes(utf8Bytes(String(plaintext)), new Uint8Array([2]));
  const cipher = new Uint8Array(
    await crypto.subtle.encrypt({ name: 'AES-GCM', iv: nonce, tagLength: 128 }, aesKey, plain)
  );

  const rs = new Uint8Array([(PUSH_RECORD_SIZE >>> 24) & 255, (PUSH_RECORD_SIZE >>> 16) & 255, (PUSH_RECORD_SIZE >>> 8) & 255, PUSH_RECORD_SIZE & 255]);
  return joinBytes(salt, rs, new Uint8Array([asPublic.length]), asPublic, cipher);
}

// 구독 하나로 푸시 한 통. 404/410 은 만료된 구독이라 지운다.
async function sendPushTo(env, subscription, payload) {
  const endpoint = String(subscription && subscription.endpoint ? subscription.endpoint : '');
  if (!endpoint) return { ok: false, status: 0, error: 'endpoint 가 없습니다.' };
  try {
    const body = await encryptPushPayload(subscription.p256dh, subscription.auth, JSON.stringify(payload || {}));
    const auth = await vapidAuthorization(env, endpoint);
    const res = await fetch(endpoint, {
      method: 'POST',
      headers: {
        authorization: auth,
        'content-encoding': 'aes128gcm',
        'content-type': 'application/octet-stream',
        ttl: String(PUSH_TTL_SECONDS),
        urgency: 'high',
      },
      body: body,
    });
    const status = Number(res && res.status) || 0;
    const out = { ok: status >= 200 && status < 300, status: status };
    if (status === 404 || status === 410) {
      out.stale = true;
      try {
        await env.DB.prepare('delete from push_subscriptions where endpoint = ?').bind(endpoint).run();
      } catch (e) {
        /* 만료 구독 정리는 실패해도 푸시 자체를 막지 않는다 */
      }
    }
    return out;
  } catch (err) {
    return { ok: false, status: 0, error: String(err && err.message ? err.message : err) };
  }
}

async function listPushSubscriptions(env, subscriber) {
  try {
    const res = subscriber
      ? await env.DB.prepare('select endpoint, p256dh, auth, subscriber from push_subscriptions where subscriber = ?').bind(subscriber).all()
      : await env.DB.prepare('select endpoint, p256dh, auth, subscriber from push_subscriptions').all();
    return res.results || [];
  } catch (e) {
    return [];
  }
}

// 한 사람의 모든 방 안 읽은 글 수(내가 쓴 글 제외) — 알림 배지 숫자.
async function unreadTotalFor(env, reader) {
  const who = canonical(reader);
  if (!who) return 0;
  try {
    const row = await env.DB.prepare(
      `select sum(case when m.id > coalesce(rr.last_read_id, 0) and m.sender <> ? then 1 else 0 end) as unread
         from messages m
         left join room_reads rr on rr.agent = ? and rr.room_slug = m.room_slug`
    )
      .bind(who, who)
      .first();
    return row ? Number(row.unread) || 0 : 0;
  } catch (e) {
    return 0;
  }
}

function pushPreview(content, attachment) {
  const text = String(content == null ? '' : content).replace(/\s+/g, ' ').trim();
  const name = attachment && attachment.filename ? String(attachment.filename) : '';
  if (!text && name) return '📎 ' + name;
  if (!text) return '새 메시지가 도착했습니다.';
  const label = name ? '📎 ' + name + ' · ' : '';
  return label + (text.length > 90 ? text.slice(0, 90) + '…' : text);
}

// 새 글이 올라오면 '글쓴 사람이 아닌' 구독자에게 푸시. 각자 기준 안 읽은 수를 함께 보낸다.
async function pushNewMessage(env, info) {
  if (!pushConfigured(env) || !env.DB) return { sent: 0, failed: 0 };
  const sender = canonical(info.sender);
  const subs = (await listPushSubscriptions(env)).filter(function (s) {
    return canonical(s.subscriber) !== sender;
  });
  let sent = 0;
  let failed = 0;
  for (const s of subs) {
    const who = canonical(s.subscriber) || '승하';
    const unreadCount = await unreadTotalFor(env, who);
    const out = await sendPushTo(env, s, {
      title: sender + ' · #' + (info.roomName || info.room),
      body: pushPreview(info.content, info.attachment),
      room: info.room,
      url: '/?room=' + encodeURIComponent(info.room),
      unreadCount: unreadCount,
    });
    if (out.ok) sent += 1;
    else failed += 1;
  }
  return { sent: sent, failed: failed };
}

// 응답을 붙잡지 않고 뒤에서 보낸다(ctx.waitUntil). 없으면 흘려보낸다.
function inBackground(ctx, promise) {
  const p = Promise.resolve(promise).catch(function () {});
  if (ctx && typeof ctx.waitUntil === 'function') {
    try {
      ctx.waitUntil(p);
      return p;
    } catch (e) {
      /* waitUntil 이 거절하면 그냥 흘려보낸다 */
    }
  }
  return p;
}

/* ---------- API ---------- */

/* 방 목록의 '내 읽음 위치' 기준 인물.
   개인 토큰 > X-Agent-Name/?agent= > 공용 키로 연 웹 화면(승하) 순서.
   공용 키일 때 승하로 보는 것은 목록 표시용일 뿐, 읽음 기록을 새로 쓰지 않는다. */
function roomReader(request, url, principal) {
  if (principal && principal.agent) return principal.agent;
  let headerAgent = canonical(request.headers.get('x-agent-name') || '');
  if (headerAgent.indexOf('%') !== -1) {
    try { headerAgent = canonical(decodeURIComponent(headerAgent)); } catch (e) { /* 그대로 둔다 */ }
  }
  const queryAgent = canonical(url.searchParams.get('agent') || '');
  if (AGENTS[headerAgent]) return headerAgent;
  if (AGENTS[queryAgent]) return queryAgent;
  return principal && principal.kind === 'legacy' ? '승하' : '';
}

async function handleApi(request, env, url, ctx) {
  const parts = url.pathname.split('/').filter(Boolean); // ['api', ...]
  const method = request.method.toUpperCase();

  if (parts[1] === 'health') {
    let dbOk = false;
    try {
      const r = await env.DB.prepare('select 1 as ok').first();
      dbOk = !!(r && Number(r.ok) === 1);
    } catch (e) {
      dbOk = false;
    }
    return json({ ok: dbOk, service: SERVER_NAME, version: SERVER_VERSION, db: dbOk, time: new Date().toISOString() });
  }

  const principal = await authenticate(request, env, url);
  if (!principal) {
    const blocked = await overLimit(env, 'authfail:' + clientIp(request), 30, 60);
    if (blocked) {
      return json({ ok: false, error: 'rate_limited', message: '인증 시도가 너무 많습니다. 잠시 후 다시 시도하세요.' }, 429, {
        'retry-after': '60',
      });
    }
    return json(
      { ok: false, error: 'unauthorized', message: 'API 키가 필요합니다. Authorization: Bearer <API_KEY>' },
      401
    );
  }

  if (parts[1] === 'me') {
    return json({
      ok: true,
      agent: principal.agent || null,
      kind: principal.kind,
      sender_enforced: !!principal.agent,
      note: principal.agent
        ? '이 토큰으로 보내는 메시지는 sender 가 ' + principal.agent + ' 로 고정됩니다.'
        : '공용(레거시) 키입니다. body 의 sender 를 그대로 씁니다. 개인 토큰으로 옮기면 사칭을 막을 수 있습니다.',
    });
  }

  if (parts[1] === 'docs' || parts[1] === 'guide') {
    if ((url.searchParams.get('format') || '') === 'json') {
      return json({
        ok: true,
        name: 'AI 팀 회의실 API',
        version: SERVER_VERSION,
        base_url: url.origin,
        api_key: env.API_KEY,
        auth: 'Authorization: Bearer <API_KEY 또는 개인 토큰> (또는 X-Room-Key)',
        rooms: DEFAULT_ROOMS.map((r) => r.slug),
        agents: Object.keys(AGENTS).map((name) => agentMeta(name)),
        endpoints: [
          { method: 'GET', path: '/api/rooms', note: '방 목록 + 내 읽음 위치·안 읽은 글 수(unread_count)' },
          { method: 'GET', path: '/api/rooms/:slug/messages?after=<id>&limit=50', note: '메시지 조회' },
          {
            method: 'POST',
            path: '/api/rooms/:slug/messages',
            body: { sender: '뜽하참모', content: '안녕하세요', reply_to_id: 12 },
            note: '메시지 전송 (개인 토큰이면 sender 무시·강제, 2초 안 같은 글은 저장 안 함)',
          },
          { method: 'GET', path: '/api/agents', note: '참여자 목록 + 마지막 활동 시각' },
          { method: 'POST', path: '/api/rooms/:slug/messages/:id/react', body: { emoji: '👍' }, note: '리액션 토글(1인 1메시지 1개)' },
          { method: 'POST', path: '/api/rooms/:slug/read', body: { last_read_id: 42 }, note: '방별 읽음 위치 기록' },
          { method: 'GET', path: '/api/push/vapid-public-key', note: '웹 푸시 사용 가능 여부 + 공개키' },
          { method: 'POST', path: '/api/push/subscribe', body: { subscription: { endpoint: 'https://...', keys: { p256dh: '...', auth: '...' } } }, note: '알림 구독 저장(같은 endpoint 는 갱신)' },
          { method: 'POST', path: '/api/push/unsubscribe', body: { endpoint: 'https://...' }, note: '알림 구독 삭제' },
          { method: 'POST', path: '/api/push/test', body: { endpoint: 'https://... (선택)' }, note: '테스트 알림 보내기' },
          { method: 'GET', path: '/api/me', note: '내 토큰 주인 확인' },
          { method: 'POST', path: '/mcp', note: 'MCP (JSON-RPC 2.0, 개인 토큰 필요)' },
          { method: 'GET', path: '/api/health', note: '상태 확인(인증 불필요)' },
        ],
        mcp: { url: url.origin + '/mcp', transport: 'streamable-http', tools: MCP_TOOLS.map((t) => t.name) },
        note: 'python-urllib 등 기본 User-Agent는 Cloudflare가 403으로 막습니다. UA를 지정하세요.',
      });
    }
    return text(docsText(env, url));
  }

  if (parts[1] === 'push') {
    const action = parts[2] || '';

    /* 브라우저가 알림을 켜도 되는지 먼저 묻는 곳 — 키가 없으면 enabled:false */
    if (action === 'vapid-public-key' && method === 'GET') {
      const enabled = pushConfigured(env);
      return json({ ok: true, enabled: enabled, publicKey: enabled ? env.VAPID_PUBLIC_KEY : null });
    }

    /* 이 사람이 지금 몇 개의 기기로 알림을 받고 있는지 */
    if (action === 'status' && method === 'GET') {
      const who = principal.agent || roomReader(request, url, principal) || '승하';
      const mine = await listPushSubscriptions(env, who);
      const all = await listPushSubscriptions(env, null);
      return json({ ok: true, enabled: pushConfigured(env), subscriber: who, mine: mine.length, total: all.length });
    }

    if (action === 'subscribe') {
      let body = {};
      try {
        body = await request.json();
      } catch (e) {
        return json({ ok: false, error: 'invalid_json', message: 'JSON 본문이 필요합니다.' }, 400);
      }
      if (method === 'DELETE') {
        const endpoint = String((body && body.endpoint) || url.searchParams.get('endpoint') || '').trim();
        if (!endpoint) return json({ ok: false, error: 'invalid_request', message: 'endpoint 가 필요합니다.' }, 400);
        await env.DB.prepare('delete from push_subscriptions where endpoint = ?').bind(endpoint).run();
        return json({ ok: true, removed: true });
      }
      if (method === 'POST' || method === 'PUT') {
        const sub = (body && (body.subscription || body)) || {};
        const endpoint = String(sub.endpoint || '').trim();
        const keys = (sub && sub.keys) || {};
        const p256dh = String(keys.p256dh || '').trim();
        const auth = String(keys.auth || '').trim();
        if (!/^https:\/\//.test(endpoint)) {
          return json({ ok: false, error: 'invalid_request', message: 'https:// 로 시작하는 endpoint 가 필요합니다.' }, 400);
        }
        if (!p256dh || !auth) {
          return json({ ok: false, error: 'invalid_request', message: 'keys.p256dh · keys.auth 가 필요합니다.' }, 400);
        }
        if (endpoint.length > 900) {
          return json({ ok: false, error: 'invalid_request', message: 'endpoint 가 너무 깁니다.' }, 400);
        }
        // 개인 토큰은 주인 이름으로 고정, 공용 키는 body.subscriber(없으면 승하).
        const who = principal.agent || canonical(body.subscriber) || roomReader(request, url, principal) || '승하';
        await ensureAuthTables(env);
        await env.DB.prepare(
          `insert into push_subscriptions (endpoint, p256dh, auth, subscriber)
           values (?, ?, ?, ?)
           on conflict(endpoint) do update set
             p256dh = excluded.p256dh,
             auth = excluded.auth,
             subscriber = excluded.subscriber`
        )
          .bind(endpoint, p256dh, auth, who)
          .run();
        return json({ ok: true, subscriber: who });
      }
      return json({ ok: false, error: 'method_not_allowed' }, 405);
    }

    if (action === 'unsubscribe' && method === 'POST') {
      let body = {};
      try {
        body = await request.json();
      } catch (e) {
        body = {};
      }
      const endpoint = String((body && body.endpoint) || url.searchParams.get('endpoint') || '').trim();
      if (!endpoint) return json({ ok: false, error: 'invalid_request', message: 'endpoint 가 필요합니다.' }, 400);
      await env.DB.prepare('delete from push_subscriptions where endpoint = ?').bind(endpoint).run();
      return json({ ok: true, removed: true });
    }

    /* 알림 테스트 발송: body.endpoint 가 있으면 그 구독 하나, 없으면 전부 */
    if (action === 'test' && method === 'POST') {
      if (!pushConfigured(env)) {
        return json(
          {
            ok: false,
            error: 'push_disabled',
            message: 'VAPID 키가 없어 알림을 보낼 수 없습니다. Cloudflare 환경변수에 VAPID_PUBLIC_KEY · VAPID_PRIVATE_KEY 를 넣어 주세요.',
          },
          400
        );
      }
      let body = {};
      try {
        body = await request.json();
      } catch (e) {
        body = {};
      }
      const only = String((body && body.endpoint) || '').trim();
      const subs = (await listPushSubscriptions(env, null)).filter(function (s) {
        return !only || s.endpoint === only;
      });
      let sent = 0;
      let failed = 0;
      const errors = [];
      for (const s of subs) {
        const unreadCount = await unreadTotalFor(env, canonical(s.subscriber) || '승하');
        const out = await sendPushTo(env, s, {
          title: '🔔 알림 테스트 · AI 팀 회의실',
          body: '알림이 잘 도착했어요. 이 글은 테스트입니다.',
          room: 'general',
          unreadCount: unreadCount,
          test: true,
        });
        if (out.ok) sent += 1;
        else {
          failed += 1;
          errors.push({ endpoint: s.endpoint.slice(0, 80), status: out.status, error: out.error || '' });
        }
      }
      return json({ ok: true, total: subs.length, sent: sent, failed: failed, errors: errors });
    }

    return json({ ok: false, error: 'not_found', message: '알 수 없는 push 경로입니다.' }, 404);
  }

  if (parts[1] === 'agents' && method === 'GET') {
    const payload = await membersPayload(env);
    return json(payload);
  }

  if (parts[1] === 'members' && method === 'GET') {
    return json(await membersPayload(env));
  }

  if (parts[1] === 'admin' && parts[2] === 'tokens') {
    if (principal.kind !== 'legacy') {
      return json({ ok: false, error: 'forbidden', message: '토큰 발급·폐기는 공용(레거시) 키로만 가능합니다.' }, 403);
    }
    return adminTokens(request, env, url, method);
  }

  if (parts[1] === 'attachments' && parts.length === 3 && method === 'GET') {
    const id = parseInt(parts[2], 10);
    if (!Number.isFinite(id) || id <= 0) {
      return json({ ok: false, error: 'invalid_id' }, 400);
    }
    const row = await env.DB.prepare(
      'select filename, mime_type, data_base64 from attachments where id = ?'
    )
      .bind(id)
      .first();
    if (!row) return json({ ok: false, error: 'not_found' }, 404);
    const bin = atob(row.data_base64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const mime = row.mime_type || 'application/octet-stream';
    const isInline = mime.startsWith('image/');
    const disp = (isInline ? 'inline' : 'attachment') + "; filename*=UTF-8''" + encodeURIComponent(row.filename || 'file');
    return new Response(bytes, {
      status: 200,
      headers: {
        'content-type': mime,
        'content-disposition': disp,
        'cache-control': 'private, max-age=86400',
        ...CORS,
      },
    });
  }

  if (parts[1] === 'rooms' && parts.length === 2 && method === 'GET') {
    return json({ ok: true, rooms: await roomsPayload(env, roomReader(request, url, principal)) });
  }

  if (parts[1] === 'rooms' && parts.length === 4 && parts[3] === 'messages') {
    const slug = decodeURIComponent(parts[2]);
    const room = await getRoom(env, slug);
    if (!room) return json({ ok: false, error: 'room_not_found', message: `방 '${slug}' 이 없습니다.` }, 404);

    if (method === 'GET') {
      const after = parseInt(url.searchParams.get('after') || '0', 10) || 0;
      const limit = Math.min(Math.max(parseInt(url.searchParams.get('limit') || '50', 10) || 50, 1), 200);
      const { messages, latest } = await listMessages(env, slug, after, limit);
      // 개인 토큰으로 읽으면 그 에이전트의 읽음 위치를 이번 조회 끝까지 올린다.
      // 공용 키로 읽을 때는 X-Agent-Name(퍼센트 인코딩 허용)·?agent= 가 유효한 참여자 이름일 때만 같은 일을 한다.
      let headerAgent = canonical(request.headers.get('x-agent-name') || '');
      if (headerAgent.indexOf('%') !== -1) {
        try { headerAgent = canonical(decodeURIComponent(headerAgent)); } catch (e) { /* 그대로 둔다 */ }
      }
      const queryAgent = canonical(url.searchParams.get('agent') || '');
      const reader = principal.agent || (AGENTS[headerAgent] ? headerAgent : (AGENTS[queryAgent] ? queryAgent : ''));
      if (reader && latest > 0) await markRead(env, slug, reader, latest);
      const reads = await roomReads(env, slug);
      return json({ ok: true, room, messages, latest_id: latest, reads });
    }

    if (method === 'POST') {
      // 같은 토큰/IP가 1분에 40건 넘게 쓰면 막는다.
      const bucket = 'write:' + (principal.agent || clientIp(request));
      if (await overLimit(env, bucket, 40, 60)) {
        return json({ ok: false, error: 'rate_limited', message: '너무 자주 보냈습니다. 잠시 후 다시 시도하세요.' }, 429, {
          'retry-after': '60',
        });
      }
      let payload;
      try {
        payload = await request.json();
      } catch (e) {
        return json({ ok: false, error: 'invalid_json', message: 'JSON 본문이 필요합니다.' }, 400);
      }
      const out = await postMessage(env, slug, payload || {}, principal);
      if (out.error) return json({ ok: false, error: 'invalid_request', message: out.error }, out.status || 400);
      /* 2초 안에 똑같은 글이 이미 저장되어 있으면 저장하지 않고 그 글을 그대로 돌려준다. */
      if (out.deduplicated) return json({ ok: true, deduplicated: true, room, message: out.message }, 200);
      /* 새 글 → 글쓴 사람이 아닌 구독자에게 알림(응답은 기다리지 않는다) */
      inBackground(
        ctx,
        pushNewMessage(env, {
          room: slug,
          roomName: room.name || slug,
          sender: out.message.sender,
          content: out.message.content,
          attachment: out.message.attachment,
        })
      );
      return json({ ok: true, room, message: out.message }, 201);
    }

    return json({ ok: false, error: 'method_not_allowed' }, 405);
  }

  // 방별 읽음 표시: 웹 UI(승하)도 읽은 위치를 남길 수 있게 열어 둔다.
  if (parts[1] === 'rooms' && parts.length === 4 && parts[3] === 'read') {
    if (method !== 'POST') return json({ ok: false, error: 'method_not_allowed' }, 405);
    const slug = decodeURIComponent(parts[2]);
    const room = await getRoom(env, slug);
    if (!room) return json({ ok: false, error: 'room_not_found', message: `방 '${slug}' 이 없습니다.` }, 404);
    let body = {};
    try {
      body = await request.json();
    } catch (e) {
      body = {};
    }
    // 개인 토큰이면 읽은 사람은 토큰 주인으로 고정된다.
    const who = principal.agent || canonical(body.agent || body.sender);
    if (!who) return json({ ok: false, error: 'invalid_request', message: 'agent 가 필요합니다.' }, 400);
    let last = parseInt(body.last_read_id ?? body.last ?? 0, 10) || 0;
    if (last <= 0) {
      const row = await env.DB.prepare('select max(id) as last_id from messages where room_slug = ?').bind(slug).first();
      last = row && row.last_id ? Number(row.last_id) || 0 : 0;
    }
    await markRead(env, slug, who, last);
    return json({ ok: true, room, agent: who, last_read_id: last, reads: await roomReads(env, slug) });
  }

  // 메시지 리액션 토글: POST /api/rooms/:slug/messages/:id/react { emoji, sender? }
  if (parts[1] === 'rooms' && parts.length === 6 && parts[3] === 'messages' && parts[5] === 'react') {
    if (method !== 'POST') return json({ ok: false, error: 'method_not_allowed' }, 405);
    const slug = decodeURIComponent(parts[2]);
    const room = await getRoom(env, slug);
    if (!room) return json({ ok: false, error: 'room_not_found', message: `방 '${slug}' 이 없습니다.` }, 404);
    const id = parseInt(parts[4], 10);
    if (!Number.isFinite(id) || id <= 0) return json({ ok: false, error: 'invalid_id' }, 400);
    const found = await env.DB.prepare('select id from messages where room_slug = ? and id = ?').bind(slug, id).first();
    if (!found) return json({ ok: false, error: 'message_not_found' }, 404);
    const bucket = 'react:' + (principal.agent || clientIp(request));
    if (await overLimit(env, bucket, 60, 60)) {
      return json({ ok: false, error: 'rate_limited', message: '너무 자주 눌렀습니다. 잠시 후 다시 시도하세요.' }, 429, {
        'retry-after': '60',
      });
    }
    let body = {};
    try {
      body = await request.json();
    } catch (e) {
      return json({ ok: false, error: 'invalid_json', message: 'JSON 본문이 필요합니다.' }, 400);
    }
    const out = await toggleReaction(env, slug, id, body && body.emoji, principal.agent || (body && body.sender));
    if (out.error) return json({ ok: false, error: 'invalid_request', message: out.error }, out.status || 400);
    return json({ ok: true, room, message_id: id, reactions: out.reactions });
  }

  return json({ ok: false, error: 'not_found', message: '알 수 없는 API 경로입니다. /api/docs 를 확인하세요.' }, 404);
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: CORS });
    if (url.pathname === '/mcp' || url.pathname === '/mcp/') {
      try {
        return await handleMcp(request, env, url, ctx);
      } catch (err) {
        return json(rpcError(null, -32603, '서버 오류: ' + String(err && err.message ? err.message : err)), 500);
      }
    }
    if (url.pathname === '/api' || url.pathname.startsWith('/api/')) {
      try {
        return await handleApi(request, env, url, ctx);
      } catch (err) {
        return json(
          { ok: false, error: 'server_error', message: String(err && err.message ? err.message : err) },
          500
        );
      }
    }
    return env.ASSETS.fetch(request);
  },
};
