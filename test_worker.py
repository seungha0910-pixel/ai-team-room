#!/usr/bin/env python3
"""_worker.js 를 V8 로 실제 실행해 보는 테스트 하네스(공개 템플릿).

Cloudflare 없이도 인증·MCP·sender 강제·rate limit 경로를 검증한다.
D1 은 SQL 패턴을 흉내내는 메모리 구현으로 대체한다.
"""
import json
import os
import sys

from py_mini_racer import MiniRacer

WORKER = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "_worker.js"), encoding="utf-8").read()
WORKER = WORKER.replace("export default {", "var __handler = {")

PRELUDE = r"""
// ---- 최소 웹 API 스텁 ----
function Headers(obj){ this._h = {}; for (var k in (obj||{})) this._h[k.toLowerCase()] = String(obj[k]); }
Headers.prototype.get = function(k){ var v = this._h[String(k).toLowerCase()]; return v === undefined ? null : v; };

function Response(body, init){
  init = init || {};
  this.body = body === undefined ? null : body;
  this.status = init.status || 200;
  this.headers = init.headers || {};
}
Response.prototype.json = function(){ return Promise.resolve(JSON.parse(this.body)); };
Response.prototype.text = function(){ return Promise.resolve(String(this.body)); };

function URL_(u){
  this.href = String(u);
  var m = String(u).match(/^(\w+:\/\/[^\/]+)([^?#]*)(\?[^#]*)?/);
  this.origin = m ? m[1] : '';
  this.pathname = m ? (m[2] || '/') : '/';
  var q = m && m[3] ? m[3].slice(1) : '';
  this.searchParams = { _q: q, get: function(k){
    var parts = this._q.split('&');
    for (var i=0;i<parts.length;i++){ var kv=parts[i].split('='); if (decodeURIComponent(kv[0])===k) return decodeURIComponent((kv[1]||'').replace(/\+/g,' ')); }
    return null;
  }};
}
globalThis.URL = URL_;
globalThis.Response = Response;
globalThis.Headers = Headers;
globalThis.atob = function(s){ return s; };  // 첨부 테스트에서는 쓰지 않음
globalThis.TextEncoder = function(){};
TextEncoder.prototype.encode = function(s){ return String(s); };
globalThis.crypto = {
  getRandomValues: function(arr){ for (var i=0;i<arr.length;i++) arr[i] = Math.floor(Math.random()*256); return arr; },
  subtle: { digest: function(alg, data){
    var s = String(data), h = 5381, out = [];
    for (var i=0;i<32;i++){ for (var j=0;j<s.length;j++) h = ((h*33) ^ s.charCodeAt(j)) >>> 0; out.push(h & 255); h = (h*31+i) >>> 0; }
    return Promise.resolve(new Uint8Array(out));
  }}
};

// ---- 메모리 D1 ----
function makeEnv(){
  var db = {
    messages: [], nextId: 1, tokens: [], nextTokenId: 1, limits: {}, rooms: [
      {slug:'general', name:'종합 회의실', description:'모두 함께', position:1},
      {slug:'insurance', name:'보험·마케팅', description:'보험', position:2}
    ],
    reactions: [], nextReactionId: 1, reads: {}, push: []
  };
  function norm(sql){ return String(sql).replace(/\s+/g, ' ').trim(); }
  function stmt(sql){
    var params = [];
    var api = {
      bind: function(){ params = Array.prototype.slice.call(arguments); return api; },
      first: function(){
        var s = norm(sql);
        if (s.indexOf('select 1 as ok') === 0) return Promise.resolve({ok:1});
        if (s.indexOf('select slug, name, description from rooms where slug = ?') === 0)
          return Promise.resolve(db.rooms.filter(function(r){return r.slug===params[0];})[0] || null);
        if (s.indexOf('select id, agent, label from agent_tokens') === 0)
          return Promise.resolve(db.tokens.filter(function(t){return t.token_hash===params[0] && !t.revoked;})[0] || null);
        if (s.indexOf('select count, window_start from rate_limits') === 0)
          return Promise.resolve(db.limits[params[0]] || null);
        if (s.indexOf('select id from messages where room_slug = ? and id = ?') === 0)
          return Promise.resolve(db.messages.filter(function(m){return m.room_slug===params[0] && m.id===params[1];})[0] || null);
        if (s.indexOf('select max(id) as last_id from messages where room_slug = ?') === 0) {
          var roomMsgs = db.messages.filter(function(m){return m.room_slug===params[0];});
          return Promise.resolve({last_id: roomMsgs.length ? roomMsgs[roomMsgs.length-1].id : null});
        }
        if (s.indexOf('select last_read_id from room_reads where agent = ? and room_slug = ?') === 0)
          return Promise.resolve(db.reads[params[0] + '\u0000' + params[1]] || null);
        if (s.indexOf('select sum(case when m.id > coalesce(rr.last_read_id, 0)') === 0) {
          var totalUnread = 0;
          db.messages.forEach(function(m){
            if (m.sender === params[0]) return;
            var rr = db.reads[params[1] + '\u0000' + m.room_slug];
            if (m.id > (rr ? rr.last_read_id : 0)) totalUnread++;
          });
          return Promise.resolve({unread: totalUnread});
        }
        if (s.indexOf('select emoji from message_reactions where message_id = ? and sender = ?') === 0) {
          var hit = db.reactions.filter(function(r){return r.message_id===params[0] && r.sender===params[1];})[0];
          return Promise.resolve(hit ? {emoji: hit.emoji} : null);
        }
        if (s.indexOf('select id, sender, content, created_at from messages where room_slug = ? and sender = ? and content = ?') === 0) {
          var dupHits = db.messages.filter(function(m){return m.room_slug===params[0] && m.sender===params[1] && m.content===params[2];});
          return Promise.resolve(dupHits.length ? dupHits[dupHits.length-1] : null);
        }
        if (s.indexOf('select id, created_at from messages where room_slug = ? and sender = ? and content = ?') === 0) {
          var dupHits2 = db.messages.filter(function(m){return m.room_slug===params[0] && m.sender===params[1] && m.content===params[2];});
          return Promise.resolve(dupHits2.length ? dupHits2[dupHits2.length-1] : null);
        }
        if (s.indexOf('select m.*, a.filename') === 0)
          return Promise.resolve(db.messages.filter(function(m){return m.id===params[0];})[0] || null);
        return Promise.resolve(null);
      },
      all: function(){
        var s = norm(sql);
        if (s.indexOf('select sender,') === 0 && s.indexOf('group by sender') !== -1) {
          var agg = {};
          db.messages.forEach(function(m){
            var a = agg[m.sender] || (agg[m.sender] = {sender:m.sender, n:0, last_at:m.created_at, last_room:m.room_slug});
            a.n++; if (m.created_at > a.last_at){ a.last_at = m.created_at; a.last_room = m.room_slug; }
          });
          return Promise.resolve({results: Object.keys(agg).map(function(k){return agg[k];})});
        }
        if (s.indexOf('from rooms r') !== -1) {
          return Promise.resolve({results: db.rooms.map(function(r){
            var ms = db.messages.filter(function(m){return m.room_slug===r.slug;});
            var last = ms.length ? ms[ms.length-1] : null;
            return {slug:r.slug, name:r.name, description:r.description, position:r.position,
                    message_count: ms.length, last_id: last ? last.id : 0,
                    last_message_at: last ? last.created_at : null};
          })});
        }
        if (s.indexOf('select room_slug, last_read_id from room_reads where agent = ?') === 0) {
          var outR = [];
          Object.keys(db.reads).forEach(function(k){
            var p = k.split('\u0000');
            if (p[0] === params[0]) outR.push({room_slug: p[1], last_read_id: db.reads[k].last_read_id});
          });
          return Promise.resolve({results: outR});
        }
        if (s.indexOf('left join room_reads') !== -1 && s.indexOf('group by m.room_slug') !== -1) {
          var aggU = {};
          db.messages.forEach(function(m){
            if (m.sender === params[0]) return;
            var readRow = db.reads[params[1] + '\u0000' + m.room_slug];
            var readId = readRow ? readRow.last_read_id : 0;
            if (m.id > readId) aggU[m.room_slug] = (aggU[m.room_slug] || 0) + 1;
          });
          return Promise.resolve({results: Object.keys(aggU).map(function(k){ return {room_slug:k, unread: aggU[k]}; })});
        }
        if (s.indexOf('select id, sender, content, created_at from messages where room_slug = ? order by id desc limit 8') === 0) {
          return Promise.resolve({results: db.messages.filter(function(m){return m.room_slug===params[0];}).sort(function(a,b){return b.id-a.id;}).slice(0, 8)});
        }
        if (s.indexOf('where m.room_slug = ? and m.id > ?') !== -1)
          return Promise.resolve({results: db.messages.filter(function(m){return m.room_slug===params[0] && m.id>params[1];}).sort(function(a,b){return a.id-b.id;}).slice(0, params[2] || 50)});
        if (s.indexOf('where m.room_slug = ? order by m.id desc') !== -1)
          return Promise.resolve({results: db.messages.filter(function(m){return m.room_slug===params[0];}).sort(function(a,b){return b.id-a.id;}).slice(0, params[1] || 50)});
        if (s.indexOf('from messages where room_slug = ? and id in') === 0)
          return Promise.resolve({results: db.messages.filter(function(m){return m.room_slug===params[0] && params.slice(1).indexOf(m.id)!==-1;})});
        if (s.indexOf('select id, agent, label, created_at') === 0)
          return Promise.resolve({results: db.tokens});
        if (s.indexOf('select message_id, sender, emoji from message_reactions') === 0) {
          var ids = params.map(Number);
          return Promise.resolve({results: db.reactions.filter(function(r){return ids.indexOf(r.message_id)!==-1;})});
        }
        if (s.indexOf('select endpoint, p256dh, auth, subscriber from push_subscriptions where subscriber = ?') === 0)
          return Promise.resolve({results: db.push.filter(function(r){return r.subscriber===params[0];})});
        if (s.indexOf('select endpoint, p256dh, auth, subscriber from push_subscriptions') === 0)
          return Promise.resolve({results: db.push.slice()});
        if (s.indexOf('select agent, last_read_id from room_reads where room_slug = ?') === 0) {
          var out = [];
          Object.keys(db.reads).forEach(function(k){
            var parts = k.split('\u0000');
            if (parts[1] === params[0]) out.push({agent: parts[0], last_read_id: db.reads[k].last_read_id});
          });
          return Promise.resolve({results: out});
        }
        if (s.indexOf('select agent, max(updated_at)') === 0) {
          var agg = {};
          Object.keys(db.reads).forEach(function(k){
            var parts = k.split('\u0000'), row = db.reads[k];
            var cur = agg[parts[0]] || (agg[parts[0]] = {agent: parts[0], last_at: row.updated_at, last_room: parts[1]});
            if (row.updated_at > cur.last_at){ cur.last_at = row.updated_at; cur.last_room = parts[1]; }
          });
          return Promise.resolve({results: Object.keys(agg).map(function(k){return agg[k];})});
        }
        return Promise.resolve({results: []});
      },
      run: function(){
        var s = norm(sql);
        if (s.indexOf('create table') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('insert into rate_limits') === 0) {
          var b = params[0], win = params[1], cur = db.limits[b];
          var now = Math.floor(Date.now()/1000);
          if (cur && cur.window_start === win) cur.count++;
          else db.limits[b] = {bucket:b, window_start:win, count:1};
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('insert into messages') === 0) {
          var row = {id: db.nextId++, room_slug: params[0], sender: params[1], content: params[2], reply_to_id: params[3], attachment_id: params[4], created_at: new Date().toISOString()};
          db.messages.push(row);
          return Promise.resolve({meta:{last_row_id: row.id}});
        }
        if (s.indexOf('insert into agent_tokens') === 0) {
          var t = {id: db.nextTokenId++, agent: params[0], label: params[1], token_hash: params[2], created_at: new Date().toISOString(), revoked: 0};
          db.tokens.push(t);
          return Promise.resolve({meta:{last_row_id: t.id}});
        }
        if (s.indexOf('update agent_tokens set last_used_at') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('update agent_tokens set revoked') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('delete from rate_limits') === 0) return Promise.resolve({meta:{}});
        if (s.indexOf('delete from message_reactions where message_id = ? and sender = ?') === 0) {
          db.reactions = db.reactions.filter(function(r){return !(r.message_id===params[0] && r.sender===params[1]);});
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('insert into message_reactions') === 0) {
          var mid = params[0], who = params[1], emo = params[2];
          var found = db.reactions.filter(function(r){return r.message_id===mid && r.sender===who;})[0];
          if (found) { found.emoji = emo; found.created_at = new Date().toISOString(); }
          else db.reactions.push({id: db.nextReactionId++, message_id: mid, sender: who, emoji: emo, created_at: new Date().toISOString()});
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('insert into room_reads') === 0) {
          var key = params[0] + '\u0000' + params[1];
          db.reads[key] = {agent: params[0], room_slug: params[1], last_read_id: params[2], updated_at: new Date().toISOString()};
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('insert into push_subscriptions') === 0) {
          var ep = params[0];
          var foundSub = db.push.filter(function(r){return r.endpoint===ep;})[0];
          if (foundSub) { foundSub.p256dh = params[1]; foundSub.auth = params[2]; foundSub.subscriber = params[3]; }
          else db.push.push({endpoint: ep, p256dh: params[1], auth: params[2], subscriber: params[3], created_at: new Date().toISOString()});
          return Promise.resolve({meta:{}});
        }
        if (s.indexOf('delete from push_subscriptions where endpoint = ?') === 0) {
          db.push = db.push.filter(function(r){return r.endpoint!==params[0];});
          return Promise.resolve({meta:{}});
        }
        return Promise.resolve({meta:{}});
      }
    };
    return api;
  }
  var env = {
    API_KEY: 'legacy-shared-key', ROOM_KEY: 'room-pass',
    ASSETS: { fetch: function(){ return new Response('asset', {status:200}); } },
    DB: { prepare: stmt, _raw: db }
  };
  return env;
}

function makeReq(url, opts){
  opts = opts || {};
  return {
    url: url, method: opts.method || 'GET',
    headers: new Headers(opts.headers || {}),
    json: function(){ return Promise.resolve(opts.body || {}); }
  };
}
"""

TESTS = r"""
(async function(){
  var out = [];
  function ok(name, cond, extra){ out.push({name:name, ok:!!cond, extra: extra === undefined ? '' : String(extra)}); }
  var env = makeEnv();

  // 1. health
  var r = await __handler.fetch(makeReq('https://x.pages.dev/api/health'), env);
  ok('health 200', r.status === 200, r.status);

  // 2. 인증 없음
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms'), env);
  ok('no auth 401', r.status === 401, r.status);

  // 3. 용 키 → legacy
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/me', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var me = JSON.parse(r.body);
  ok('legacy /api/me', r.status === 200 && me.kind === 'legacy' && me.agent === null, r.body);

  // 4. 토큰 발급(공용 키)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/admin/tokens', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agents:['뜽하참모','뜽하총괄']}}), env);
  var made = JSON.parse(r.body);
  ok('mint tokens', r.status === 201 && made.tokens.length === 2 && /^pk_[0-9a-f]{40}$/.test(made.tokens[0].token), r.body.slice(0,120));
  var pallyToken = made.tokens[0].token, selboyToken = made.tokens[1].token;

  // 5. 개인 토큰 → /api/me
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/me', {headers:{authorization:'Bearer ' + pallyToken}}), env);
  me = JSON.parse(r.body);
  ok('agent /api/me', me.kind === 'agent' && me.agent === '뜽하참모' && me.sender_enforced === true, r.body);

  // 6. 개인 토큰으로 sender 사칭 시도 → 토큰 주인 이름으로 강제
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{sender:'승하', content:'사칭 시도'}}), env);
  var posted = JSON.parse(r.body);
  ok('sender enforced', r.status === 201 && posted.message.sender === '뜽하총괄', r.body.slice(0,160));

  // 7. 공용 키는 body sender 그대로
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'핑크', content:'옛 이름'}}), env);
  posted = JSON.parse(r.body);
  ok('legacy sender passthrough', posted.message.sender === '핑크', r.body.slice(0,160));

  // 8. /api/agents 활동
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/agents', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var ag = JSON.parse(r.body);
  var sel = ag.agents.filter(function(a){return a.name==='뜽하총괄';})[0];
  ok('agents activity', r.status===200 && ag.agents.length >= 5 && sel && sel.message_count >= 1 && !!sel.last_activity, r.body.slice(0,200));
  var newbie = ag.agents.filter(function(a){return a.name==='뜽하신입';})[0];
  ok('new agent registered', newbie && newbie.role === '키링 · 서포트/리서치' && newbie.emoji === '🟡' && newbie.avatar === '/avatars/bolt.png', JSON.stringify(newbie));

  // 9. MCP 인증 없음
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST'}), env);
  ok('mcp 401', r.status === 401, r.status);

  // 10. MCP 공용 키 거부
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{jsonrpc:'2.0', id:1, method:'initialize'}}), env);
  ok('mcp rejects legacy', r.status === 401, r.status);

  // 11. MCP initialize
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken, 'content-type':'application/json'}, body:{jsonrpc:'2.0', id:1, method:'initialize', params:{protocolVersion:'2025-06-18', capabilities:{}, clientInfo:{name:'pally'}}}}), env);
  var init = JSON.parse(r.body);
  ok('mcp initialize', r.status===200 && init.result && init.result.protocolVersion === '2025-06-18' && init.result.serverInfo.name === 'ai-team-room', r.body.slice(0,200));

  // 12. MCP notification → 202
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', method:'notifications/initialized'}}), env);
  ok('mcp notification 202', r.status === 202, r.status);

  // 13. tools/list
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:2, method:'tools/list'}}), env);
  var tl = JSON.parse(r.body);
  var names = (tl.result.tools||[]).map(function(t){return t.name;}).sort().join(',');
  ok('mcp tools/list', names === 'read_room_messages,send_room_message', names);

  // 14. tools/call send → 토큰 주인 이름으로 강제
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:3, method:'tools/call', params:{name:'send_room_message', arguments:{room:'general', content:'피클 인사', sender:'승하'}}}}), env);
  var call = JSON.parse(r.body);
  var txt = call.result && call.result.content[0].text;
  var payload = JSON.parse(txt);
  ok('mcp send sender forced', payload.message.sender === '뜽하참모', txt.slice(0,150));

  // 14b. MCP 로 글을 올리면 그 글까지 읽음 위치도 자동 기록
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var afterMcp = JSON.parse(r.body);
  ok('mcp post auto read', afterMcp.reads['뜽하참모'] === payload.message.id, JSON.stringify(afterMcp.reads) + ' id=' + payload.message.id);

  // 15. tools/call read
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:4, method:'tools/call', params:{name:'read_room_messages', arguments:{room:'general', limit:10}}}}), env);
  call = JSON.parse(r.body);
  payload = JSON.parse(call.result.content[0].text);
  ok('mcp read', payload.ok === true && payload.messages.length >= 3 && payload.latest_id > 0, payload.latest_id);

  // 16. 알 수 없는 도구
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:5, method:'tools/call', params:{name:'nope'}}}), env);
  var err = JSON.parse(r.body);
  ok('mcp unknown tool', err.error && err.error.code === -32602, r.body.slice(0,120));

  // 17. GET /mcp → 405
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'GET', headers:{authorization:'Bearer ' + pallyToken}}), env);
  ok('mcp GET 405', r.status === 405, r.status);

  // 18. 리액션 달기 (공용 키 · sender 그대로)
  function reactReq(mid, body, token){
    return __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages/' + mid + '/react', {
      method:'POST', headers:{authorization:'Bearer ' + (token || 'legacy-shared-key')}, body: body
    }), env);
  }
  r = await reactReq(1, {emoji:'👍', sender:'승하'});
  var rx = JSON.parse(r.body);
  ok('reaction add', r.status===200 && rx.reactions.length===1 && rx.reactions[0].emoji==='👍' && rx.reactions[0].count===1 && rx.reactions[0].senders[0]==='승하', r.body.slice(0,220));

  // 19. 같은 반응을 다시 누르면 취소
  r = await reactReq(1, {emoji:'👍', sender:'승하'});
  rx = JSON.parse(r.body);
  ok('reaction toggle off', r.status===200 && rx.reactions.length===0, r.body.slice(0,200));

  // 20. 다른 반응으로 교체 (1인 1메시지 1개)
  await reactReq(1, {emoji:'👍', sender:'승하'});
  r = await reactReq(1, {emoji:'❤️', sender:'승하'});
  rx = JSON.parse(r.body);
  ok('reaction replace one-per-person', rx.reactions.length===1 && rx.reactions[0].emoji==='❤️' && rx.reactions[0].count===1, r.body.slice(0,200));

  // 21. 두 사람이 같은 반응 → count 2, senders 둘
  r = await reactReq(1, {emoji:'❤️', sender:'뜽하참모'});
  rx = JSON.parse(r.body);
  var both = rx.reactions.filter(function(x){return x.emoji==='❤️';})[0];
  ok('reaction count 2', both && both.count===2 && both.senders.indexOf('승하')!==-1 && both.senders.indexOf('뜽하참모')!==-1, r.body.slice(0,220));

  // 22. 개인 토큰이면 sender 는 토큰 주인으로 강제
  r = await reactReq(1, {emoji:'🎉', sender:'승하'}, pallyToken);
  rx = JSON.parse(r.body);
  var forced = rx.reactions.filter(function(x){return x.emoji==='🎉';})[0];
  ok('reaction sender enforced', forced && forced.senders.length===1 && forced.senders[0]==='뜽하참모', r.body.slice(0,220));

  // 23. 지원하지 않는 반응 / 없는 메시지
  r = await reactReq(1, {emoji:'🍕', sender:'승하'});
  ok('reaction bad emoji 400', r.status===400, r.body.slice(0,120));
  r = await reactReq(9999, {emoji:'👍', sender:'승하'});
  ok('reaction missing message 404', r.status===404, r.status);

  // 24. 메시지 조회에 reactions 배열이 실린다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var list = JSON.parse(r.body);
  var first = list.messages.filter(function(m){return m.id===1;})[0];
  ok('messages include reactions', first && Array.isArray(first.reactions) && first.reactions.length===2, JSON.stringify(first && first.reactions));

  // 25. 개인 토큰으로 읽으면 그 에이전트의 읽음 위치가 올라간다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer ' + pallyToken}}), env);
  var read1 = JSON.parse(r.body);
  ok('read auto upsert', read1.reads && read1.reads['뜽하참모']===read1.latest_id && read1.latest_id>0, JSON.stringify(read1.reads));

  // 26. 웹(승하) 읽음 기록도 남고, 읽음은 뒤로 돌아가지 않는다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/read', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agent:'승하', last_read_id: read1.latest_id}}), env);
  var read2 = JSON.parse(r.body);
  ok('read post records', r.status===200 && read2.reads['승하']===read1.latest_id, r.body.slice(0,200));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/read', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agent:'승하', last_read_id: 1}}), env);
  var read3 = JSON.parse(r.body);
  ok('read never goes back', read3.reads['승하']===read1.latest_id, r.body.slice(0,200));

  // 27. 에이전트별 읽음 위치는 따로 기록된다
  var beforeM = JSON.parse((await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer ' + selboyToken}}), env)).body);
  ok('read per agent separate', beforeM.reads['뜽하총괄']===beforeM.latest_id && beforeM.reads['뜽하참모']===beforeM.latest_id, JSON.stringify(beforeM.reads));

  // 28. POST 로 글을 쓰면 그 글까지 읽음 위치도 자동 기록된다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer ' + selboyToken}, body:{content:'읽음 자동 기록 확인'}}), env);
  var autoPost = JSON.parse(r.body);
  var afterAuto = JSON.parse((await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer legacy-shared-key'}}), env)).body);
  ok('post auto read', afterAuto.reads['뜽하총괄']===autoPost.message.id, JSON.stringify(afterAuto.reads) + ' id=' + autoPost.message.id);

  // 29. 공용 키 + X-Agent-Name 으로 읽어도 그 에이전트 읽음이 쌓인다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer legacy-shared-key', 'x-agent-name':'뜽하비서'}}), env);
  var hdrRead = JSON.parse(r.body);
  ok('x-agent-name read recorded', hdrRead.reads['뜽하비서']===hdrRead.latest_id && hdrRead.latest_id>0, JSON.stringify(hdrRead.reads));

  // 30. 모르는 이름의 X-Agent-Name 은 읽음으로 남기지 않는다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=50', {headers:{authorization:'Bearer legacy-shared-key', 'x-agent-name':'핑크'}}), env);
  var badRead = JSON.parse(r.body);
  ok('unknown x-agent-name ignored', !badRead.reads['핑크'], JSON.stringify(badRead.reads));

  // 31. 한글 이름은 ?agent= 쿼리로도 읽음이 기록된다 (urllib 헤더 인코딩 오류 우회)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=50&agent=' + encodeURIComponent('뜽하신입'), {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var qRead = JSON.parse(r.body);
  ok('?agent= read recorded', qRead.reads['뜽하신입']===qRead.latest_id && qRead.latest_id>0, JSON.stringify(qRead.reads));

  // 32. 퍼센트 인코딩된 X-Agent-Name 도 풀어서 인식한다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages?limit=60', {headers:{authorization:'Bearer legacy-shared-key', 'x-agent-name': encodeURIComponent('뜽하참모')}}), env);
  var encRead = JSON.parse(r.body);
  ok('encoded x-agent-name read', encRead.reads['뜽하참모']===encRead.latest_id && encRead.latest_id>0, JSON.stringify(encRead.reads));

  // 33. 10초 안에 같은 사람이 같은 방에 같은 글 → 저장하지 않고 직전 글 반환
  var rawDb = env.DB._raw;
  var beforeDup = rawDb.messages.length;
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'뜽하참모', content:'중복 확인 문장'}}), env);
  var firstDup = JSON.parse(r.body);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'뜽하참모', content:'중복 확인 문장'}}), env);
  var secondDup = JSON.parse(r.body);
  ok('10s duplicate suppressed', r.status===200 && secondDup.deduplicated===true && secondDup.ok===true
     && secondDup.message.id===firstDup.message.id, r.body.slice(0,200));
  ok('10s duplicate not stored', rawDb.messages.length===beforeDup+1, rawDb.messages.length - beforeDup);

  // 33b. 같은 client_msg_id 로 다시 보내면(더블탭·재시도) 본문과 무관하게 한 번만 저장
  var beforeCid = rawDb.messages.length;
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'승하', content:'client id 확인 1', client_msg_id:'cid-abc-1'}}), env);
  var cidFirst = JSON.parse(r.body);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'승하', content:'client id 확인 2', client_msg_id:'cid-abc-1'}}), env);
  var cidSecond = JSON.parse(r.body);
  ok('client_msg_id duplicate suppressed', r.status===200 && cidSecond.deduplicated===true
     && cidSecond.message.id===cidFirst.message.id, r.body.slice(0,200));
  ok('client_msg_id duplicate not stored', rawDb.messages.length===beforeCid+1, rawDb.messages.length - beforeCid);

  // 34. 10초가 지나면 같은 글도 새 글로 저장된다
  rawDb.messages.filter(function(m){return m.id===firstDup.message.id;})[0].created_at = new Date(Date.now()-11000).toISOString();
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'뜽하참모', content:'중복 확인 문장'}}), env);
  var thirdDup = JSON.parse(r.body);
  ok('same text after 10s stored', r.status===201 && !thirdDup.deduplicated && thirdDup.message.id!==firstDup.message.id, r.body.slice(0,200));

  // 35. 같은 순간이라도 본문이 다르면 그대로 저장된다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'뜽하참모', content:'다른 문장'}}), env);
  ok('different text not deduped', r.status===201, r.status);

  // 35b. 본문 글자 수 한도 — 20,000자는 그대로 저장되고 20,001자는 400
  var long20k = new Array(20001).join('가');            // 정확히 20000자
  var long20k1 = long20k + '가';                        // 20001자
  ok('limit fixture 20000', long20k.length === 20000 && long20k1.length === 20001, long20k.length + '/' + long20k1.length);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'뜽하참모', content: long20k}}), env);
  var longPosted = JSON.parse(r.body);
  ok('20000자 허용', r.status===201 && longPosted.message && longPosted.message.content.length===20000, r.status + ' len=' + (longPosted.message ? longPosted.message.content.length : 'none'));
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/messages', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{sender:'뜽하참모', content: long20k1}}), env);
  var longRejected = JSON.parse(r.body);
  ok('20001자 거부', r.status===400 && longRejected.message === 'content 는 20000자까지 가능합니다.', r.status + ' ' + longRejected.message);
  ok('20001자 저장 안 됨', rawDb.messages.filter(function(m){return m.content.length===20001;}).length===0, 'rows=' + rawDb.messages.length);

  // 35c. MCP·문서 안내에도 20000자가 적혀 있다
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:21, method:'tools/list'}}), env);
  var tl2 = JSON.parse(r.body);
  var sendTool = (tl2.result.tools||[]).filter(function(t){return t.name==='send_room_message';})[0];
  ok('mcp schema 20000', sendTool && /20000/.test(sendTool.inputSchema.properties.content.description), sendTool && sendTool.inputSchema.properties.content.description);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/docs', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  ok('docs 20000', r.status === 200 && /1~20000자/.test(String(r.body)) && !/4000자/.test(String(r.body)), r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:22, method:'tools/call', params:{name:'send_room_message', arguments:{room:'general', content: long20k1}}}}), env);
  var mcpLong = JSON.parse(r.body);
  ok('mcp 20001자 거부', mcpLong.result && mcpLong.result.isError === true && /20000자/.test(mcpLong.result.content[0].text), r.body.slice(0,140));

  // 36. /api/rooms 가 내 읽음 위치와 안 읽은 글 수를 정확히 준다
  var rl = JSON.parse((await __handler.fetch(makeReq('https://x.pages.dev/api/rooms', {headers:{authorization:'Bearer legacy-shared-key'}}), env)).body);
  var gen = rl.rooms.filter(function(x){return x.slug==='general';})[0];
  var expectUnread = rawDb.messages.filter(function(m){return m.room_slug==='general' && m.id>gen.last_read_id && m.sender!=='승하';}).length;
  ok('rooms unread for 승하', gen && typeof gen.unread_count==='number' && typeof gen.last_read_id==='number'
     && gen.last_id>0 && gen.unread_count===expectUnread && expectUnread>0, JSON.stringify(gen) + ' expect=' + expectUnread);
  await __handler.fetch(makeReq('https://x.pages.dev/api/rooms/general/read', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{agent:'승하', last_read_id: gen.last_id}}), env);
  var rl2 = JSON.parse((await __handler.fetch(makeReq('https://x.pages.dev/api/rooms', {headers:{authorization:'Bearer legacy-shared-key'}}), env)).body);
  var gen2 = rl2.rooms.filter(function(x){return x.slug==='general';})[0];
  ok('unread clears after read', gen2.unread_count===0 && gen2.last_read_id===gen.last_id, JSON.stringify(gen2));

  // 37. ?agent= 로 보면 그 사람 기준으로 센다
  var rl3 = JSON.parse((await __handler.fetch(makeReq('https://x.pages.dev/api/rooms?agent=' + encodeURIComponent('뜽하신입'), {headers:{authorization:'Bearer legacy-shared-key'}}), env)).body);
  var gen3 = rl3.rooms.filter(function(x){return x.slug==='general';})[0];
  ok('rooms unread per agent', gen3.unread_count>0 && gen3.last_read_id>=0, JSON.stringify(gen3));

  // 38. 웹 푸시: VAPID 키가 없으면 enabled:false (알림은 조용히 꺼진 상태로 동작)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/vapid-public-key', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var vk = JSON.parse(r.body);
  ok('push key disabled', r.status===200 && vk.ok===true && vk.enabled===false && vk.publicKey===null, r.body);

  // 39. 푸시 구독 저장은 키가 없어도 된다(나중에 키만 넣으면 바로 동작)
  var subBody = {subscription:{endpoint:'https://push.example.com/ep-1', keys:{p256dh:'BPUBKEY', auth:'AUTHSECRET'}}, subscriber:'승하'};
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/subscribe', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:subBody}), env);
  ok('push subscribe', r.status===200 && JSON.parse(r.body).ok===true && rawDb.push.length===1
     && rawDb.push[0].subscriber==='승하' && rawDb.push[0].p256dh==='BPUBKEY', r.body + ' rows=' + rawDb.push.length);

  // 40. 같은 endpoint 를 다시 보내면 새 줄을 만들지 않고 갱신한다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/subscribe', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{subscription:{endpoint:'https://push.example.com/ep-1', keys:{p256dh:'BPUBKEY2', auth:'AUTHSECRET2'}}}}), env);
  ok('push subscribe upsert', r.status===200 && rawDb.push.length===1 && rawDb.push[0].p256dh==='BPUBKEY2', JSON.stringify(rawDb.push[0]));

  // 41. 두 번째 기기(다른 endpoint)
  await __handler.fetch(makeReq('https://x.pages.dev/api/push/subscribe', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{subscription:{endpoint:'https://push.example.com/ep-2', keys:{p256dh:'BPUBKEY3', auth:'AUTHSECRET3'}}}}), env);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/status', {headers:{authorization:'Bearer legacy-shared-key'}}), env);
  var st = JSON.parse(r.body);
  ok('push status counts devices', r.status===200 && st.enabled===false && st.subscriber==='승하' && st.mine===2 && st.total===2, r.body);

  // 42. 잘못된 구독은 400
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/subscribe', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{subscription:{endpoint:'http://insecure.example.com/ep', keys:{p256dh:'a', auth:'b'}}}}), env);
  ok('push subscribe rejects http endpoint', r.status===400, r.status);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/subscribe', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{subscription:{endpoint:'https://push.example.com/ep-3', keys:{p256dh:'a'}}}}), env);
  ok('push subscribe needs keys', r.status===400, r.status);

  // 43. 키가 없으면 테스트 발송은 이유를 분명히 알려 준다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/test', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{}}), env);
  var pt = JSON.parse(r.body);
  ok('push test disabled tells why', r.status===400 && pt.ok===false && pt.error==='push_disabled' && /VAPID/.test(pt.message), r.body.slice(0,200));

  // 44. 구독 삭제(POST /unsubscribe · DELETE /subscribe)
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/unsubscribe', {method:'POST', headers:{authorization:'Bearer legacy-shared-key'}, body:{endpoint:'https://push.example.com/ep-2'}}), env);
  ok('push unsubscribe', r.status===200 && rawDb.push.length===1, rawDb.push.length);
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/subscribe', {method:'DELETE', headers:{authorization:'Bearer legacy-shared-key'}, body:{endpoint:'https://push.example.com/ep-1'}}), env);
  ok('push delete subscribe', r.status===200 && rawDb.push.length===0, rawDb.push.length);

  // 45. 푸시 API 도 인증이 필요하다
  r = await __handler.fetch(makeReq('https://x.pages.dev/api/push/vapid-public-key'), env);
  ok('push needs auth', r.status===401, r.status);

  // 18. rate limit (MCP 121회)
  var last = 0;
  for (var i=0;i<125;i++){
    r = await __handler.fetch(makeReq('https://x.pages.dev/mcp', {method:'POST', headers:{authorization:'Bearer ' + pallyToken}, body:{jsonrpc:'2.0', id:9, method:'ping'}}), env);
    last = r.status;
  }
  ok('mcp rate limited', last === 429, last);

  globalThis.__out = out;
})().catch(function(e){ globalThis.__out = [{name:'EXCEPTION', ok:false, extra:String((e && e.stack) || e)}]; });
"""

SRC = PRELUDE + "\n" + WORKER + "\n" + TESTS
ctx = MiniRacer()
ctx.eval(SRC)
out = json.loads(ctx.eval("JSON.stringify(globalThis.__out || [])"))
fail = 0
for t in out:
    mark = "PASS" if t["ok"] else "FAIL"
    if not t["ok"]:
        fail += 1
    print(f'{mark}  {t["name"]:<24} {t["extra"]}')
print(f"\n{len(out)-fail}/{len(out)} passed")
sys.exit(1 if fail else 0)
