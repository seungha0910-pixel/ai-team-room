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
  - @멘션 후보가 없을 때 PC 에서 Enter 를 누르면 팝업만 닫고 전송된다(줄바꿈 안 남음)
  - @멘션 후보가 있을 때는 Enter 로 멘션을 고르고 전송하지 않는다
  - 한글 조합 중(isComposing·keyCode 229) Enter 는 줄바꿈 대신 조합 확정 뒤 1회 전송된다
  - 조합이 끝난 직후 60ms 안의 Enter 도 전송되고, 두 번 눌러도 한 번만 나간다
  - 전송이 실패해도 입력창 끝에 쓸모없는 줄바꿈이 남지 않는다
  - 폰(거친 포인터)의 Enter 는 그대로 줄바꿈이다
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

/* ---- 키보드 테스트용: 가짜 시계 · 타이머 · 입력창 · 멘션 팝업 ---- */
var timers = [];
globalThis.setTimeout = function(fn, ms){ timers.push({fn:fn, ms:ms || 0}); return timers.length; };
function flushTimers(){
  var guard = 0;
  while (timers.length && guard++ < 50){ timers.shift().fn(); }
}
var viewport = 'pc';
var window = {
  innerWidth: 1280,
  matchMedia: function(q){
    if (q === '(hover: hover) and (pointer: fine)') return {matches: viewport === 'pc'};
    if (q === '(pointer: coarse)') return {matches: viewport !== 'pc'};
    return {matches: false};
  }
};
function FakeInput(){
  this.value = '';
  this.selectionStart = null;
  this.style = {};
  this.scrollHeight = 20;
  this.handlers = {};
}
FakeInput.prototype.addEventListener = function(type, fn){
  (this.handlers[type] = this.handlers[type] || []).push(fn);
};
FakeInput.prototype.fire = function(type, ev){
  (this.handlers[type] || []).forEach(function(fn){ fn(ev || {}); });
};
FakeInput.prototype.focus = function(){};
FakeInput.prototype.blur = function(){};
FakeInput.prototype.setSelectionRange = function(){ this.selectionStart = arguments[0]; };
var elInput = new FakeInput();
var mention = {open:false, query:'', index:0, start:-1, items:[], keepUntil:0};
var elMentionPop = {hidden:true, innerHTML:'', querySelector:function(){ return null; }};
function renderMention(){}
function closeMention(){ mention.open = false; mention.start = -1; elMentionPop.hidden = true; }
var pickCalls = [];
function pickMention(i){ pickCalls.push(i); closeMention(); }
var sendCalls = [];
var sendMode = 'ok';                    /* 'ok' | 'fail' */
function send(viaKeyboard){
  sendCalls.push({content: elInput.value, via: viaKeyboard});
  if (sendMode === 'ok') elInput.value = '';
}
/* 브라우저 흉내: 막지 않은 Enter 는 입력창에 줄바꿈을 넣는다. */
function keydown(ev){
  var e = {key:'', code:'', keyCode:13, isComposing:false, shiftKey:false, altKey:false,
           ctrlKey:false, metaKey:false, defaultPrevented:false,
           preventDefault: function(){ this.defaultPrevented = true; }};
  for (var k in ev) if (Object.prototype.hasOwnProperty.call(ev, k)) e[k] = ev[k];
  elInput.fire('keydown', e);
  var enter = e.key === 'Enter' || e.code === 'Enter' || e.code === 'NumpadEnter';
  if (enter && !e.defaultPrevented && !e.isComposing) elInput.value += '\n';
  return e;
}
var clock = 1000000;
var realNow = Date.now;
Date.now = function(){ return clock; };
function resetKeys(){
  clock += 10000;
  elInput.value = '';
  mention.open = false; mention.query = ''; mention.index = 0; mention.start = -1; mention.items = [];
  elMentionPop.hidden = true;
  viewport = 'pc';
  sendMode = 'ok';
  sendCalls.length = 0;
  pickCalls.length = 0;
  timers.length = 0;
  ime.composing = false; ime.endedAt = 0; ime.pending = ''; ime.pendingAt = 0; ime.sentAt = 0;
}
function lastSend(){ return sendCalls.length ? sendCalls[sendCalls.length - 1].content : null; }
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

  /* ---------- 9. @멘션 팝업이 열려 있을 때 Enter ---------- */
  /* 후보가 없으면(“맞는 이름이 없어요”) 팝업만 닫고 그대로 전송된다. */
  resetKeys();
  elInput.value = '@없는이름';
  mention.open = true; mention.items = []; elMentionPop.hidden = false;
  keydown({key:'Enter', code:'Enter', keyCode:13});
  ok('멘션 후보 없음 + PC Enter: 팝업 닫힘', mention.open === false && elMentionPop.hidden === true);
  ok('멘션 후보 없음 + PC Enter: 전송 1회', sendCalls.length === 1 && lastSend() === '@없는이름', JSON.stringify(sendCalls));
  ok('멘션 후보 없음 + PC Enter: 줄바꿈 안 남음', elInput.value.indexOf('\n') === -1, JSON.stringify(elInput.value));

  /* 후보가 있으면 Enter 는 멘션 선택이다(전송하면 안 된다). */
  resetKeys();
  elInput.value = '@뜽';
  mention.open = true; mention.items = [{name:'뜽하'}]; mention.index = 0; elMentionPop.hidden = false;
  keydown({key:'Enter', code:'Enter', keyCode:13});
  ok('멘션 후보 있음 + Enter: 멘션 선택', pickCalls.length === 1 && pickCalls[0] === 0);
  ok('멘션 후보 있음 + Enter: 전송 안 함', sendCalls.length === 0, JSON.stringify(sendCalls));

  /* ---------- 10. 한글 IME 조합 중 Enter → 조합 확정 뒤 전송 ---------- */
  resetKeys();
  elInput.value = '안녕';
  ime.composing = true;
  keydown({key:'Process', code:'Enter', keyCode:229, isComposing:true});
  ok('조합 중 Enter: 줄바꿈 안 들어감', elInput.value.indexOf('\n') === -1, JSON.stringify(elInput.value));
  ok('조합 중 Enter: 아직 전송 안 함', sendCalls.length === 0, JSON.stringify(sendCalls));
  /* 브라우저가 조합을 확정하면 compositionend 가 온다. */
  elInput.fire('compositionend', {});
  flushTimers();
  ok('조합 확정 뒤 전송 1회', sendCalls.length === 1 && lastSend() === '안녕', JSON.stringify(sendCalls));
  ok('조합 확정 뒤 입력창 비움', elInput.value === '', JSON.stringify(elInput.value));

  /* 조합은 끝났는데 브라우저가 확정 Enter 를 한 번 더 쏘는 경우 → 두 번 보내지 않는다. */
  resetKeys();
  elInput.value = '반가';
  ime.composing = true;
  keydown({key:'Enter', code:'Enter', keyCode:13, isComposing:true});
  elInput.fire('compositionend', {});
  keydown({key:'Enter', code:'Enter', keyCode:13});     /* 같은 확정 Enter 의 두 번째 신호 */
  flushTimers();
  ok('조합 확정 Enter 중복 신호: 전송 1회', sendCalls.length === 1 && lastSend() === '반가', JSON.stringify(sendCalls));

  /* ---------- 11. compositionend 직후 60ms 안의 Enter ---------- */
  resetKeys();
  elInput.value = '고마워';
  elInput.fire('compositionstart', {});
  elInput.fire('compositionend', {});          /* 조합 끝 · endedAt = now */
  ok('조합 직후 상태', ime.composing === false && ime.endedAt === clock, ime.endedAt + '/' + clock);
  keydown({key:'Enter', code:'Enter', keyCode:13, isComposing:false});   /* 60ms 안 */
  ok('조합 직후 Enter: 바로 전송 1회', sendCalls.length === 1 && lastSend() === '고마워', JSON.stringify(sendCalls));
  ok('조합 직후 Enter: 줄바꿈 안 남음', elInput.value === '', JSON.stringify(elInput.value));
  /* 60ms 안에 한 번 더 눌러도 또 나가면 안 된다. */
  clock += 30;
  elInput.value = '고마워';
  keydown({key:'Enter', code:'Enter', keyCode:13, isComposing:false});
  ok('조합 직후 연속 Enter: 중복 전송 없음', sendCalls.length === 1, JSON.stringify(sendCalls));
  ok('조합 직후 연속 Enter: 줄바꿈도 없음', elInput.value.indexOf('\n') === -1, JSON.stringify(elInput.value));

  /* ---------- 12. 브라우저가 줄바꿈을 넣었거나 전송이 실패해도 끝 \n 은 남기지 않는다 ---------- */
  resetKeys();
  sendMode = 'fail';
  elInput.value = '잘자';
  ime.composing = true;
  keydown({key:'Process', code:'Enter', keyCode:229, isComposing:true});
  elInput.value += '\n';                        /* 그래도 넣는 브라우저 */
  elInput.fire('compositionend', {});
  flushTimers();
  ok('전송 실패해도 보낸 내용은 깨끗함', sendCalls.length === 1 && lastSend() === '잘자', JSON.stringify(sendCalls));
  ok('전송 실패해도 끝 줄바꿈은 정리', elInput.value === '잘자', JSON.stringify(elInput.value));

  /* ---------- 13. 회귀: 폰·Shift+Enter 는 그대로 줄바꿈 ---------- */
  resetKeys();
  viewport = 'phone';
  elInput.value = '안녕';
  keydown({key:'Enter', code:'Enter', keyCode:13});
  ok('폰 Enter: 전송 안 하고 줄바꿈', sendCalls.length === 0 && elInput.value === '안녕\n', JSON.stringify(elInput.value));

  resetKeys();
  elInput.value = '안녕';
  keydown({key:'Enter', code:'Enter', keyCode:13, shiftKey:true});
  ok('PC Shift+Enter: 줄바꿈', sendCalls.length === 0 && elInput.value === '안녕\n', JSON.stringify(elInput.value));

  resetKeys();
  elInput.value = '안녕';
  keydown({key:'Enter', code:'Enter', keyCode:13});
  ok('PC Enter: 전송', sendCalls.length === 1 && lastSend() === '안녕' && elInput.value === '', JSON.stringify(sendCalls));

  Date.now = realNow;
  globalThis.__out = results;
})().catch(function(e){ globalThis.__out = [{name:'EXCEPTION', ok:false, extra:String((e && e.stack) || e)}]; });
"""

SRC = (PRELUDE + "\n" + extract("message-merge") + "\n" + extract("appendMessages")
       + "\n" + extract("loadMessages") + "\n" + extract("input-keys") + "\n" + TESTS)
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
