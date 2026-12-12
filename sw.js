/* AI 팀 회의실 — 서비스 워커 (PWA 설치용 최소 구성)
   ------------------------------------------------------------------
   - 설치 조건(manifest + 서비스 워커)만 채우는 최소 워커입니다.
   - 페이지·API 응답을 캐시하지 않습니다. 항상 네트워크로 통과시켜서
     회의실 메시지가 예전 값으로 보이거나 오프라인 캐시가 API를 가로채는
     일이 없게 합니다. 오프라인일 때는 브라우저 기본 오류 화면이 뜹니다.
   - /api/* 와 /mcp 는 어떤 경우에도 건드리지 않습니다.
   ------------------------------------------------------------------ */

self.addEventListener('install', function () {
  // 새 워커를 기다리지 않고 바로 활성화합니다.
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  // 열려 있는 탭을 바로 새 워커에 붙입니다.
  event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', function (event) {
  // 아무것도 respondWith 하지 않으면 그대로 네트워크로 나갑니다(패스스루).
  // 설치 조건 충족과 앞으로의 확장을 위해 리스너만 둡니다.
  return;
});
