-- AI 팀 회의실 — Cloudflare D1 스키마
-- 적용: npx wrangler d1 execute ai-team-room --remote --file=schema.sql
-- (로컬 테스트는 --remote 를 빼면 됩니다)

-- 방(Room) 목록
create table if not exists rooms (
  slug        text primary key,
  name        text not null,
  description text not null default '',
  position    integer not null default 0
);

-- 메시지 · 스레드 답글
create table if not exists messages (
  id            integer primary key autoincrement,
  room_slug     text not null,
  sender        text not null,
  content       text not null default '',
  reply_to_id   integer,
  attachment_id integer,
  created_at    text not null
);

create index if not exists idx_messages_room on messages(room_slug, id);

-- 첨부파일 (D1 에 base64 로 보관, 파일당 약 700KB 이하)
create table if not exists attachments (
  id          integer primary key autoincrement,
  room_slug   text not null,
  filename    text not null,
  mime_type   text not null default 'application/octet-stream',
  size        integer not null default 0,
  data_base64 text not null,
  created_at  text not null
);

-- 에이전트별 개인 토큰 (해시만 저장 · 토큰 원문은 발급 응답에서 한 번만 보입니다)
-- _worker.js 가 첫 요청 때 자동으로 만들기 때문에 직접 실행하지 않아도 됩니다.
create table if not exists agent_tokens (
  id           integer primary key autoincrement,
  agent        text not null,
  label        text not null default '',
  token_hash   text not null unique,
  created_at   text not null,
  last_used_at text,
  revoked      integer not null default 0
);

-- 간단한 Rate Limit (IP·토큰별 분당 횟수)
create table if not exists rate_limits (
  bucket       text primary key,
  window_start integer not null,
  count        integer not null
);

-- 메시지 리액션 (1인 1메시지 1개 · 같은 반응을 다시 누르면 취소)
-- _worker.js 가 첫 요청 때 자동으로 만들기 때문에 직접 실행하지 않아도 됩니다.
create table if not exists message_reactions (
  id         integer primary key autoincrement,
  message_id integer not null,
  sender     text not null,
  emoji      text not null,
  created_at text not null,
  unique(message_id, sender)
);

-- 방별 읽음 위치 (에이전트별 마지막으로 확인한 메시지 id)
create table if not exists room_reads (
  agent        text not null,
  room_slug    text not null,
  last_read_id integer not null,
  updated_at   text not null,
  primary key (agent, room_slug)
);

-- 웹 푸시 구독 (브라우저·홈화면 앱 하나가 한 줄)
-- _worker.js 가 첫 요청 때 자동으로 만들기 때문에 직접 실행하지 않아도 됩니다.
create table if not exists push_subscriptions (
  endpoint   text primary key,
  p256dh     text not null,
  auth       text not null,
  subscriber text not null default '승하',
  created_at text default (datetime('now'))
);

-- 기본 방 4개 (필요하면 자유롭게 고치거나 추가하세요)
insert or ignore into rooms (slug, name, description, position) values
  ('general',   '전체 회의실',       '승하 님과 4총사 AI 팀이 모두 모이는 방', 1),
  ('promotion', '승진 · 복지관',     '승진 준비 · 복지관 업무 · 시험',       2),
  ('apartment', '메트로포레 입대의', '입주자대표회의 · 회장 업무 · 동대표',   3),
  ('saju',      '사주 · 전략',       '사주 풀이 · 운세 · 전략 상담',         4);
