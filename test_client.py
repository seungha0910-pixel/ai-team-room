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
  - 첨부: 여러 파일을 한 번에 붙이면 고른 순서대로 모두 쌓이고(최대 10개),
    사진 >650KB 는 자동 축소, 문서 >700KB 는 그 파일만 건너뛰고 안내한다
  - 첨부: 칩마다 × 로 하나씩 뺄 수 있고, 다 빼면 미리보기 바가 닫힌다
  - 전송: 첨부가 여러 개면 첫 글에 본문·답글·첫 첨부, 나머지는 빈 본문 글 하나씩
    차례로 POST 된다(요청마다 새 client_msg_id, 중간에 실패하면 거기서 멈춤)
  - 전송: 첨부 1개·본문만 보내기는 예전처럼 요청 1건이다
  - 첨부: 문서는 700KB 이하만, 넘으면 안내 문구가 뜨고 그 파일은 건너뛴다
  - 첨부: 650KB 를 넘는 사진은 1920→1440→1080→900px · 품질 0.85→0.45 로
    줄여 650KB 이하가 되는 첫 결과를 쓰고, 끝까지 넘으면 안내 문구를 띄운다
  - 첨부: 이름 없는 붙여넣기 캡처는 capture-YYYYMMDD-HHMMSS.png/.jpg 로 이름 붙는다
  - 드래그: 파일을 끌면 안내 오버레이가 뜨고, 자식 요소를 지나도 깜빡이지 않으며,
    놓으면 여러 개도 전부 첨부되고 글자 드래그에는 반응하지 않는다
  - 붙여넣기: 클립보드의 파일을 모두 첨부만 하고, 글자만 있으면 입력창에 그대로 둔다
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
var state = {room:'general', messages:[], lastId:0, loading:false, reads:{}, markedId:0, timer:null, key:'k', attachments:[]};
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
var statusCalls = [];
function setStatus(ok, msg){ statusCalls.push({ok:ok, msg:msg}); }
function openGate(){}
var toastCalls = [];
function toast(msg){ toastCalls.push(String(msg)); }
function syncSendState(){}
function ids(){ return state.messages.map(function(m){ return m.id; }).join(','); }
function esc(s){
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
/* sendBurst 가 요청마다 새로 붙이는 값. 테스트에서는 1씩 올려 구분만 되면 된다. */
var clientMsgSeq = 0;
function newClientMsgId(){ clientMsgSeq++; return 'c' + clientMsgSeq; }
/* 프라미스 사슬(첨부 준비·순차 전송)이 끝날 때까지 마이크로태스크를 흘려 준다. */
function flushMicro(n){
  var p = Promise.resolve();
  for (var i = 0; i < (n || 60); i++) p = p.then(function(){});
  return p;
}

/* ---- 첨부 테스트용 가짜 화면·브라우저 ---- */
var fakeEls = {};
function $(id){
  if (!fakeEls[id]) fakeEls[id] = {
    id:id, textContent:'', hidden:true, value:'', files:null, innerHTML:'', handlers:{},
    addEventListener: function(type, fn){ (this.handlers[type] = this.handlers[type] || []).push(fn); },
    fire: function(type, ev){ (this.handlers[type] || []).forEach(function(fn){ fn(ev || {}); }); }
  };
  return fakeEls[id];
}
var elAttachBar = $('attachBar'), elFileInput = $('fileInput'), elAttachList = $('attachList'),
    elGate = {hidden:true};
function FakeFileReader(){ this.result = ''; }
FakeFileReader.prototype.readAsDataURL = function(blob){
  var b64 = (blob && blob.__b64) ? blob.__b64 : 'QUJD';
  this.result = 'data:' + ((blob && blob.type) || 'application/octet-stream') + ';base64,' + b64;
  if (this.onload) this.onload();
};
globalThis.FileReader = FakeFileReader;

/* 가짜 이미지: blob URL 에 적어 둔 `WxH` 를 원본 크기로 쓴다. */
var URL = {
  createObjectURL: function(f){
    var w = (f && typeof f.w === 'number') ? f.w : 1200;
    var h = (f && typeof f.h === 'number') ? f.h : 1200;
    return 'blob:' + w + 'x' + h;
  },
  revokeObjectURL: function(){}
};
function FakeImage(){ this.width = 0; this.height = 0; this.naturalWidth = 0; this.naturalHeight = 0; }
Object.defineProperty(FakeImage.prototype, 'src', {
  set: function(v){
    var m = /(\d+)x(\d+)/.exec(String(v));
    this.naturalWidth = this.width = m ? parseInt(m[1], 10) : 1200;
    this.naturalHeight = this.height = m ? parseInt(m[2], 10) : 1200;
    if (this.onload) this.onload();
  },
  get: function(){ return ''; }
});
globalThis.Image = FakeImage;

/* 가짜 canvas: 픽셀 수 × 품질 × canvasBytesPerPx 를 JPEG 바이트로 친다. */
var canvasLog = [];
var canvasBytesPerPx = 0.4;
function FakeCanvas(){ this.width = 0; this.height = 0; }
FakeCanvas.prototype.getContext = function(){ return {drawImage: function(){}}; };
FakeCanvas.prototype.toBlob = function(cb, mime, q){
  canvasLog.push({w:this.width, h:this.height, q:q, mime:mime});
  var size = Math.round(this.width * this.height * (q || 0.8) * canvasBytesPerPx);
  cb({size:size, type:mime || 'image/jpeg', __b64:'QUJD'});
};
var docHandlers = {};
var document = {
  hidden: false,
  createElement: function(tag){
    if (String(tag).toLowerCase() === 'canvas') return new FakeCanvas();
    return {style:{}};
  },
  addEventListener: function(type, fn){ (docHandlers[type] = docHandlers[type] || []).push(fn); }
};
function fireDoc(type, ev){ (docHandlers[type] || []).forEach(function(fn){ fn(ev); }); }
function makeFile(name, type, size, w, h){
  return {name:name, type:type, size:size, w:w, h:h};
}
function textDragEvent(type, target){
  var dt = {types:['text/plain'], files:[], items:[{kind:'string', type:'text/plain'}]};
  return {dataTransfer:dt, clipboardData:dt, target:target || null,
          defaultPrevented:false, preventDefault:function(){ this.defaultPrevented = true; }};
}
function fileDragEvent(files, target){
  files = files || [];
  var items = files.map(function(f){ return {kind:'file', type:f.type, getAsFile:function(){ return f; }}; });
  var dt = {types:['Files'], files:files, items:items};
  return {dataTransfer:dt, clipboardData:dt, target:target || null,
          defaultPrevented:false, preventDefault:function(){ this.defaultPrevented = true; }};
}
function resetAttach(){
  state.attachments = [];
  state.key = 'k';
  elGate.hidden = true;
  dragDepth = 0;
  showDropZone(false);
  $('attachList').innerHTML = '';
  elAttachBar.hidden = true;
  elFileInput.value = '';
  elFileInput.files = null;
  statusCalls.length = 0;
  toastCalls.length = 0;
  canvasLog.length = 0;
  canvasBytesPerPx = 0.4;
}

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

  /* ---------- 14. 첨부: 파일 선택 경로 ---------- */
  resetAttach();
  await attachFiles([makeFile('보고서.hwp', 'application/x-hwp', 500 * 1024)]);
  ok('첨부: 문서는 이름 그대로', state.attachments.length === 1 && state.attachments[0].filename === '보고서.hwp',
     state.attachments[0] && state.attachments[0].filename);
  ok('첨부: mime 유지', state.attachments[0].mime_type === 'application/x-hwp', state.attachments[0].mime_type);
  ok('첨부: 미리보기 칩', elAttachBar.hidden === false && $('attachList').innerHTML.indexOf('보고서.hwp') !== -1,
     $('attachList').innerHTML);
  ok('첨부: 용량 표시', $('attachList').innerHTML.indexOf('(500KB)') !== -1, $('attachList').innerHTML);
  ok('첨부: 작은 문서는 압축 시도 없음', canvasLog.length === 0, canvasLog.length);

  resetAttach();
  await attachFiles([makeFile('큰자료.pdf', 'application/pdf', 800 * 1024)]);
  ok('첨부: 700KB 넘는 문서는 거절', state.attachments.length === 0 && elAttachBar.hidden === true);
  ok('첨부: 문서 안내 문구', statusCalls.length === 1
     && statusCalls[0].msg === '문서는 700KB 이하만 올릴 수 있어요 (큰 파일은 피클 톡이나 드라이브 링크로)',
     JSON.stringify(statusCalls));
  ok('첨부: 건너뛴 파일 따로 안내', toastCalls.length === 1 && toastCalls[0].indexOf('건너뛰었') !== -1,
     JSON.stringify(toastCalls));

  resetAttach();
  await attachFiles([makeFile('큰사진.gif', 'image/gif', 800 * 1024, 800, 600)]);
  ok('첨부: GIF 는 압축하지 않음', canvasLog.length === 0, canvasLog.length);
  ok('첨부: 큰 GIF 도 안내 문구', state.attachments.length === 0 && statusCalls.length === 1);

  /* 붙여넣은 캡처는 이름이 image.png 거나 없다 */
  resetAttach();
  await attachFiles([makeFile('image.png', 'image/png', 300 * 1024)]);
  ok('첨부: image.png → capture 날짜 이름',
     state.attachments.length === 1 && /^capture-\d{8}-\d{6}\.png$/.test(state.attachments[0].filename),
     state.attachments[0] && state.attachments[0].filename);
  resetAttach();
  await attachFiles([makeFile('', 'image/png', 120 * 1024)]);
  ok('첨부: 이름 없으면 capture',
     state.attachments.length === 1 && /^capture-\d{8}-\d{6}\.png$/.test(state.attachments[0].filename),
     state.attachments[0] && state.attachments[0].filename);
  resetAttach();
  await attachFiles([makeFile('', 'text/plain', 300)]);
  ok('첨부: 이름 없는 일반 파일도 이름 붙음',
     state.attachments.length === 1 && /^file-\d{8}-\d{6}$/.test(state.attachments[0].filename),
     state.attachments[0] && state.attachments[0].filename);

  /* ---------- 15. 큰 사진 자동 압축 ---------- */
  ok('압축: 1920·1440·1080·900 긴 변',
     fitBox(4032, 3024, 1920).w === 1920 && fitBox(4032, 3024, 1920).h === 1440
     && fitBox(3024, 4032, 1440).w === 1080 && fitBox(3024, 4032, 1440).h === 1440
     && fitBox(800, 600, 1920).w === 800 && fitBox(800, 600, 1920).h === 600,
     JSON.stringify([fitBox(4032,3024,1920), fitBox(3024,4032,1440), fitBox(800,600,1920)]));

  resetAttach();
  await attachFiles([makeFile('IMG_1234.jpg', 'image/jpeg', 5 * 1024 * 1024, 4032, 3024)]);
  ok('압축: 650KB 넘는 사진은 바로 거절하지 않음', state.attachments.length === 1,
     state.attachments[0] && state.attachments[0].filename);
  ok('압축: 1920→1440px 로 내려가며 3단계', canvasLog.length === 3, JSON.stringify(canvasLog));
  ok('압축: 첫 단계는 1920px·0.85', !!canvasLog[0]
     && canvasLog[0].w === 1920 && canvasLog[0].h === 1440 && canvasLog[0].q === 0.85, JSON.stringify(canvasLog[0]));
  ok('압축: 마지막은 1440px·0.7', canvasLog[2] && canvasLog[2].w === 1440 && canvasLog[2].h === 1080 && canvasLog[2].q === 0.7,
     JSON.stringify(canvasLog[2]));
  ok('압축: 결과는 650KB 이하', $('attachList').innerHTML.indexOf('(425KB)') !== -1, $('attachList').innerHTML);
  ok('압축: 이름은 .jpg 유지', state.attachments[0].filename === 'IMG_1234.jpg', state.attachments[0].filename);
  ok('압축: mime 은 image/jpeg', state.attachments[0].mime_type === 'image/jpeg', state.attachments[0].mime_type);
  ok('압축: 줄였다고 알려 줌', toastCalls.length === 1 && toastCalls[0].indexOf('줄여서') !== -1, JSON.stringify(toastCalls));

  /* 붙여넣은 큰 캡처도 capture-날짜.jpg 로 */
  resetAttach();
  await attachFiles([makeFile('', 'image/png', 3 * 1024 * 1024, 4032, 3024)]);
  ok('압축: 캡처 이름은 capture-날짜.jpg',
     state.attachments.length === 1 && /^capture-\d{8}-\d{6}\.jpg$/.test(state.attachments[0].filename),
     state.attachments[0] && state.attachments[0].filename);

  /* 1920px·0.85 로 이미 충분히 작으면 한 번에 끝난다 */
  resetAttach();
  canvasBytesPerPx = 0.1;
  await attachFiles([makeFile('photo.jpg', 'image/jpeg', 2 * 1024 * 1024, 4032, 3024)]);
  ok('압축: 한 번에 650KB 아래면 1단계', canvasLog.length === 1 && state.attachments[0].filename === 'photo.jpg', canvasLog.length);

  /* 끝까지 줄여도 700KB 를 넘으면 안내 */
  resetAttach();
  canvasBytesPerPx = 3;
  await attachFiles([makeFile('거대사진.jpg', 'image/jpeg', 9 * 1024 * 1024, 4032, 3024)]);
  ok('압축 실패: 6단계 모두 시도', canvasLog.length === 6, canvasLog.length);
  ok('압축 실패: 첨부 비우고 문서 안내', state.attachments.length === 0 && elAttachBar.hidden === true
     && statusCalls.length === 1 && statusCalls[0].msg.indexOf('문서는 700KB 이하만 올릴 수 있어요') === 0,
     JSON.stringify(statusCalls));

  /* 크기를 알 수 없는 이미지(SVG)는 캔버스로 그리지 않고 원본 그대로 */
  resetAttach();
  await attachFiles([makeFile('도표.svg', 'image/svg+xml', 680 * 1024, 0, 0)]);
  ok('압축: 크기 모르는 SVG 는 원본 유지', canvasLog.length === 0 && state.attachments.length === 1
     && state.attachments[0].filename === '도표.svg', state.attachments[0] && state.attachments[0].filename);

  /* ---------- 16. 여러 파일 한 번에 붙이기 ---------- */
  resetAttach();
  var many = await attachFiles([
    makeFile('a.txt', 'text/plain', 100 * 1024),
    makeFile('b.jpg', 'image/jpeg', 300 * 1024),
    makeFile('c.pdf', 'application/pdf', 400 * 1024)
  ]);
  ok('다중: 3개 모두 첨부', state.attachments.length === 3 && many.length === 3, state.attachments.length);
  ok('다중: 고른 순서 그대로',
     state.attachments.map(function(f){ return f.filename; }).join(',') === 'a.txt,b.jpg,c.pdf',
     state.attachments.map(function(f){ return f.filename; }).join(','));
  ok('다중: 칩 3개', ($('attachList').innerHTML.match(/class="att-chip"/g) || []).length === 3, $('attachList').innerHTML);
  ok('다중: 칩마다 × 버튼', ($('attachList').innerHTML.match(/data-att-remove="/g) || []).length === 3, $('attachList').innerHTML);
  ok('다중: 칩마다 이름·크기', $('attachList').innerHTML.indexOf('a.txt') !== -1
     && $('attachList').innerHTML.indexOf('(100KB)') !== -1
     && $('attachList').innerHTML.indexOf('(300KB)') !== -1, $('attachList').innerHTML);

  /* 섞여 있어도 못 올리는 것만 건너뛴다 */
  resetAttach();
  await attachFiles([
    makeFile('ok.txt', 'text/plain', 2 * 1024),
    makeFile('big.pdf', 'application/pdf', 900 * 1024),
    makeFile('ok2.txt', 'text/plain', 3 * 1024)
  ]);
  ok('다중: 큰 문서만 건너뛰고 나머지는 첨부',
     state.attachments.length === 2
     && state.attachments.map(function(f){ return f.filename; }).join(',') === 'ok.txt,ok2.txt',
     state.attachments.map(function(f){ return f.filename; }).join(','));
  ok('다중: 건너뛴 사실 안내', toastCalls.length === 1 && toastCalls[0].indexOf('건너뛰었') !== -1, JSON.stringify(toastCalls));
  ok('다중: 건너뛰어도 상태 문구', statusCalls.length === 1 && statusCalls[0].ok === false, JSON.stringify(statusCalls));

  /* 한 번에 쌓을 수 있는 상한(10개) */
  resetAttach();
  var twelve = [];
  for (var fi = 0; fi < 12; fi++) twelve.push(makeFile('f' + fi + '.txt', 'text/plain', 100));
  await attachFiles(twelve);
  ok('다중: 최대 10개까지만', state.attachments.length === 10, state.attachments.length);
  ok('다중: 넘친 개수 안내', toastCalls.join('|').indexOf('10개까지') !== -1, toastCalls.join('|'));
  resetAttach();
  await attachFiles([makeFile('하나더.txt', 'text/plain', 100), makeFile('둘더.txt', 'text/plain', 100)]);
  ok('다중: 여러 번 나눠 붙이면 그대로 쌓임', state.attachments.length === 2, state.attachments.length);

  /* ---------- 17. 첨부 하나씩 빼기 ---------- */
  resetAttach();
  await attachFiles([makeFile('a.txt', 'text/plain', 100), makeFile('b.txt', 'text/plain', 200), makeFile('c.txt', 'text/plain', 300)]);
  removeAttachmentAt(1);
  ok('삭제: 가운데 것만 빠짐',
     state.attachments.map(function(f){ return f.filename; }).join(',') === 'a.txt,c.txt',
     state.attachments.map(function(f){ return f.filename; }).join(','));
  ok('삭제: 칩도 2개', ($('attachList').innerHTML.match(/class="att-chip"/g) || []).length === 2, $('attachList').innerHTML);
  /* 칩의 × 클릭 → 그 자리만 빠진다 */
  elAttachList.fire('click', {target:{closest:function(){ return {getAttribute:function(){ return '0'; }}; }}});
  ok('삭제: 칩 × 로도 빠짐', state.attachments.length === 1 && state.attachments[0].filename === 'c.txt',
     state.attachments.map(function(f){ return f.filename; }).join(','));
  removeAttachmentAt(0);
  ok('삭제: 다 빼면 바 닫힘', state.attachments.length === 0 && elAttachBar.hidden === true);
  removeAttachmentAt(5);
  ok('삭제: 없는 자리는 조용히 무시', state.attachments.length === 0);

  /* ---------- 18. 끌어다 놓기 ---------- */
  resetAttach();
  var dent = fileDragEvent([makeFile('메모.txt', 'text/plain', 1024)]);
  fireDoc('dragenter', dent);
  ok('드래그: 파일이면 기본동작 막고 안내 띄움', dent.defaultPrevented === true && $('dropZone').hidden === false);
  fireDoc('dragenter', fileDragEvent([makeFile('메모.txt', 'text/plain', 1024)]));
  ok('드래그: 자식으로 들어가도 안내 유지', dragDepth === 2 && $('dropZone').hidden === false, dragDepth);
  fireDoc('dragover', fileDragEvent([makeFile('메모.txt', 'text/plain', 1024)]));
  ok('드래그: dragover 는 깊이를 안 늘림', dragDepth === 2, dragDepth);
  fireDoc('dragleave', {});
  ok('드래그: 한 번 나가도 안 깜빡임', $('dropZone').hidden === false && dragDepth === 1, dragDepth);
  fireDoc('dragleave', {});
  ok('드래그: 다 나가면 안내 사라짐', $('dropZone').hidden === true && dragDepth === 0, dragDepth);

  resetAttach();
  fireDoc('dragenter', fileDragEvent([makeFile('사진.png', 'image/png', 200 * 1024)]));
  var dropEv = fileDragEvent([makeFile('사진.png', 'image/png', 200 * 1024)]);
  fireDoc('drop', dropEv);
  await flushMicro();
  ok('드롭: 기본동작 막고 첨부', dropEv.defaultPrevented === true && state.attachments.length === 1
     && state.attachments[0].filename === '사진.png', state.attachments[0] && state.attachments[0].filename);
  ok('드롭: 안내 닫힘', $('dropZone').hidden === true && dragDepth === 0);

  /* 예전엔 첫 개만 붙었는데, 이제 고른 것 전부 붙는다 */
  resetAttach();
  var dropThree = fileDragEvent([
    makeFile('하나.txt', 'text/plain', 1024),
    makeFile('둘.md', 'text/markdown', 2048),
    makeFile('셋.csv', 'text/csv', 3072)
  ]);
  fireDoc('drop', dropThree);
  await flushMicro();
  ok('드롭: 여러 개 모두 첨부', dropThree.defaultPrevented === true && state.attachments.length === 3,
     state.attachments.map(function(f){ return f.filename; }).join(','));
  ok('드롭: 순서 유지', state.attachments.map(function(f){ return f.filename; }).join(',') === '하나.txt,둘.md,셋.csv');

  resetAttach();
  var textEv = textDragEvent('dragenter');
  fireDoc('dragenter', textEv);
  fireDoc('drop', textDragEvent('drop'));
  await flushMicro();
  ok('글자 드래그: 안내도 첨부도 없음', textEv.defaultPrevented === false && $('dropZone').hidden === true && state.attachments.length === 0);

  /* 게이트가 닫혀 있으면(비밀번호 화면) 첨부하지 않는다 */
  resetAttach();
  state.key = '';
  var gateDrag = fileDragEvent([makeFile('a.txt', 'text/plain', 10)]);
  fireDoc('dragenter', gateDrag);
  ok('게이트 닫힘: 안내 안 띄움', gateDrag.defaultPrevented === false && $('dropZone').hidden === true);
  fireDoc('drop', fileDragEvent([makeFile('a.txt', 'text/plain', 10)]));
  await flushMicro();
  ok('게이트 닫힘: 첨부 안 함', state.attachments.length === 0);

  /* ---------- 19. Ctrl+V 붙여넣기 ---------- */
  resetAttach();
  var pev = fileDragEvent([makeFile('', 'image/png', 300 * 1024)], elInput);
  fireDoc('paste', pev);
  await flushMicro();
  ok('붙여넣기: 파일이면 막고 첨부', pev.defaultPrevented === true && state.attachments.length === 1
     && /^capture-\d{8}-\d{6}\.png$/.test(state.attachments[0].filename), state.attachments[0] && state.attachments[0].filename);
  ok('붙여넣기: 미리보기 바 열림', elAttachBar.hidden === false);

  resetAttach();
  var pasteTwo = fileDragEvent([makeFile('', 'image/png', 300 * 1024), makeFile('메모.txt', 'text/plain', 100)], elInput);
  fireDoc('paste', pasteTwo);
  await flushMicro();
  ok('붙여넣기: 여러 개도 전부 첨부', pasteTwo.defaultPrevented === true && state.attachments.length === 2,
     state.attachments.map(function(f){ return f.filename; }).join(','));

  resetAttach();
  var ptext = textDragEvent('paste', elInput);
  fireDoc('paste', ptext);
  await flushMicro();
  ok('붙여넣기: 글자만이면 그대로 입력창으로', ptext.defaultPrevented === false && state.attachments.length === 0);

  resetAttach();
  var pother = fileDragEvent([makeFile('', 'image/png', 300 * 1024)], {tagName:'INPUT'});
  fireDoc('paste', pother);
  await flushMicro();
  ok('붙여넣기: 다른 입력칸은 건드리지 않음', pother.defaultPrevented === false && state.attachments.length === 0);

  resetAttach();
  state.key = '';
  var pgate = fileDragEvent([makeFile('', 'image/png', 300 * 1024)], elInput);
  fireDoc('paste', pgate);
  await flushMicro();
  ok('붙여넣기: 게이트 닫힘에서는 무시', pgate.defaultPrevented === false && state.attachments.length === 0);

  /* ---------- 20. 순차 전송(sendBurst) ---------- */
  var f1 = {filename:'a.png', mime_type:'image/png', data_base64:'QQ==', size:1000};
  var f2 = {filename:'b.pdf', mime_type:'application/pdf', data_base64:'Qg==', size:2000};
  var f3 = {filename:'c.txt', mime_type:'text/plain', data_base64:'Qw==', size:3000};

  reset();
  var seenIdx = [], seenIds = [], seenIds2 = [];
  var burst = sendBurst({slug:'general', sender:'승하', content:'자료 3개', replyTo:42, attachments:[f1, f2, f3],
    onSent: function(i, m, body){ seenIdx.push(i); seenIds.push(body.client_msg_id); seenIds2.push(m && m.id); }});
  await flushMicro();
  ok('순차: 첫 요청만 먼저 나감', apiCalls.length === 1, apiCalls.length);
  var rq1 = apiCalls.shift();
  var b1 = JSON.parse(rq1.opts.body);
  ok('순차: 첫 글 본문', b1.content === '자료 3개', JSON.stringify(b1));
  ok('순차: 첫 글 답글 유지', b1.reply_to_id === 42, JSON.stringify(b1));
  ok('순차: 첫 글 첫 첨부', !!b1.attachment && b1.attachment.filename === 'a.png', JSON.stringify(b1));
  rq1.resolve({message:{id:101}});
  await flushMicro();
  ok('순차: 앞 글이 끝나야 다음 요청', apiCalls.length === 1, apiCalls.length);
  var rq2 = apiCalls.shift();
  var b2 = JSON.parse(rq2.opts.body);
  ok('순차: 두 번째는 빈 본문 + 다음 첨부', b2.content === '' && !!b2.attachment && b2.attachment.filename === 'b.pdf',
     JSON.stringify(b2));
  ok('순차: 두 번째엔 답글이 안 붙음', !('reply_to_id' in b2), JSON.stringify(b2));
  rq2.resolve({message:{id:102}});
  await flushMicro();
  var rq3 = apiCalls.shift();
  var b3 = JSON.parse(rq3.opts.body);
  ok('순차: 세 번째도 빈 본문 + 첨부', b3.content === '' && b3.attachment.filename === 'c.txt', JSON.stringify(b3));
  rq3.resolve({message:{id:103}});
  var burstRes = await burst;
  ok('순차: 모두 성공 보고', burstRes.sent === 3 && burstRes.failedAt === -1, JSON.stringify(burstRes));
  ok('순차: 보낸 순서대로 알림', seenIdx.join(',') === '0,1,2' && seenIds2.join(',') === '101,102,103',
     seenIdx.join(',') + ' / ' + seenIds2.join(','));
  ok('순차: 요청마다 다른 client_msg_id', seenIds.length === 3
     && seenIds[0] !== seenIds[1] && seenIds[1] !== seenIds[2], seenIds.join(','));

  /* 첨부 1개는 예전과 똑같이 요청 1건 */
  reset();
  var one = sendBurst({slug:'general', sender:'승하', content:'한 장', attachments:[f1]});
  await flushMicro();
  ok('한 개: 요청 1건', apiCalls.length === 1, apiCalls.length);
  var oneReq = apiCalls.shift();
  var oneBody = JSON.parse(oneReq.opts.body);
  ok('한 개: 본문·첨부 한 건에', oneBody.content === '한 장' && oneBody.attachment.filename === 'a.png', JSON.stringify(oneBody));
  oneReq.resolve({message:{id:201}});
  var oneRes = await one;
  ok('한 개: 성공 1건', oneRes.sent === 1 && oneRes.failedAt === -1, JSON.stringify(oneRes));

  /* 첨부 없이 본문만도 그대로 1건 */
  reset();
  var plain = sendBurst({slug:'general', sender:'승하', content:'안녕'});
  await flushMicro();
  var plainReq = apiCalls.shift();
  var plainBody = JSON.parse(plainReq.opts.body);
  ok('본문만: 첨부 필드 없음', plainBody.content === '안녕' && !('attachment' in plainBody), JSON.stringify(plainBody));
  plainReq.resolve({message:{id:301}});
  await plain;

  /* 중간에 실패하면 거기서 멈추고, 남은 것은 다시 보낼 수 있게 알린다 */
  reset();
  var sentIdx = [];
  var partial = sendBurst({slug:'general', sender:'승하', content:'두 개', attachments:[f1, f2],
    onSent: function(i){ sentIdx.push(i); }});
  await flushMicro();
  apiCalls.shift().resolve({message:{id:401}});
  await flushMicro();
  var secondReq = apiCalls.shift();
  secondReq.reject(new Error('boom'));
  var partialRes = await partial;
  ok('실패: 두 번째에서 멈춤', partialRes.sent === 1 && partialRes.failedAt === 1
     && partialRes.error && partialRes.error.message === 'boom',
     JSON.stringify({sent:partialRes.sent, failedAt:partialRes.failedAt, err:String(partialRes.error && partialRes.error.message)}));
  ok('실패: 세 번째는 안 나감', apiCalls.length === 0 && sentIdx.join(',') === '0', apiCalls.length);

  Date.now = realNow;
  globalThis.__out = results;
})().catch(function(e){ globalThis.__out = [{name:'EXCEPTION', ok:false, extra:String((e && e.stack) || e)}]; });
"""

SRC = (PRELUDE + "\n" + extract("message-merge") + "\n" + extract("appendMessages")
       + "\n" + extract("loadMessages") + "\n" + extract("input-keys")
       + "\n" + extract("attach") + "\n" + extract("attach-inputs")
       + "\n" + extract("send-burst") + "\n" + TESTS)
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
