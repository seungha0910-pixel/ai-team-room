/* AI 팀 회의실 — 서비스 워커
   ------------------------------------------------------------------
   - 설치 조건(manifest + 서비스 워커)만 채우던 최소 워커에
     웹 푸시 알림(push)과 알림 클릭(notificationclick)을 더했습니다.
   - 페이지·API 응답은 여전히 캐시하지 않습니다. 항상 네트워크로
     통과시켜서 회의실 메시지가 예전 값으로 보이지 않게 합니다.
   - /api/* 와 /mcp 는 어떤 경우에도 건드리지 않습니다.
   ------------------------------------------------------------------ */

/* 캐시는 쓰지 않지만, 워커 내용이 바뀌면 이 값을 올려 새 워커가 바로 설치되게 합니다. */
var CACHE_NAME = 'ai-team-room-v2';
var ICON = '/avatars/pickle.png';

/* 홈화면 앱 배지(iOS 16.4+/Android Chrome). 없거나 막히면 조용히 넘어갑니다. */
function setBadge(count) {
  try {
    var nav = self.navigator || {};
    if (count > 0 && typeof nav.setAppBadge === 'function') return nav.setAppBadge(count);
    if (count <= 0 && typeof nav.clearAppBadge === 'function') return nav.clearAppBadge();
    if (count <= 0 && typeof nav.setAppBadge === 'function') return nav.setAppBadge(0);
  } catch (e) {
    /* 배지 실패는 알림 자체를 막지 않습니다 */
  }
  return Promise.resolve();
}

self.addEventListener('install', function () {
  // 새 워커를 기다리지 않고 바로 활성화합니다.
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  // 열려 있는 탭을 바로 새 워커에 붙입니다.
  event.waitUntil(self.clients.claim().then(function () {
    // 캐시를 쓰지 않으므로 이전 버전 이름의 캐시만 정리합니다.
    if (!self.caches) return null;
    return self.caches.keys().then(function (keys) {
      return Promise.all(keys.filter(function (k) { return k !== CACHE_NAME; }).map(function (k) { return self.caches.delete(k); }));
    });
  }).catch(function () {}));
});

self.addEventListener('fetch', function (event) {
  // 아무것도 respondWith 하지 않으면 그대로 네트워크로 나갑니다(패스스루).
  return;
});

/* ---------- 푸시 도착 ---------- */
self.addEventListener('push', function (event) {
  var data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    try {
      data = { body: event.data ? event.data.text() : '' };
    } catch (e2) {
      data = {};
    }
  }
  var title = data.title || 'AI 팀 회의실';
  var room = data.room || '';
  var unread = Math.max(0, parseInt(data.unreadCount, 10) || 0);
  var options = {
    body: data.body || '새 메시지가 도착했습니다.',
    icon: ICON,
    badge: ICON,
    tag: 'room-' + room,
    renotify: true,
    data: { room: room, url: data.url || (room ? '/?room=' + encodeURIComponent(room) : '/') },
  };
  event.waitUntil(
    Promise.resolve()
      .then(function () { return self.registration.showNotification(title, options); })
      .then(function () { return setBadge(unread); })
      .catch(function () {})
  );
});

/* ---------- 알림 클릭 → 그 방으로 ---------- */
self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  var room = (event.notification.data && event.notification.data.room) || '';
  var url = (event.notification.data && event.notification.data.url) || (room ? '/?room=' + encodeURIComponent(room) : '/');
  event.waitUntil(
    (async function () {
      var list = [];
      try {
        list = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
      } catch (e) {
        list = [];
      }
      for (var i = 0; i < list.length; i++) {
        var client = list[i];
        try {
          if ('focus' in client) await client.focus();
          // 열려 있는 화면이 있으면 새로 고치지 않고 그 방으로 옮깁니다.
          if (room && client.postMessage) client.postMessage({ type: 'open-room', room: room });
          else if (client.navigate) await client.navigate(url);
          return;
        } catch (e) {
          /* 다음 창을 시도합니다 */
        }
      }
      if (self.clients.openWindow) return self.clients.openWindow(url);
      return null;
    })().catch(function () {})
  );
});
