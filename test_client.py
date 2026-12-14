#!/usr/bin/env python3
"""index.html 의 메시지 그리기 로직을 V8 로 실제 실행해 보는 테스트.

브라우저(Playwright) 없이 py_mini_racer 로 돌린다. index.html 안의
newMessages · nextLastId · appendMessages · loadMessages 원문을 마커
(`/* @test-begin 이름 */` ~ `/* @test-end 이름 */`)로 그대로 떼어 내
가짜 DOM·가짜 api 로 실행하므로, 화면에 올라가는 코드를 그대로 검사한다.

    python3 test_client.py            # 로컬 index.html
    python3 test_client.py live.html  # 배포된 화면 사본으로도 같은 검사를

검사하는 것
  - after= 폴링 응답이 방금 보낸 글을 다시 물고 와도 DOM·state 에 한 번만 남는다
  - 같은 응답 안에 같은 id 가 두 번 실려 와도 한 번만 남는다
  - lastId 는 뒤로 가지 않는다(늦은 응답이 지나간 번호로 되돌리지 않음)
  - 방을 바꾼 뒤 늦게 온 이전 방 응답은 화면·lastId 를 건드리지 않는다
  - 초기 응답 도착 전에 보낸 글은 잃지 않고, 초기 응답에 들어 있으면 중복되지 않는다
"""
import json
import os
import re
import sys

from py_mini_racer import MiniRacer

HERE = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "index.html")
HTML = open(HTML_PATH, encoding="utf-8").read()


def extract(name):
    m = re.search(
        r"/\* @test-begin " + re.escape(name) + r" \*/(.*?)/\* @test-end " + re.escape(name) + r" \*/",
        HTML,
        re.S,
    )
    if not m:
        raise SystemExit("index.html 에서 @test-begin %s 마커를 찾지 못했습니다" % name)
    return m.group(1)


PRELUDE = r"""
var results = [];
function ok(name, cond, extra){ results.push({name:name, ok:!!cond, extra: extra === undefined ? '' : String(extra)}); }

/* ---- 가짜 화면 ---- */
function FakeBox(){ this.parts = []; }
Object.defineProperty(FakeBox.prototype, 'innerHTML', {
  get: function(){ return this.parts.join(''); },
  set: function(v){ this.parts = v ? [String(v)] : []; }
});
FakeBox.prototype.insertAdjacentHTML = function(pos, html){
  if (pos !== 'beforeend') throw new Error('insertAdjacentHTML: ' + pos);
  this.parts.push(String(html));
};
FakeBox.prototype.querySelector = function(sel){
  if (sel === '.empty' && this.innerHTML.indexOf('class="empty"') !== -1){
    var self = this;
    return { remove: function(){ self.parts = self.parts.filter(function(p){ return p.indexOf('class="empty"') === -1; }); } };
  }
  return null;
};
FakeBox.prototype.total = function(){ return (this.innerHTML.match(/data-id="/g) || []).length; };
FakeBox.prototype.count = function(id){ return this.innerHTML.split('data-id="' + id + '"').length - 1; };

var elMessages = new FakeBox();

/* ---- 가짜 상태 · 서버 ---- */
var state = {room:'general', messages:[], lastId:0, loading:false, reads:{}, markedId:0, timer:null, key:'k'};
var apiCalls = [];
function api(q, opts){
  return new Promise(function(resolve, reject){ apiCalls.push({q:q, opts:opts, resolve:resolve, reject:reject}); });
}
var markCalls = [];
function markReadOnServer(id){ markCalls.push(id); }
var seenWrites = {};
var localStorage = {
  getItem: function(k){ return Object.prototype.hasOwnProperty.call(seenWrites, k) ? seenWrites[k] : null; },
  setItem: function(k, v){ seenWrites[k] = String(v); },
  removeItem: function(k){ delete seenWrites[k]; }
};
function seenKey(room){ return 'ai_team_room_seen_' + room; }
function kstDay(){ return '2026-12-14'; }
function kstTime(){ return '12:00'; }
function msgHtml(m){ return '<i data-id="' + m.id + '"></i>'; }
function renderAll(){
  elMessages.innerHTML = state.messages.map(function(m){ return '<i data-id="' + m.id + '"></i>'; }).join('');
}
function applyReadMarks(){}
function canMarkRead(){ return true; }
function nearBottom(){ return true; }
function scrollBottom(){}
function clearUnseen(){}
function updateNewMsg(){}
var unseen = 0;
function updateRoomHeader(){}
function setStatus(){}
function openGate(){}
function ids(){ return state.messages.map(function(m){ return m.id; }).join(','); }
function reset(){
  state.room = 'general';
  state.messages = [];
  state.lastId = 0;
  state.loading = false;
  state.reads = {};
  state.markedId = 0;
  elMessages.innerHTML = '';
  apiCalls.length = 0;
  markCalls.length = 0;
  seenWrites = {};
  loadSeq = 0;
}
"""


TESTS = r"""
(async function(){

  /* ---------- 0. 병합 함수 단위 ---------- */
  ok('newMessages: 이미 있는 id 는 뺀다',
     newMessages([{id:1}], [{id:1},{id:2}]).map(function(m){return m.id;}).join(',') === '2');
  ok('newMessages: id 없는 항목은 무시',
     newMessages([], [{content:'x'},{id:2}]).length === 1);
  ok('newMessages: 문자열/숫자 id 를 같은 것으로 본다',
     newMessages([{id:'3'}], [{id:3}]).length === 0);
  ok('nextLastId: 최대값으로만 간다',
     nextLastId(5, [{id:4},{id:7}]) === 7 && nextLastId(9, [{id:4}]) === 9 && nextLastId(0, []) === 0);

  /* ---------- 1. 첫 로드 ---------- */
  reset();
  var p = loadMessages(true);
  var req = apiCalls.shift();
  ok('초기 요청: limit=60 · after 없음', /limit=60/.test(req.q) && req.q.indexOf('after=') === -1, req.q);
  ok('초기 요청 중 loading', state.loading === true);
  req.resolve({messages:[{id:1},{id:2}], reads:{}});
  await p;
  ok('초기 2개 렌더', state.messages.length === 2 && elMessages.total() === 2, elMessages.innerHTML);
  ok('초기 lastId=2', state.lastId === 2, state.lastId);
  ok('초기 loading 해제', state.loading === false);
  ok('초기 읽음 위치 기록', markCalls.join(',') === '2', markCalls.join(','));
  ok('seen 저장', seenWrites[seenKey('general')] === '2', seenWrites[seenKey('general')]);

  /* ---------- 2. 핵심 버그: 보낸 글 + 늦은 폴링 응답이 같은 id ---------- */
  p = loadMessages(false);
  req = apiCalls.shift();
  ok('폴링 요청: after=2', /after=2/.test(req.q), req.q);
  /* send() 응답이 먼저 도착해 화면에 붙인 상황 */
  state.lastId = 3;
  appendMessages([{id:3}], true);
  markReadOnServer(3);
  ok('보낸 글 먼저 1개', elMessages.count(3) === 1 && elMessages.total() === 3, elMessages.innerHTML);
  /* 그 뒤 폴링 응답이 같은 3번을 다시 물고 온다 */
  req.resolve({messages:[{id:3}], reads:{}});
  await p;
  ok('중복 폴링: DOM 에 한 번만', elMessages.count(3) === 1 && elMessages.total() === 3, elMessages.innerHTML);
  ok('중복 폴링: state 에 한 번만',
     state.messages.filter(function(m){ return m.id === 3; }).length === 1 && ids() === '1,2,3', ids());
  ok('중복 폴링: lastId 그대로 3', state.lastId === 3, state.lastId);
  ok('새 글이 없으면 읽음 위치 안 올림', markCalls.length === 2, markCalls.join(','));

  /* ---------- 3. 응답 안에 같은 id 가 두 번 ---------- */
  p = loadMessages(false);
  req = apiCalls.shift();
  req.resolve({messages:[{id:3},{id:4},{id:4}], reads:{}});
  await p;
  ok('응답 내 중복도 1번', elMessages.count(4) === 1 && elMessages.total() === 4, elMessages.innerHTML);
  ok('응답 내 중복: lastId=4', state.lastId === 4, state.lastId);
  ok('새 글 1개면 읽음 올림', markCalls[markCalls.length - 1] === 4, markCalls.join(','));

  /* ---------- 4. lastId 는 뒤로 가지 않는다 ---------- */
  state.lastId = 10;
  p = loadMessages(false);
  req = apiCalls.shift();
  ok('after=10', /after=10/.test(req.q), req.q);
  req.resolve({messages:[{id:9}]});
  await p;
  ok('늦은 응답이 lastId 를 되돌리지 않음', state.lastId === 10, state.lastId);

  /* ---------- 5. 방 전환 뒤 늦게 온 이전 방 응답 ---------- */
  reset();
  p = loadMessages(true);
  apiCalls.shift().resolve({messages:[{id:1},{id:2}]});
  await p;
  var pOld = loadMessages(false);            /* general 폴링 시작 */
  var reqOld = apiCalls.shift();
  /* switchRoom('saju') 이 하는 일 그대로 */
  state.room = 'saju'; state.lastId = 0; state.messages = []; state.markedId = 0;
  elMessages.innerHTML = '';
  state.loading = false; loadSeq++;
  var pNew = loadMessages(true);
  var reqNew = apiCalls.shift();
  ok('새 방 요청이 바로 나감', !!reqNew && reqNew.q.indexOf('/saju/') !== -1, reqNew && reqNew.q);
  reqOld.resolve({messages:[{id:3},{id:4}]});  /* 이전 방 응답이 뒤늦게 도착 */
  await pOld;
  ok('이전 방 늦은 응답은 버림', state.messages.length === 0 && elMessages.total() === 0, elMessages.innerHTML);
  ok('이전 방 응답이 lastId 를 안 건드림', state.lastId === 0, state.lastId);
  ok('새 방 요청은 아직 살아 있음', state.loading === true);
  reqNew.resolve({messages:[{id:100}]});
  await pNew;
  ok('새 방 1개 렌더', ids() === '100' && elMessages.total() === 1 && state.lastId === 100, ids());
  ok('새 방 loading 해제', state.loading === false);

  /* ---------- 6. 초기 응답에 방금 보낸 글이 들어 있는 경우 ---------- */
  reset();
  p = loadMessages(true);
  req = apiCalls.shift();
  state.lastId = 7;
  appendMessages([{id:7}], true);
  req.resolve({messages:[{id:5},{id:6},{id:7}]});
  await p;
  ok('초기 응답 + 보낸 글: 중복 없이 3개',
     ids() === '5,6,7' && elMessages.total() === 3, ids() + ' / ' + elMessages.innerHTML);
  ok('초기 응답 + 보낸 글: lastId=7', state.lastId === 7, state.lastId);

  /* ---------- 7. 초기 응답 전에 보낸 글은 잃지 않는다 ---------- */
  reset();
  p = loadMessages(true);
  req = apiCalls.shift();
  state.lastId = 9;
  appendMessages([{id:9}], true);
  req.resolve({messages:[{id:5},{id:6}]});
  await p;
  ok('초기 응답에 없던 보낸 글 보존', ids() === '5,6,9' && elMessages.total() === 3, ids());
  ok('보존한 글까지 lastId=9', state.lastId === 9, state.lastId);

  /* ---------- 8. 어떤 경우에도 state 에 같은 id 가 두 번 없어야 한다 ---------- */
  var seen = {}, dup = [];
  state.messages.forEach(function(m){ if (seen[m.id]) dup.push(m.id); seen[m.id] = true; });
  ok('state 에 중복 id 없음', dup.length === 0, dup.join(','));

  globalThis.__out = results;
})().catch(function(e){ globalThis.__out = [{name:'EXCEPTION', ok:false, extra:String((e && e.stack) || e)}]; });
"""

SRC = PRELUDE + "\n" + extract("message-merge") + "\n" + extract("appendMessages") + "\n" + extract("loadMessages") + "\n" + TESTS
ctx = MiniRacer()
ctx.eval(SRC)
out = json.loads(ctx.eval("JSON.stringify(globalThis.__out || [])"))
fail = 0
for t in out:
    mark = "PASS" if t["ok"] else "FAIL"
    if not t["ok"]:
        fail += 1
    print(f'{mark}  {t["name"]:<44} {t["extra"]}')
print(f"\n{len(out)-fail}/{len(out)} passed")
sys.exit(1 if fail else 0)
