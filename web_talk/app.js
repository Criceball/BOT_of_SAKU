(() => {
  const $ = id => document.getElementById(id);
  // 静かなエラーを見つけられるよう、画面のエラーをサーバーのログへ送る。
  // 個人情報は送らない。同じエラーはまとめ、1回の表示で最大5件まで。
  const reportedErrors = new Set();
  function reportClientError(message, source) {
    const msg = String(message || '').slice(0, 300);
    if (!msg || reportedErrors.has(msg) || reportedErrors.size >= 5) return;
    reportedErrors.add(msg);
    try {
      fetch('api/client-error', {
        method: 'POST', keepalive: true,
        headers: { 'Content-Type': 'application/json', 'X-Access-Key': ($('key') || {}).value || '' },
        body: JSON.stringify({ message: msg, source: String(source || '').slice(0, 80) }),
      }).catch(() => {});
    } catch (_) {}
  }
  window.addEventListener('error', e => reportClientError(e.message, 'window'));
  window.addEventListener('unhandledrejection', e => reportClientError(`rejection: ${e.reason}`, 'promise'));
  // 通信が止まったまま「反応しない」状態にならないよう、取得系にも上限を付ける
  function fetchTimeout(url, init = {}, ms = 10000) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), ms);
    return fetch(url, { ...init, signal: ctl.signal }).finally(() => clearTimeout(timer));
  }
  // β版でも見えるお知らせ（status は設定画面の中なのでβ版では見えない）
  let toastTimer = null;
  function showToast(text) {
    const el = $('chatToast');
    if (!el || !text) return;
    el.textContent = text;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 3500);
  }
  // Discordアクティビティ内かどうか（Discordが frame_id 等を付けて開く）。
  // アクティビティでは舞台（β版）として開き、小窓・全画面など意味のない操作は出さない。
  const activityParams = new URLSearchParams(location.search);
  const inActivity = activityParams.has('frame_id') || activityParams.has('instance_id');
  if (inActivity) document.documentElement.classList.add('activity');
  const pic = $('pic');
  const videoPool = new Map();   // 動画の URL → 動画の要素
  let cur = null;                // いま映っている動画
  function videoFor(url) {
    if (!videoPool.has(url)) {
      const v = document.createElement('video');
      v.className = 'vclip';
      v.playsInline = true;
      v.loop = true;
      v.muted = true;
      v.preload = 'auto';
      v.src = url;
      $('stage').insertBefore(v, $('placeholder'));
      videoPool.set(url, v);
      // 要素を溜め続けるとデコード済み映像でメモリを食い、全体が重くなる。
      // 使っていない古いものから外す（いま映っているものは残す）。
      while (videoPool.size > 4) {
        const oldest = [...videoPool.entries()].find(([, el]) => el !== cur && el !== v);
        if (!oldest) break;
        videoPool.delete(oldest[0]);
        oldest[1].pause();
        oldest[1].removeAttribute('src');
        oldest[1].load();
        oldest[1].remove();
      }
    } else {
      const v = videoPool.get(url);   // 最近使った順に並べ直す
      videoPool.delete(url);
      videoPool.set(url, v);
    }
    return videoPool.get(url);
  }
  const placeholder = $('placeholder');
  const stage = $('stage');
  const statusEl = $('status');
  const quotaEl = $('quota');
  const replyEl = $('player');
  const fillerEl = $('filler');
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;

  // 滅多に使わないライブラリ（JSZip＝パッケージ保存/読み込み、Danmaku＝Canvas合成PiP）は
  // 初期ロードせず、必要になったときに一度だけ読み込む
  const scriptLoads = new Map();
  function loadScript(src) {
    if (!scriptLoads.has(src)) {
      scriptLoads.set(src, new Promise((resolve, reject) => {
        const s = document.createElement('script');
        s.src = src;
        s.onload = () => resolve();
        s.onerror = () => { scriptLoads.delete(src); s.remove(); reject(new Error(`読み込めませんでした: ${src}`)); };
        document.head.appendChild(s);
      }));
    }
    return scriptLoads.get(src);
  }
  async function ensureJSZip() {
    if (!window.JSZip) await loadScript('vendor/jszip.min.js');
    return window.JSZip;
  }
  // 開く処理と競合しないよう、急がない先読みは画面が出て落ち着いてから行う
  function deferIdle(fn, timeout = 4000) {
    if (window.requestIdleCallback) requestIdleCallback(fn, { timeout });
    else setTimeout(fn, 1500);
  }
  async function ensureDanmakuLib() {
    if (!window.Danmaku) await loadScript('vendor/danmaku.canvas.min.js');
    return window.Danmaku;
  }

  let recognition = null;
  let listening = false;  // 話しかけを受け付けている
  let speaking = false;   // AIが返事をしている間は true（音声認識を止める）
  let busy = false;       // 返事を待っている
  let fillerUrl = null;   // 相づちの音声
  let talkUrl = null;     // 話している時の動画
  let moods = [];         // [{ kw, name, file?, blob?, url?, loading? }] 言葉ごとの動画。サーバーのパッケージ分は使うときまで中身を取らない
  let moodFetcher = null; // 遅延取得用：ファイル名 → 中身（Blob/ArrayBuffer）。applyPackage(lazy) で入る
  let imageEntry = null;  // 選んだ画像 { blob, name }（保存用）
  let talkEntry = null;   // 選んだ話している時の動画 { blob, name }（保存用）
  let talkImgUrl = null;  // 話している時の画像
  let talkImgEntry = null;// 話している時の画像 { blob, name }（保存用）
  let idleVids = [];      // 待機時の動画（複数）[{ blob, name, url }]。待機中はランダムに流す
  // 待機の動画は2本を重ね、次の動画を裏で読み込んでから表に出す（切り替えの黒いコマを出さない）
  const idleVideo = $('idleVideo');
  const idleVideo2 = $('idleVideo2');
  let idleFront = idleVideo, idleBack = idleVideo2, idleOn = false;
  // 待機動画はサーバーが1つに決めてフィードで配る（各自ランダムにしない）。名前が手元の
  // 一覧に無いとき（手元のファイル等）は、今まで通り各自で選ぶ
  let serverIdleName = null, serverIdleUntil = 0;
  function serverIdleVideo() {
    return serverIdleName ? idleVids.find(v => v.name === serverIdleName) || null : null;
  }
  const talkPic = $('talkPic');

  // ---- 選んだ画像・動画をブラウザに保存する（IndexedDB。次に開いたときに戻す） ----
  const DB_NAME = 'web-talk', STORE = 'files', KEY = 'state';
  function openDb() {
    return new Promise((resolve, reject) => {
      const req = indexedDB.open(DB_NAME, 1);
      req.onupgradeneeded = () => req.result.createObjectStore(STORE);
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }
  async function saveState() {
    try {
      const db = await openDb();
      await new Promise((resolve, reject) => {
        const tx = db.transaction(STORE, 'readwrite');
        tx.objectStore(STORE).put({
          image: imageEntry,
          talk: talkEntry,
          talkImage: talkImgEntry,
          // 中身をまだ取っていない言葉の動画（blob なし）は保存しない（復元時に壊れるため）
          moods: moods.filter(m => m.blob).map(({ kw, name, blob }) => ({ kw, name, blob })),
          idle: idleVids.filter(v => v.blob).map(({ name, blob }) => ({ name, blob })),
        }, KEY);
        tx.oncomplete = resolve;
        tx.onerror = () => reject(tx.error);
      });
      db.close();
    } catch (_) {
      statusEl.textContent = "このブラウザでは、選んだ画像・動画を保存できません";
    }
  }
  async function restoreState() {
    try {
      const db = await openDb();
      const saved = await new Promise((resolve, reject) => {
        const req = db.transaction(STORE).objectStore(STORE).get(KEY);
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
      });
      db.close();
      if (!saved) return;
      if (saved.image) {
        imageEntry = saved.image;
        pic.dataset.broken = '';
        pic.src = URL.createObjectURL(saved.image.blob);
      }
      if (saved.talkImage) setTalkImage(saved.talkImage.blob, saved.talkImage.name);
      if (saved.talk) {
        talkEntry = saved.talk;
        talkUrl = URL.createObjectURL(saved.talk.blob);
        $('talkName').textContent = saved.talk.name;
      }
      moods = (saved.moods || []).filter(m => m.blob).map(m => ({ ...m, url: URL.createObjectURL(m.blob) }));
      renderMoods();
      idleVids = (saved.idle || []).filter(m => m.blob).map(m => ({ ...m, url: URL.createObjectURL(m.blob) }));
      updateIdleName();
    } catch (_) { /* 保存がなくても動く */ }
  }

  // ---- 映像だけを別の窓に出す（Discord では、この窓を共有する） ----
  // 別窓は、Chrome の画面が隠れても描画が止まりにくい。操作は元の画面で行う。
  let pipWin = null;
  // 舞台が別ドキュメントへ移ると ResizeObserver が発火しないことがあるので、移動直後に弾幕の範囲を合わせ直す
  function refitCommentBounds(win) {
    const fit = () => {
      if (typeof commentManager === 'undefined' || !commentManager) return;
      const r = stage.getBoundingClientRect();
      if (r.width > 0 && r.height > 0) commentManager.setBounds(r.width, r.height);
    };
    if (win && win.requestAnimationFrame) win.requestAnimationFrame(fit);
    else fit();
  }
  function openVideoWindow() {
    if (!window.documentPictureInPicture) return Promise.resolve(false);
    if (pipWin) return Promise.resolve(true);
    // 注意：この関数の最初の await より前に requestWindow を呼ぶ（ボタンの操作の中で開くため）
    // 窓の形は、映像の縦横比に合わせる（高さ640px、幅は比率どおり）。黒い帯が出ないようにする
    const ar = parseFloat(getComputedStyle($('stage')).getPropertyValue('--ar')) || 0.5625;
    return documentPictureInPicture.requestWindow({ width: Math.round(640 * ar), height: 640 }).then(win => {
      pipWin = win;
      $('room').classList.remove('mini');
      // 見た目（CSS）を別窓にもコピーする
      // <link> のCSS（弾幕のCDN等）はクロスオリジンで cssRules が読めないので、href ごと複製する
      for (const sheet of document.styleSheets) {
        const owner = sheet.ownerNode;
        if (owner && owner.tagName === 'LINK' && owner.href) {
          const link = pipWin.document.createElement('link');
          link.rel = 'stylesheet';
          link.href = owner.href;
          if (owner.media) link.media = owner.media;
          pipWin.document.head.append(link);
          continue;
        }
        try {
          const style = pipWin.document.createElement('style');
          style.textContent = [...sheet.cssRules].map(r => r.cssText).join('\n');
          pipWin.document.head.append(style);
        } catch (_) { /* 読めないCSSは飛ばす */ }
      }
      pipWin.document.body.style.cssText = 'margin:0;height:100vh;background:#000;overflow:hidden';
      // 別窓では、映像の舞台を窓いっぱいに広げる（画面の中の小窓の位置や余白は使わない）
      const fill = pipWin.document.createElement('style');
      fill.textContent = '#stage{margin:0!important;width:100%!important;height:100%!important;max-width:none!important;aspect-ratio:auto!important;border-radius:0!important;border:0!important}';
      pipWin.document.head.append(fill);
      pipWin.document.body.append(stage);
      refitCommentBounds(pipWin);
      // 別窓を閉じたら、映像を元の画面に戻す
      pipWin.addEventListener('pagehide', closeVideoWindow);
      statusEl.textContent = "映像は別の窓に出しています（Discord ではその窓を共有）";
      return true;
    }).catch(() => false);
  }
  function closeVideoWindow() {
    if (!pipWin) return;
    pipWin = null;
    $('room').insertBefore(stage, $('room').firstChild);
    refitCommentBounds(window);
    statusEl.textContent = "映像を元の画面に戻しました";
    showUi();   // 操作パネル（全画面ボタンを含む）をもう一度見せる
  }
  // 小窓：PC の Chrome は別の窓に出す（Discord で共有しやすい）。別窓が使えないスマホなどは、画面の中の小窓にする
  function toggleMiniWindow() {
    const on = !$('room').classList.contains('mini');
    $('room').classList.toggle('mini', on);
    $('pip').textContent = on ? '小窓を戻す' : '小窓に出す';
    statusEl.textContent = on ? "映像を画面の中の小窓に出しています" : "映像を元の大きさに戻しました";
  }
  $('pip').onclick = async () => {
    if (pipWin) { statusEl.textContent = "映像は別の窓に出しています"; return; }
    if (window.documentPictureInPicture && await openVideoWindow()) return;
    // スマホなど別窓が使えない環境では、弾幕・クイズ・大喜利まで合成した映像を小窓に出す（試作）
    if (await openCanvasPip()) return;
    const v = [cur, idleFront, idleBack].find(x => x && x.classList.contains('on'));   // いま映している動画
    if (v) {
      try { if (v.requestPictureInPicture) { await v.requestPictureInPicture(); return; } } catch (_) {}
      if (v.webkitSupportsPresentationMode && v.webkitSupportsPresentationMode('picture-in-picture')) {   // iPhone の Safari
        v.webkitSetPresentationMode('picture-in-picture');
        return;
      }
    }
    toggleMiniWindow();
  };

  // 今日あと何回話せるかを表示する（開発者用のキーは制限なし）
  function showQuota(j) {
    if (!j) return;
    if (j.unlimited) quotaEl.textContent = '開発者モード（回数の制限はありません）';
    else if (typeof j.remaining === 'number') quotaEl.textContent = `今日あと ${j.remaining} 回話せます`;
  }

  // ---- ログイン保持：一度入れたら次回はキー入力なしで入る ----
  // サーバー発行の署名付きトークン（30日）を localStorage に置く（アクティビティ内では
  // Cookie が通らないため）。通常ブラウザでは HttpOnly Cookie も併用される。
  let rememberToken = '';
  try { rememberToken = localStorage.getItem('rememberToken') || ''; } catch (_) {}
  function saveRememberToken(token) {
    if (!token) return;
    rememberToken = token;
    try { localStorage.setItem('rememberToken', token); } catch (_) {}
  }
  function clearRememberToken() {
    rememberToken = '';
    try { localStorage.removeItem('rememberToken'); } catch (_) {}
  }

  // ---- 参加画面：アクセスキーが合っているかを、最初に確かめる ----
  let discordLoggedIn = false;   // アクティビティで Discord ログイン済み（キーの代わりに、その身元で入る）
  const keyMissing = () => !$('key').value.trim() && !discordLoggedIn;
  window.addEventListener('discord-activity-login', () => {
    discordLoggedIn = true;
    $('key').hidden = true;
    $('join-btn').disabled = false;
    $('joinMsg').textContent = 'Discordで確認しました。参加を押してください';
  });
  $('key').addEventListener('input', () => {
    $('join-btn').disabled = keyMissing();
    $('joinMsg').textContent = '';
  });
  $('key').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !$('join-btn').disabled) $('join-btn').click();
  });
  let entered = false;
  async function enterRoom(quota, { auto = false } = {}) {
    if (entered) return;
    entered = true;
    // 参加ボタンの操作の中で音声を有効化しておく（アクティビティ内の自動再生制限対策）。
    // 自動入室のときは操作が無いので、最初のタップで有効化される（音声系は従来通り）。
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      // 自動入室では操作が無く resume が返らないことがあるので、待たない
      if (audioCtx.state === 'suspended') audioCtx.resume().catch(() => {});
    } catch (_) {}
    // 相づち・身元の確認で入室を待たせない（通信が止まると参加ボタンが
    // 無反応に見えるため）。身元が後から分かったら名前だけ合わせる。
    deferIdle(loadFiller);   // 相づち音声の先読みで入室を重くしない
    fetchTimeout('api/auth/me', { headers: authHeaders() }, 8000)
      .then(async me => {
        if (!me.ok) return;
        discordIdentity = (await me.json()).identity;
        if (discordIdentity) betaName = discordIdentity.name;
      }).catch(() => {});
    $('join').hidden = true;
    $('room').hidden = false;
    showIdle();
    showUi();
    showQuota(quota);
    let savedBeta = false;
    try { savedBeta = localStorage.getItem('betaOn') === '1'; } catch (_) {}
    if (inActivity) {
      // アクティビティでは舞台（β版）固定。小窓・全画面・β版切替は出さない
      for (const id of ['pip', 'fullscreen']) $(id).hidden = true;
      $('betaSwitch').closest('.switch').hidden = true;
      setBeta(true, discordIdentity ? discordIdentity.name : undefined);
    } else if (savedBeta) {
      let savedName = '';
      try { savedName = localStorage.getItem('betaName') || ''; } catch (_) {}
      setBeta(true, savedName || undefined);   // 前回の続き。名前の聞き直しはしない
    } else if (voiceOn) beginListening();   // 声入力は、入ったら自動で聞き始める
    loadPackageFromServer();   // パッケージ読み込みで画面を待たせない（後ろで読む）
    deferIdle(loadQuizUrl);   // quiz.mp4の先読みは入室直後の通信と競合させない
  }
  $('join-btn').onclick = async () => {
    $('join-btn').disabled = true;
    $('joinMsg').textContent = '確かめています…';
    let quota = null;
    try {
      const r = await fetchTimeout('api/check', { method: 'POST', headers: authHeaders() }, 15000);
      if (!r.ok) {
        $('joinMsg').textContent = r.status === 401 ? 'アクセスキーが違います' : '画面を開けませんでした（もう一度お試しください）';
        $('join-btn').disabled = keyMissing();
        return;
      }
      quota = await r.json().catch(() => null);
      if (quota) saveRememberToken(quota.remember_token);
    } catch (_) {
      $('joinMsg').textContent = '通信できませんでした。もう一度お試しください';
      $('join-btn').disabled = keyMissing();
      return;
    }
    $('joinMsg').textContent = '';
    await enterRoom(quota);
  };
  // 前回ログイン済みなら、参加画面を出さずにそのまま入る
  async function tryAutoJoin() {
    if (entered) return;
    try {
      const r = await fetchTimeout('api/check', { method: 'POST', headers: authHeaders() }, 15000);
      if (!r.ok) { if (r.status === 401) clearRememberToken(); return; }
      const quota = await r.json().catch(() => null);
      if (quota) saveRememberToken(quota.remember_token);
      await enterRoom(quota, { auto: true });
    } catch (_) { /* 参加画面のまま */ }
  }
  window.addEventListener('discord-activity-login', () => { tryAutoJoin(); });
  tryAutoJoin();

  // 操作パネルは、マウスやキーを動かした時だけ出す。入力中は消さない。
  let hideTimer = null;
  function showUi() {
    $('ui').classList.remove('idle');   // 操作は消さず、ずっと出しておく
  }
  document.addEventListener('fullscreenchange', () => {
    document.documentElement.classList.toggle('fs', !!document.fullscreenElement);
  });
  document.addEventListener('mousemove', showUi);
  document.addEventListener('keydown', showUi);

  // 待機画像はパッケージ（サーバー）から読む。「画像を選ぶ」ボタンは無くした
  // （保存済み画像の復元とパッケージ保存での imageEntry の扱いはそのまま残す）
  // 窓の縦横比を、画像・動画の大きさに合わせる
  function setStageRatio(w, h) {
    if (w > 0 && h > 0) $('stage').style.setProperty('--ar', (w / h).toFixed(4));
  }
  pic.addEventListener('load', () => { pic.dataset.broken = ''; setStageRatio(pic.naturalWidth, pic.naturalHeight); showIdle(); });
  talkPic.addEventListener('load', () => setStageRatio(talkPic.naturalWidth, talkPic.naturalHeight));
  pic.addEventListener('error', () => { pic.dataset.broken = '1'; showIdle(); });

  // 待機中の表示：基本の画像を出す（動画と話している時の画像は隠す）。画像がなければ案内の文字
  // クイズ中は、Drive の quiz.mp4 をループで流す（一度だけ取って、そのあとは使い回す）
  let quizOn = false, quizBackgroundOn = false, quizUrl = null, quizTimer = null, quizUrlPromise = null;
  function loadQuizUrl() {
    if (quizUrl) return Promise.resolve(quizUrl);
    if (!quizUrlPromise) {
      // 認証ヘッダーが無いとアクティビティ内で取れず、司会者姿になるのが遅れる
      quizUrlPromise = fetchTimeout('api/quiz/video', { headers: authHeaders() }, 15000)
        .then(r => (r.ok ? r.blob() : null))
        .then(b => (b ? (quizUrl = URL.createObjectURL(b)) : null))
        .catch(() => null)
        .finally(() => { quizUrlPromise = null; });
    }
    return quizUrlPromise;
  }
  // クイズ中は読み上げ中でも司会者姿（quiz.mp4）を優先してすぐ出す
  function showQuizVideo() {
    if (!quizBackgroundOn) return;
    if (quizUrl) { playVideo(quizUrl); return; }
    loadQuizUrl().then(() => { if (quizBackgroundOn && quizUrl) playVideo(quizUrl); });
  }
  function endQuizBackground() {
    // 読み上げが終わるまで背景は変えない（途中で通常の喋りの動画に変わるのを防ぐ）
    if (speaking) { quizEndPending = true; return; }
    quizBackgroundOn = false;
    showIdle();
  }
  function showIdle() {
    if (quizBackgroundOn) { if (quizUrl) playVideo(quizUrl); else showQuizVideo(); return; }
    if (cur) { cur.classList.remove('on'); cur.pause(); cur = null; }
    talkPic.hidden = true;
    if (idleVids.length && betaOn) {
      // β版のときだけ待機の動画を流す。どれを流すかはサーバーが決める（全員同じもの）
      if (!idleOn) {
        idleOn = true;
        // 動画を入れてから準備を待つ（前の動画の準備状態で先に始めないように）
        loadIdle(idleFront).then(() => whenReady(idleFront, () => { if (idleOn) showFront(); }));
      } else if (serverIdleVideo() && idleFront.dataset.name !== serverIdleName) {
        switchIdleTo(serverIdleName);   // 会話などから戻ったときは、サーバー決定の現在のものへ
      }
      // 動画が映るまでは待機画像を出し、映ったら隠す（背景の画像が切り替えのときに透けないように）
      const hasPic = pic.getAttribute('src') && !pic.dataset.broken;
      pic.hidden = !hasPic;
      placeholder.hidden = !!hasPic;
      return;
    }
    stopIdle();
    const hasPic = pic.getAttribute('src') && !pic.dataset.broken;
    pic.hidden = !hasPic;
    placeholder.hidden = !!hasPic;
  }
  function whenReady(el, fn) {
    if (el.readyState >= 3) fn();
    else el.addEventListener('canplay', fn, { once: true });
  }
  // 待機の動画を1本選んで、el に入れる。サーバーから取るものは、使うときに取る。
  // wantName があるときはそれを入れる。表（front）にはサーバー決定のものを入れる
  async function loadIdle(el, wantName) {
    let v = wantName ? idleVids.find(x => x.name === wantName) : null;
    if (!v && el === idleFront) v = serverIdleVideo();
    if (!v) {
      const skip = el === idleFront ? null : idleFront.dataset.name;
      const pool = idleVids.length > 1 ? idleVids.filter(x => x.name !== skip) : idleVids;
      v = pool[Math.floor(Math.random() * pool.length)];
    }
    if (!v) { if (el === idleFront) { idleOn = false; showIdle(); } return; }
    el.dataset.name = v.name;
    v.usedAt = Date.now();
    let url = v.url;
    if (!url) {
      try {
        const r = await fetch(`api/package/file/${encodeURIComponent(v.name)}`, { headers: authHeaders() });
        if (!r.ok) throw new Error(String(r.status));
        url = URL.createObjectURL(await r.blob());
        v.url = url;   // 覚えておく（サーバー決定で戻ってきたときに取り直さない）
        v.usedAt = Date.now();
        // 全idleをメモリに溜めると重くなるので、最近使った4本だけ残す
        const cached = idleVids.filter(x => x.url && x !== v)
          .sort((a, b) => (a.usedAt || 0) - (b.usedAt || 0));
        while (cached.length >= 4) {
          const old = cached.shift();
          if (old.name === idleFront.dataset.name || old.name === idleBack.dataset.name) continue;
          URL.revokeObjectURL(old.url);
          old.url = null;
        }
      } catch (_) {
        idleVids = idleVids.filter(x => x !== v);   // 取れなかった動画は外して、次を選ぶ
        updateIdleName();
        return loadIdle(el);
      }
    }
    el.src = url;
  }
  function showFront() {
    // 新しい動画を上に重ねてフェードインする。前の動画は、重ね終わるまで映したままにする
    idleFront.style.zIndex = 2;
    idleBack.style.zIndex = 1;
    idleFront.classList.add('on');
    idleFront.play().catch(() => {});
    // 待機の画像は、動画の後ろにいつも出しておく（切り替えのときに黒くならないように）
    // 次の動画を、裏で読み込んでおく。サーバー決定のときは次が分からないので先読みしない
    // （取った動画は覚えているので、切り替えのときもすぐ出せる）
    if (!idleBack.classList.contains('on') && !serverIdleVideo()) loadIdle(idleBack);
  }
  function stopIdle() {
    idleOn = false;
    [idleVideo, idleVideo2].forEach(v => { v.classList.remove('on'); v.pause(); });
  }
  // 裏の動画の準備ができてから、表と入れ替える
  function swapIdleToBack() {
    whenReady(idleBack, () => {
      if (!idleOn) return;
      const old = idleFront;
      idleFront = idleBack;
      idleBack = old;
      showFront();
      // 前の動画が消えてから、次の動画を入れる（読み込み中の黒い一コマを、重ねた上から透かさないため）
      setTimeout(() => {
        if (old === idleFront) return;
        old.classList.remove('on');
        old.pause();
        if (idleOn && !serverIdleVideo()) loadIdle(old);
      }, 300);
    });
  }
  // サーバーが決めた待機動画へ切り替える（話している間・クイズ中は戻ったときに合わせる）
  function switchIdleTo(name) {
    if (!idleOn || speaking || quizBackgroundOn || idleFront.dataset.name === name) return;
    loadIdle(idleBack, name).then(() => {
      if (idleOn && idleBack.dataset.name === name) swapIdleToBack();
    });
  }
  [idleVideo, idleVideo2].forEach(v => {
    v.addEventListener('ended', () => {
      if (!idleOn || v !== idleFront) return;
      // サーバー決定のものがまだ続く間は、同じ動画を繰り返す（全員同じ映像のまま）
      if (serverIdleVideo() && v.dataset.name === serverIdleName) {
        if (Date.now() < serverIdleUntil) { v.currentTime = 0; v.play().catch(() => {}); return; }
        // 切り替え時刻を過ぎていても、次のフィードで新しい名前が来るまでは繰り返す
        v.currentTime = 0; v.play().catch(() => {}); return;
      }
      if (serverIdleVideo()) { switchIdleTo(serverIdleName); return; }
      swapIdleToBack();
    });
    v.addEventListener('loadedmetadata', () => setStageRatio(v.videoWidth, v.videoHeight));
  });
  function updateIdleName() {
    $('idleName').textContent = idleVids.length ? `${idleVids.length} 本から選んで流します` : '未選択（画像を出します）';
  }
  $('idleFile').addEventListener('change', e => {
    const files = [...e.target.files];
    e.target.value = '';
    if (!files.length) return;
    for (const f of files) idleVids.push({ blob: f, name: f.name, url: URL.createObjectURL(f) });
    updateIdleName();
    saveState();
    if (!speaking) showIdle();
  });
  $('idleClear').onclick = () => {
    idleVids.forEach(v => { if (v.url) URL.revokeObjectURL(v.url); });
    idleVids = [];
    stopIdle();
    updateIdleName();
    saveState();
    showIdle();
  };

  // 話している間の基本の画像：話している時の画像があれば、それを出す（基本の画像の代わり）
  function showTalkBase() {
    stopIdle();
    placeholder.hidden = true;
    const hasTalkPic = !!talkPic.getAttribute('src');
    talkPic.hidden = !hasTalkPic;
    pic.hidden = hasTalkPic || !(pic.getAttribute('src') && !pic.dataset.broken);
  }

  // 話している間の表示：動画を重ねる。読み込み中は、下の基本の画像が見えたままになる
  // opt.once: 最初から終わりまで一回だけ再生する（言葉の動画）。opt.speed の文の長さに合わせ、3秒以上の動画は速さを変える
  function playVideo(url, opt = {}) {
    showTalkBase();
    const el = videoFor(url);
    el.loop = !opt.once;
    el.playbackRate = 1;
    const fit = () => {
      if (opt.once && opt.speed && el.duration >= 3) el.playbackRate = Math.min(2, Math.max(0.5, el.duration / opt.speed));
    };
    if (opt.once) el.addEventListener('ended', opt.onEnd, { once: true });
    if (cur === el) { el.currentTime = 0; fit(); el.play().catch(() => {}); return; }
    const prev = cur;
    cur = el;
    // 新しい動画が映せるようになってから、前の動画と入れ替える（その間は前の映像のまま）
    const reveal = () => {
      if (cur !== el) return;
      el.currentTime = 0;
      fit();
      el.classList.add('on');
      setStageRatio(el.videoWidth, el.videoHeight);
      if (prev) { prev.classList.remove('on'); prev.pause(); }
    };
    el.play().catch(() => {});
    if (el.readyState >= 2) reveal(); else el.addEventListener('loadeddata', reveal, { once: true });
  }
  // 動画が止まった・読み込み中のときは、基本の画像に戻す（黒い一コマを出さない）

  // ---- 動画 ----
  $('talkFile').addEventListener('change', e => {
    const f = e.target.files[0];
    if (!f) return;
    if (talkUrl) URL.revokeObjectURL(talkUrl);
    talkUrl = URL.createObjectURL(f);
    $('talkName').textContent = f.name;
    talkEntry = { blob: f, name: f.name };
    saveState();
  });
  function setTalkImage(blob, name) {
    if (talkImgUrl) URL.revokeObjectURL(talkImgUrl);
    talkImgUrl = URL.createObjectURL(blob);
    talkImgEntry = { blob, name };
    talkPic.src = talkImgUrl;
    $('talkImgName').textContent = name;
  }
  $('talkImgFile').addEventListener('change', e => {
    const f = e.target.files[0];
    e.target.value = '';
    if (!f) return;
    setTalkImage(f, f.name);
    saveState();
    if (speaking) showTalkBase();
  });
  $('moodAdd').onclick = () => {
    const kw = $('moodKw').value.trim();
    if (!kw) {
      statusEl.textContent = "先に言葉を入力してください";
      return;
    }
    $('moodFile').click();
  };
  $('moodFile').addEventListener('change', e => {
    const f = e.target.files[0];
    e.target.value = '';   // 同じファイルを続けて選べるように
    if (!f) return;
    const kw = $('moodKw').value.trim();
    moods.push({ kw, name: f.name, blob: f, url: URL.createObjectURL(f) });
    $('moodKw').value = '';
    renderMoods();
    saveState();
  });
  // ---- パッケージ：言葉・動画・画像を、1つの zip にまとめて保存・読み込みする ----
  function guessType(name) {
    const ext = name.split('.').pop().toLowerCase();
    return { mp4: 'video/mp4', webm: 'video/webm', mov: 'video/quicktime',
             png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp' }[ext] || '';
  }
  $('pkgExport').onclick = async () => {
    let JSZip;
    try {
      JSZip = await ensureJSZip();
      // まだ取っていない言葉の動画は、保存のときにまとめて取る
      await Promise.all(moods.filter(m => !m.blob).map(m => ensureMood(m)));
    } catch (_) {
      statusEl.textContent = "パッケージの機能を読み込めませんでした（通信を確かめてください）";
      return;
    }
    const zip = new JSZip();
    const manifest = { version: 1, talk: null, image: null, moods: [] };
    if (talkEntry) {
      zip.file('talk', talkEntry.blob);
      manifest.talk = { name: talkEntry.name, file: 'talk' };
    }
    if (imageEntry) {
      zip.file('image', imageEntry.blob);
      manifest.image = { name: imageEntry.name, file: 'image' };
    }
    if (talkImgEntry) {
      zip.file('talkImage', talkImgEntry.blob);
      manifest.talkImage = { name: talkImgEntry.name, file: 'talkImage' };
    }
    let moodCount = 0;
    moods.forEach(m => {
      if (!m.blob) return;   // 取れなかったものは入れない
      zip.file(`mood${moodCount}`, m.blob);
      manifest.moods.push({ kw: m.kw, name: m.name, file: `mood${moodCount}` });
      moodCount++;
    });
    zip.file('manifest.json', JSON.stringify(manifest, null, 2));
    const blob = await zip.generateAsync({ type: 'blob' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'web-talk-package.zip';
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    statusEl.textContent = `パッケージを保存しました（言葉 ${moodCount} 件）`;
  };
  // パッケージ（zip）を読み込み、画面に反映する。途中で失敗したら、今の内容はそのまま残す
  // zip の中身を取り出して、読み込む（保存した zip を読むとき）
  async function applyZip(file) {
    let JSZip;
    try { JSZip = await ensureJSZip(); }
    catch (_) { throw new Error('パッケージの機能を読み込めませんでした（通信を確かめてください）'); }
    const zip = await JSZip.loadAsync(file);
    const manifest = JSON.parse(await zip.file('manifest.json').async('string'));
    return applyPackage(manifest, async name => { const f = zip.file(name); return f ? f.async('arraybuffer') : null; });
  }
  // 言葉の動画の中身を、初めて必要になったときに取る。取れたら blob URL を覚えて次回から使う。
  // 間に合わない・取れないときは null（呼び出し側は話している時の動画で代用する）
  function ensureMood(m) {
    if (!m) return Promise.resolve(null);
    if (m.url) return Promise.resolve(m.url);
    if (m.loading) return m.loading;
    if (!m.file || !moodFetcher) return Promise.resolve(null);
    m.loading = (async () => {
      try {
        const b = await moodFetcher(m.file);
        if (!b) return null;
        const blob = b instanceof Blob ? b : new Blob([b], { type: guessType(m.name) });
        if (!moods.includes(m)) return null;   // 取っている間に消されたら捨てる
        m.blob = blob;
        m.url = URL.createObjectURL(blob);
        return m.url;
      } catch (_) {
        return null;
      } finally {
        m.loading = null;   // 失敗したら、次に必要になったときにまた試す
      }
    })();
    return m.loading;
  }
  // manifest と、中身を取り出す関数から読み込む（zip でも、Drive のフォルダでも同じ）
  // lazy のとき（サーバーのパッケージ）は、待機の動画と同じく言葉の動画も中身を取らず、
  // {kw, name, file} だけ持って、初めて必要になったときに ensureMood で取る
  async function applyPackage(manifest, getFile, lazy = false) {
    const load = async entry => {
      const b = await getFile(entry.file);
      if (!b) throw new Error(`中身がありません: ${entry.file}`);
      return new Blob([b], { type: guessType(entry.name) });
    };
    // 中身は並べて取る（1つずつ待つと、その分だけ準備が遅くなる）。
    // サーバーのパッケージ（lazy）では、まず待機画像だけ取り、話している時の
    // 動画・画像は画面が出たあとに後ろで取る（入室直後の通信を軽くする）。
    const [talkBlob, imageBlob, talkImgBlob] = await Promise.all([
      manifest.talk && !lazy ? load(manifest.talk) : null,
      manifest.image ? load(manifest.image) : null,
      manifest.talkImage && !lazy ? load(manifest.talkImage) : null,
    ]);
    if (lazy && (manifest.talk || manifest.talkImage)) {
      const defer = () => {
        if (manifest.talk) load(manifest.talk).then(blob => {
          if (talkUrl) URL.revokeObjectURL(talkUrl);
          talkUrl = URL.createObjectURL(blob);
          talkEntry = { blob, name: manifest.talk.name };
          $('talkName').textContent = manifest.talk.name;
        }).catch(() => {});
        if (manifest.talkImage) load(manifest.talkImage)
          .then(blob => setTalkImage(blob, manifest.talkImage.name)).catch(() => {});
      };
      if (window.requestIdleCallback) requestIdleCallback(defer, { timeout: 4000 });
      else setTimeout(defer, 1500);
    }
    const moodEntries = lazy
      ? (manifest.moods || []).map(m => ({ kw: m.kw, name: m.name, file: m.file }))
      : await Promise.all((manifest.moods || []).map(async m =>
          ({ kw: m.kw, name: m.name, file: m.file, blob: await load(m) })));
    // 待機の動画（manifest の idle に、ファイル名の一覧）。lazy のときは、取るのを使うときまで待つ
    const idleBlobs = lazy ? [] : await Promise.all((manifest.idle || []).map(async f =>
      ({ blob: await load({ file: f, name: f }), name: f })));

    moods.forEach(m => { if (m.url) URL.revokeObjectURL(m.url); });
    moodFetcher = lazy ? getFile : null;
    moods = moodEntries.map(m => (m.blob ? { ...m, url: URL.createObjectURL(m.blob) } : m));
    if (talkBlob) {
      if (talkUrl) URL.revokeObjectURL(talkUrl);
      talkUrl = URL.createObjectURL(talkBlob);
      talkEntry = { blob: talkBlob, name: manifest.talk.name };
      $('talkName').textContent = manifest.talk.name;
    }
    if (talkImgBlob) setTalkImage(talkImgBlob, manifest.talkImage.name);
    if (imageBlob) {
      imageEntry = { blob: imageBlob, name: manifest.image.name };
      pic.dataset.broken = '';
      pic.src = URL.createObjectURL(imageBlob);
    }
    if (manifest.idle) {
      idleVids.forEach(v => v.url && URL.revokeObjectURL(v.url));
      idleVids = lazy ? manifest.idle.map(f => ({ name: f })) : idleBlobs.map(v => ({ ...v, url: URL.createObjectURL(v.blob) }));
      updateIdleName();
    }
    renderMoods();
    // lazy のときは保存しない（中身のない言葉の動画で、保存済みの内容を上書きしない。
    // サーバーのパッケージは参加のたびに読み直すので、保存しなくても次回また入る）
    if (!lazy) saveState();
    showIdle();
    return moods.length;
  }
  $('pkgFile').addEventListener('change', async e => {
    const f = e.target.files[0];
    e.target.value = '';   // 同じファイルを続けて選べるように
    if (!f) return;
    try {
      const n = await applyZip(f);
      statusEl.textContent = `パッケージを読み込みました（言葉 ${n} 件）`;
    } catch (err) {
      statusEl.textContent = `パッケージを読み込めませんでした（ファイルが違うかもしれません）`;
    }
  });
  // アクセスキーが合ったあと、サーバーが持つ Google ドライブの zip を読み込む（既定）
  async function loadPackageFromServer() {
    statusEl.textContent = "パッケージを読み込んでいます…";
    try {
      // Google ドライブの「package」フォルダ（manifest.json と中身）を優先する
      const m = await fetchTimeout('api/package/manifest', { headers: authHeaders() }, 15000);
      if (m.ok) {
        const n = await applyPackage(await m.json(), async name => {
          const r = await fetch(`api/package/file/${encodeURIComponent(name)}`, { headers: authHeaders() });
          return r.ok ? r.blob() : null;
        }, true);
        statusEl.textContent = `準備ができました（パッケージを読み込みました。言葉 ${n} 件）`;
        return;
      }
      const r = await fetch('api/package', { headers: authHeaders() });
      if (r.status === 404) { statusEl.textContent = "準備ができました（パッケージは設定されていません）"; return; }
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || '読み込めませんでした');
      const n = await applyZip(await r.blob());
      statusEl.textContent = `準備ができました（パッケージを読み込みました。言葉 ${n} 件）`;
    } catch (err) {
      statusEl.textContent = `準備ができました（パッケージを読み込めませんでした：${err.message}）`;
    }
  }

  function renderMoods() {
    const list = $('moodList');
    list.textContent = '';
    moods.forEach((m, i) => {
      const li = document.createElement('li');
      const label = document.createElement('span');
      label.textContent = `「${m.kw}」→ ${m.name}`;
      const del = document.createElement('button');
      del.className = 'secondary';
      del.textContent = '削除';
      del.onclick = () => {
        if (m.url) URL.revokeObjectURL(m.url);
        moods.splice(i, 1);
        renderMoods();
        saveState();
      };
      li.append(label, del);
      list.appendChild(li);
    });
  }
  // 文の中に言葉があれば、その動画を選ぶ（最初に当てはまったもの）
  // 中身をまだ取っていない動画は、取得を始めておいて今回は話している時の動画で代用する（次回から使える）
  function pickVideo(emotion, sentence) {
    // 1. 言葉（または感情のタグ）に反応したら、その動画（狂気時でも優先）
    const hit = moods.find(m => m.kw !== '狂気' && (m.kw === emotion || sentence.includes(m.kw)));
    if (hit) {
      if (hit.url) return hit.url;
      ensureMood(hit);
      return talkUrl;
    }
    // 2. 狂気時の返事で、言葉に反応しなかった文は「狂気」の動画
    if (replyCrazy) {
      const crazy = moods.find(m => m.kw === '狂気');
      if (crazy) {
        if (crazy.url) return crazy.url;
        ensureMood(crazy);
        return talkUrl;
      }
    }
    // 3. それ以外は「話している時の動画」
    return talkUrl;
  }
  // 返事の文に出てくる言葉の動画を、音声を作っている間に先に取っておく（間に合えば今回から使える）
  function prefetchMoods(sentences) {
    for (const s of sentences || []) {
      for (const m of moods) {
        if (m.url) continue;
        if (m.kw === s.emotion || (s.text && s.text.includes(m.kw)) || (replyCrazy && m.kw === '狂気')) ensureMood(m);
      }
    }
  }

  // 全画面の切り替え（ブラウザごと全画面にして、タブを消す）
  $('fullscreen').onclick = () => {
    if (document.fullscreenElement) document.exitFullscreen();
    else document.documentElement.requestFullscreen?.().catch(() => {
      statusEl.textContent = "このブラウザは全画面に対応していません";
    });
  };

  // ---- 音声認識：AIが話している間は止めて、自分の声を拾わないようにする ----
  function startRec() {
    if (!recognition || !listening || speaking || busy) return;
    try { recognition.start(); } catch (_) { /* すでに動いている */ }
  }
  function stopRec() {
    if (!recognition) return;
    try { recognition.stop(); } catch (_) {}
  }
  function beginListening() {
    if (!SR) {
      statusEl.textContent = "このブラウザは音声認識に対応していません（Chrome を使ってください）";
      return;
    }
    recognition = new SR();
    recognition.lang = 'ja-JP';
    recognition.continuous = true;
    recognition.interimResults = false;
    recognition.onresult = e => {
      const text = e.results[e.results.length - 1][0].transcript.trim();
      if (text && !busy && !speaking) ask(text);
    };
    recognition.onend = () => startRec();
    listening = true;
    statusEl.textContent = "聞いています…";
    startRec();
  }

  function authHeaders() {
    const headers = { 'Content-Type': 'application/json', 'X-Access-Key': $('key').value };
    if (rememberToken) headers['X-Remember-Token'] = rememberToken;
    return headers;
  }
  // 通信が止まっても返事が止まらないように、30秒で打ち切る。止めるボタンでも中断できる。
  async function post(url, body, signal, timeoutMs = 30000) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeoutMs);
    if (signal) signal.addEventListener('abort', () => ctl.abort());
    try {
      return await fetch(url, { method: 'POST', headers: authHeaders(), body: JSON.stringify(body), signal: ctl.signal });
    } finally {
      clearTimeout(timer);
    }
  }

  // 相づちの音声を取っておく（参加するときに一度だけ）
  async function loadFiller() {
    try {
      const r = await fetchTimeout('api/filler', { headers: authHeaders() }, 8000);
      if (r.ok) fillerUrl = URL.createObjectURL(await r.blob());
    } catch (_) { /* 相づちなしで動く */ }
  }

  // 相づちを流して、終わったら resolve する（止めたときも resolve する）
  let resolveFiller = null, resolvePlay = null;
  // 返事が来るまで「はい！」を繰り返す
  function playFiller() {
    if (!fillerUrl) return Promise.resolve();
    return new Promise(resolve => {
      resolveFiller = resolve;
      fillerEl.onerror = resolve;
      fillerEl.loop = true;
      fillerEl.src = fillerUrl;
      fillerEl.play().catch(resolve);
    });
  }
  // 返事が来たら、すぐ「はい！」を止める
  function stopFiller() {
    fillerEl.loop = false;
    fillerEl.pause();
    if (resolveFiller) resolveFiller();
    resolveFiller = null;
  }

  // 返事を文ごとに区切る（。！？の後で切る）
  function splitSentences(text) {
    const parts = text.match(/[^。！？]+[。！？]?/g) || [text];
    return parts.map(p => p.trim()).filter(Boolean);
  }

  // 文ごとの音声を、同時に作り始める（待ち時間を重ねて短くするため）
  let replyCrazy = false;   // 今の返事が狂気時の声か
  function fetchSentence(text, signal, emotion) {
    const job = { ready: false, url: null, promise: null };
    job.promise = post('api/tts', { text, crazy: replyCrazy, emotion }, signal)
      .then(async r => (r.ok ? URL.createObjectURL(await r.blob()) : null))
      .catch(() => null)
      .then(url => { job.ready = true; job.url = url; return url; });
    return job;
  }

  // できた順に、一文ずつ再生する。音声が間に合わないときは「はい！」で繋ぐ。
  // ---- 言葉が読まれる時間の推定（音声を解析して、文字の重みと合わせる） ----
  // 1. 音声から、しゃべっている区間と、句読点の位置の無音（間）を見つける
  // 2. 文字ごとに「拍の数の目安」（重み）を決めて、時間に割り振る（かな1、漢字2 など）
  // 3. 見つけた無音を句読点に合わせて目印にし、目印の間では重みの割合で時間を求める
  const PAUSE_CHARS = '、，,。！？!?…．.';
  const SMALL_KANA = 'ゃゅょぁぃぅぇぉャュョァィゥェォ';
  function charWeight(ch) {
    if (SMALL_KANA.includes(ch)) return 0;                 // 小さい「ゃゅょ」は前の文字と1拍
    if (/[ぁ-ゖァ-ヺー]/.test(ch)) return 1;                // かな・長音は1拍
    if (/[一-龥々]/.test(ch)) return 2;                     // 漢字は平均2拍
    if (/[0-9０-９]/.test(ch)) return 2;
    if (/[A-Za-zＡ-Ｚａ-ｚ]/.test(ch)) return 1.5;
    if ('、，,'.includes(ch)) return 1.5;                   // 読点の間
    if ('。！？!?…．.'.includes(ch)) return 2.5;            // 句点の間
    return 0;                                               // 記号・空白
  }
  let audioCtx = null;
  async function analyzeSpeech(url) {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const buf = await (await fetch(url)).arrayBuffer();
    const audio = await audioCtx.decodeAudioData(buf);
    const ch = audio.getChannelData(0);
    const hop = Math.round(audio.sampleRate / 100);          // 10ミリ秒ごとの音量
    const n = Math.floor(ch.length / hop);
    const rms = new Float32Array(n);
    let peak = 0;
    for (let f = 0; f < n; f++) {
      let sum = 0;
      for (let k = f * hop; k < (f + 1) * hop; k++) sum += ch[k] * ch[k];
      rms[f] = Math.sqrt(sum / hop);
      if (rms[f] > peak) peak = rms[f];
    }
    if (peak <= 0) return null;
    const thr = Math.max(peak * 0.06, 0.003);
    let first = -1, last = -1;
    for (let f = 0; f < n; f++) if (rms[f] > thr) { if (first < 0) first = f; last = f; }
    if (first < 0) return null;
    const pauses = [];                                       // 0.12秒以上の無音を「間」とみなす
    let run = -1;
    for (let f = first; f <= last; f++) {
      if (rms[f] <= thr) { if (run < 0) run = f; }
      else if (run >= 0) { if (f - run >= 12) pauses.push({ start: run / 100, end: f / 100 }); run = -1; }
    }
    return { start: first / 100, end: (last + 1) / 100, pauses };
  }
  const CUE_LEAD = 0.06;   // 動画の切り替えに時間がかかる分、少し早めに切り替える
  function buildCues(sentence, emotion, info) {
    const n = sentence.length;
    const cum = new Float64Array(n + 1);                     // 文字ごとの重みの累計
    for (let i = 0; i < n; i++) cum[i + 1] = cum[i] + charWeight(sentence[i]);
    const total = cum[n];
    if (total <= 0) return [];
    const span = info.end - info.start;
    const prop = w => info.start + (w / total) * span;
    // 見つけた無音を、いちばん近い句読点に合わせて、目印にする
    let anchors = [[0, info.start]];
    let from = 0;
    for (const p of info.pauses) {
      const mid = (p.start + p.end) / 2;
      let best = -1, bestDiff = Infinity;
      for (let i = from; i < n; i++) {
        if (!PAUSE_CHARS.includes(sentence[i])) continue;
        const diff = Math.abs(prop((cum[i] + cum[i + 1]) / 2) - mid);
        if (diff < bestDiff) { bestDiff = diff; best = i; }
      }
      if (best >= 0 && bestDiff < 0.15 * span + 0.2) {
        anchors.push([cum[best], p.start], [cum[best + 1], p.end]);
        from = best + 1;
      }
    }
    anchors.push([total, info.end]);
    anchors = anchors.filter((a, k) => k === 0 || (a[0] >= anchors[k - 1][0] && a[1] >= anchors[k - 1][1]));
    const timeAt = w => {
      for (let k = 1; k < anchors.length; k++) {
        const [w0, t0] = anchors[k - 1], [w1, t1] = anchors[k];
        if (w <= w1) return w1 === w0 ? t1 : t0 + ((w - w0) / (w1 - w0)) * (t1 - t0);
      }
      return info.end;
    };
    const cues = [];
    for (const m of moods) {
      if (m.kw === '狂気' || m.kw === emotion) continue;
      let idx = sentence.indexOf(m.kw);
      if (idx >= 0 && !m.url) { ensureMood(m); continue; }   // まだ取れていない分は次回から（今回は基本の動画のまま）
      while (idx >= 0) {
        cues.push({ url: m.url, from: Math.max(0, timeAt(cum[idx]) - CUE_LEAD), to: timeAt(cum[idx + m.kw.length]) });
        idx = sentence.indexOf(m.kw, idx + m.kw.length);
      }
    }
    return cues;
  }

  // 解析が間に合わないとき用：文字の位置から、おおよその時間の割合を求める
  // 文の中で言葉が読まれる時間の範囲を、文字の位置から推定する（音声には時間情報がないため）。
  // 例：「これはりんごです」→「りんご」は、文の 3/8〜5/8 の時間に流す。
  function keywordCues(sentence, emotion) {
    const cues = [];
    const len = sentence.length || 1;
    for (const m of moods) {
      if (m.kw === '狂気' || m.kw === emotion) continue;
      const idx = sentence.indexOf(m.kw);
      if (idx < 0) continue;
      if (!m.url) { ensureMood(m); continue; }   // まだ取れていない分は次回から（今回は基本の動画のまま）
      cues.push({ url: m.url, start: idx / len, end: (idx + m.kw.length) / len });
    }
    return cues;
  }
  async function speakReply(sentences, myGen, signal) {
    prefetchMoods(sentences);   // 音声を作る間に、必要な言葉の動画を取っておく
    const jobs = sentences.map(s => fetchSentence(s.text, signal, s.emotion));
    for (let i = 0; i < jobs.length; i++) {
      if (skipCurrent) return;
      showSubtitle(sentences[i].text);
      const job = jobs[i];
      const gap = job.ready ? null : playFiller();   // 間に合わないときだけ「はい！」
      const url = await job.promise;
      stopFiller();
      if (gap) await gap;
      if (myGen !== gen || skipCurrent) return;   // 止められた・次の問題に切り替えた
      // 基本の動画（感情・狂気・話している時の動画）。言葉の動画は、読まれている時間に合わせて重ねる
      const base = pickVideo(sentences[i].emotion, '');
      const cuesFrac = keywordCues(sentences[i].text, sentences[i].emotion);
      let cueTimes = null;   // 音声の解析ができたら、秒で持つ（できるまでは割合で代用）
      let shown = base;
      const show = u => {
        if (quizBackgroundOn) { showQuizVideo(); return; }   // クイズ中は司会者姿を優先（読み上げで待機姿に戻さない）
        if (u) playVideo(u); else showTalkBase();
      };
      if (!url) {
        statusEl.textContent = "音声は出せませんでした（文字だけ表示しています）";
        continue;
      }
      if (cuesFrac.length) {
        analyzeSpeech(url)
          .then(info => { if (info) cueTimes = buildCues(sentences[i].text, sentences[i].emotion, info); })
          .catch(() => {});
      }
      // 再生の位置を細かく見て（約0.03秒ごと）、言葉の動画に切り替える
      // 言葉の動画は、言葉に反応した時から終わりまで一回だけ流し、終わったら基本の動画に戻る
      show(base);   // 文の始めから、話している時の動画を流す
      const fired = new Set();
      let moodOn = false;
      const back = () => { moodOn = false; shown = base; show(base); };
      const timer = setInterval(() => {
        const d = replyEl.duration;
        if (!isFinite(d) || d <= 0) return;
        const now = replyEl.currentTime;
        let hit;
        if (cueTimes) hit = cueTimes.find(c => now >= c.from && now < c.to);
        else { const t = now / d; hit = cuesFrac.find(c => t >= c.start && t < c.end); }
        if (quizBackgroundOn) { /* クイズ中は言葉の動画に切り替えない */ }
        else if (hit && !fired.has(hit) && !moodOn) {
          fired.add(hit); moodOn = true; shown = hit.url;
          playVideo(hit.url, { once: true, speed: d, onEnd: back });
        } else if (!hit && !moodOn && shown !== base) { shown = base; show(base); }
      }, 30);
      await new Promise(resolve => {
        resolvePlay = resolve;
        replyEl.onended = resolve;
        replyEl.onerror = resolve;
        replyEl.src = url;
        replyEl.play().catch(resolve);
      });
      clearInterval(timer);
      resolvePlay = null;
      if (myGen !== gen || skipCurrent) return;
    }
    hideSubtitle();   // 喋り終わったら字幕を消す
  }
  function hideSubtitle() { $('subtitle').hidden = true; }

  let gen = 0;            // 返事ごとの番号。止めると番号が変わり、古い返事はやめる
  let abortCtl = null;    // 進行中の通信を中断するためのもの

  async function ask(text) {
    if (busy) {
      statusEl.textContent = betaOn ? "返事の途中です。少し待ってくださいね〜" : "返事の途中です。終わるか「話すのをやめる」を押してください";
      return;
    }
    busy = true;
    speaking = true;   // 相づちと返事の間は、音声認識を止める
    stopRec();
    if (betaOn) { noteBetaActivity(); setLocalTyping(true); }   // 返事待ちの間、入力中表示を出す
    const myGen = ++gen;
    if (quizBackgroundOn) showQuizVideo();
    else if (talkUrl) playVideo(talkUrl); else showTalkBase();   // 待っている間も、話している時の動画（か画像）を出す
    abortCtl = new AbortController();
    const signal = abortCtl.signal;
    statusEl.textContent = "考え中…";
    try {
      const fillerDone = playFiller();   // 相づちを先に流す
      const r = betaOn ? await post('api/beta/say', { text, name: betaName }, signal) : await post('api/chat', { text }, signal);
      const j = await r.json();
      if (myGen !== gen) return;
      replyCrazy = !!j.crazy;
      stopFiller();   // 返事が来たので「はい！」を止める
      showQuota(j);
      if (!r.ok) {
        if (r.status === 429) quotaEl.textContent = '今日の回数を使い切りました。明日また話せます';
        statusEl.textContent = j.error || "エラーが発生しました";
        await fillerDone;
        return;
      }
      if (betaOn) {
        // みんなの画面は、フィードの読み上げの列に入れる（自分の返事も、二重に読まない）
        if (!heard.has(j.id)) {
          heard.add(j.id);
          betaQueue.push({ sentences: j.sentences || [{ emotion: null, text: j.reply }], crazy: !!j.crazy });
        }
      } else if (!quizBackgroundOn) {
        statusEl.textContent = "話しています…";
        await speakReply(j.sentences || [{ emotion: null, text: j.reply }], myGen, signal);
      }
    } catch (e) {
      if (myGen === gen) {
        statusEl.textContent = e.name === 'AbortError'
          ? "時間がかかりすぎたので、止めました"
          : `通信エラー：${e}`;
      }
    } finally {
      if (betaOn) setLocalTyping(false);
      if (myGen === gen) {
        stopFiller();
        busy = false;
        speaking = false;
        abortCtl = null;
        showIdle();
        statusEl.textContent = listening ? "聞いています…" : "";
        startRec();
        if (betaOn) drainBeta();   // みんなの返事の読み上げが残っていれば、続けて読む
      }
    }
  }

  // 話すのをやめる：返事の音声と動画を止め、進行中の返事を捨てる
  function stopSpeaking() {
    hideSubtitle();
    gen++;
    betaQueue.length = 0;
    if (abortCtl) abortCtl.abort();
    replyEl.pause();
    fillerEl.pause();
    stopFiller();
    if (resolvePlay) resolvePlay();
    resolvePlay = null;
    busy = false; currentQuiz = null;
    applyPendingQuizEnd();
    speaking = false;
    abortCtl = null;
    showIdle();
    statusEl.textContent = listening ? "聞いています…" : "話すのをやめました";
    startRec();
  }
  $('stop').onclick = stopSpeaking;

  function submitText() {
    const t = $('text').value.trim();
    if (!t) return;
    if (busy) {
      statusEl.textContent = betaOn ? "返事の途中です。少し待ってくださいね〜" : "返事の途中です。終わるか「話すのをやめる」を押してください";
      return;   // 入力は残しておく（消えないように）
    }
    $('text').value = '';
    ask(t);
  }

  $('talk').onclick = () => {
    $('talk').disabled = true;
    beginListening();
  };
  $('send').onclick = submitText;
  $('text').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.isComposing) submitText(); });
  $('reset').onclick = async () => {
    await fetch('api/reset', { method: 'POST', headers: authHeaders() });
    statusEl.textContent = '';
  };
  // ---- β版：ネットで調べて、みんなと話す（部活のデータは読まない）。発言はフィードで受け取る ----
  let betaOn = false, betaName = '参加者', lastSeen = -1, betaTimer = null;
  const betaQueue = [];   // 読み上げを待っている AI の返事（文ごとの配列）
  let skipCurrent = false;     // いま読んでいる分を止めて、次へ進む（次の問題が来たとき）
  let currentQuiz = null;      // いま読んでいるのがクイズの 'question' / 'explain' か
  let quizEndPending = false;  // 背景を消す予定だが、まだ読み上げ中のもの
  const heard = new Set(); // 聞いた（読み上げに入れた）AI の返事の番号。二重に読まないため
  // 入力中表示：サーバーの typing と、自分の送信直後（返事待ち）のローカル表示
  let serverTypingName = null, localTyping = false, localTypingTimer = null, typingShownName = null;
  function updateTypingIndicator() {
    const name = serverTypingName || (localTyping ? '櫻井' : null);
    if (name === typingShownName) return;
    const near = name ? chatNearBottom() : false;   // 押し上がる前に、一番下の近くにいるか見る
    typingShownName = name;
    const bar = $('typingBar');
    bar.classList.toggle('on', !!name);
    bar.setAttribute('aria-hidden', name ? 'false' : 'true');
    $('typingText').textContent = name ? `${name} が入力中...` : '';
    syncBelowChat();
    if (name && near) requestAnimationFrame(() => scrollChatBottom(true));
  }
  function setLocalTyping(on) {
    localTyping = on;
    clearTimeout(localTypingTimer);
    if (on) localTypingTimer = setTimeout(() => { localTyping = false; updateTypingIndicator(); }, 90000);
    updateTypingIndicator();
  }
  // ポーリングは適応間隔：入力中・直近に動きがあったら約1.5秒、通常は約4秒、隠れている間は取らない
  let betaLastActivity = 0, betaPollInFlight = false, betaPollQueued = false, betaPollFailures = 0;
  function noteBetaActivity() { betaLastActivity = Date.now(); }
  function betaPollDelay() {
    if (document.hidden) return 30000;
    // 失敗が続くときは間隔を空ける（止まった通信へ取りに行き続けない）
    if (betaPollFailures > 0) return Math.min(30000, 2000 * 2 ** Math.min(betaPollFailures, 4));
    if (serverTypingName || localTyping || Date.now() - betaLastActivity < 10000) return 1500;
    return 4000;
  }
  function scheduleBetaPoll(delay = betaPollDelay()) {
    clearTimeout(betaTimer);
    betaTimer = null;
    if (!betaOn) return;
    betaTimer = setTimeout(betaPoll, delay);
  }
  document.addEventListener('visibilitychange', () => {
    if (!betaOn) return;
    if (document.hidden) scheduleBetaPoll(30000);   // 隠れている間は取得しない
    else betaPoll();                                 // 戻ったらすぐ取る
  });
  function setBeta(on, nameOverride) {
    if (on) {
      let name = nameOverride || '';
      if (!name && !inActivity) {
        try { name = prompt('表示する名前（みんなに見えます）', localStorage.getItem('betaName') || '参加者') || ''; } catch (_) {}
      }
      if (!name) { try { name = localStorage.getItem('betaName') || ''; } catch (_) {} }
      betaName = name.trim().slice(0, 12) || '参加者';
      try { localStorage.setItem('betaName', betaName); } catch (_) {}
    }
    betaOn = on;
    try { localStorage.setItem('betaOn', on ? '1' : '0'); } catch (_) {}
    $('betaSwitch').checked = on;
    $('room').classList.toggle('beta', on);
    $('chatPanel').hidden = !on;
    $('gauge').hidden = true;   // バーは出さない（狂気の状態は内部で続ける）
    $('plusNormal').hidden = inActivity;
    if (!on) {
      $('room').classList.remove('show-settings'); $('subtitle').hidden = true;
      $('plusMenu').hidden = true;
      $('scoinPanel').hidden = true;
      closeEmojiPanel(false);
      serverTypingName = null;
      setLocalTyping(false);
    }
    if (on) { fitVisualViewport(); setTimeout(() => scrollChatBottom(false), 50); }
    // β版では「話し始める」「話すのをやめる」「リセット」は出さない（通常版では今まで通り）
    for (const id of ['talk', 'stop', 'reset']) $(id).hidden = on;
    clearTimeout(betaTimer);
    betaTimer = null;
    betaQueue.length = 0;
    if (!speaking) showIdle();   // 待機の動画は、β版のときだけ
    if (on) {
      deferIdle(loadQuizUrl);   // quiz.mp4の先読みは画面表示と競合させない
      lastSeen = -1; stageSince = -1; noteBetaActivity();
      restoreChatCache();   // 直近のチャットはキャッシュからすぐ出し、差分だけ取る
      // 入室をサーバーへ知らせ、入室挨拶をチャットに出す（本人の画面にも届く）。
      // 挨拶の追加が終わってからフィードを取り、スナップショットに含める。
      post('api/beta/join', { name: betaName })
        .then(async r => { const j = await r.json().catch(() => ({})); if (j.scoin) updateScoin(j.scoin); })
        .catch(() => {})
        .finally(() => { if (betaOn) betaPoll(); });   // スナップショットに履歴→挨拶の順で入る
    }
  }
  $('betaSwitch').onchange = e => setBeta(e.target.checked);
  async function betaPoll() {
    if (!betaOn) return;
    clearTimeout(betaTimer);
    betaTimer = null;
    if (document.hidden) { scheduleBetaPoll(30000); return; }   // 隠れている間は取得しない
    if (betaPollInFlight) { betaPollQueued = true; return; }    // 重ねて取りに行かない（終わったらすぐもう一度）
    betaPollInFlight = true;
    try {
      const r = await fetchTimeout(`api/beta/feed?since=${lastSeen}&stage_since=${stageSince}&chat_since=${chatSince}&chat_epoch=${encodeURIComponent(chatEpoch || '')}&name=${encodeURIComponent(betaName || '')}${inActivity ? '&activity=1' : ''}`, { headers: authHeaders() }, 10000);
      if (!r.ok) { betaPollFailures++; return; }
      betaPollFailures = 0;
      const j = await r.json();
      if (j.scoin) updateScoin(j.scoin);
      const typingName = j.typing && j.typing.name ? String(j.typing.name) : null;
      if (typingName !== serverTypingName) { serverTypingName = typingName; noteBetaActivity(); }
      updateTypingIndicator();
      if (lastSeen < 0) {   // 入ったときは、今までの分は読み上げない（チャット一覧と舞台の今の様子だけ出す）
        lastSeen = j.last; stageSince = j.stage_last;
        if (j.chat_epoch && chatEpoch && j.chat_epoch !== chatEpoch) {
          // サーバー再起動で番号が振り直された。古いキャッシュ表示を捨てて取り直す
          clearChatCache();
        }
        if (j.chat_epoch) chatEpoch = j.chat_epoch;
        renderChatEntries(j.chat_entries || [], false);   // キャッシュ済みなら差分だけ届く
        chatSince = j.chat_last ?? chatSince;
        saveChatCache();
        updateStage(j.stage);
        scrollChatBottom(false);
        return;
      }
      if (j.chat_epoch) chatEpoch = j.chat_epoch;
      if ((j.chat_entries || []).length || (j.stage_entries || []).length || (j.entries || []).length) noteBetaActivity();
      renderChatEntries(j.chat_entries || [], true);   // 新着は、近くにいるときだけ滑らかに追う
      if ((j.chat_entries || []).length) saveChatCache();
      if ((j.chat_entries || []).some(e => e.app)) setLocalTyping(false);   // 櫻井の返事が来たら入力中を消す
      for (const e of j.stage_entries || []) {
        stageSince = Math.max(stageSince, e.id);
        handleStageEvent(e);
      }
      updateStage(j.stage);
      for (const e of j.entries || []) {
        lastSeen = Math.max(lastSeen, e.id);
        if (e.speaker === 'AI') {
          setLocalTyping(false);
          if (heard.has(e.id)) continue;
          heard.add(e.id);
          replyCrazy = !!e.crazy;
          betaQueue.push({ sentences: e.sentences || [{ emotion: null, text: e.text }], crazy: !!e.crazy });
        }
      }
      drainBeta();
    } catch (_) { betaPollFailures++; /* 次の回に、間隔を空けてまた取りに行く */ }
    finally {
      betaPollInFlight = false;
      if (betaOn) {
        if (betaPollQueued) { betaPollQueued = false; betaPoll(); }
        else scheduleBetaPoll();
      }
    }
  }
  async function drainBeta() {
    if (busy || !betaQueue.length) return;
    busy = true; speaking = true;
    stopRec();
    const myGen = ++gen;
    abortCtl = new AbortController();
    statusEl.textContent = "話しています…";
    try {
      while (betaQueue.length && myGen === gen) {
        const item = betaQueue.shift();
        if (!item.quiz && quizBackgroundOn) continue;   // クイズ中は雑談・挨拶を読まない
        replyCrazy = !!item.crazy;
        currentQuiz = item.quiz || null;
        skipCurrent = false;
        await speakReply(item.sentences || item, myGen, abortCtl.signal);
      }
    } finally {
      if (myGen === gen) {
        busy = false; speaking = false; abortCtl = null; currentQuiz = null;
        applyPendingQuizEnd();
        showIdle();
        statusEl.textContent = listening ? "聞いています…" : "";
        startRec();
      }
    }
  }

  // ---- S-coin（残高・履歴・ランキング・S-coinスパチャ。賭ける要素はない） ----
  // 口座はDiscordログイン済みの人だけ。匿名の人はパネルでその旨を見せる。
  let scoinInfo = null;   // サーバーから受けた最新の残高まわり
  function updateScoin(info) {
    if (!info) return;
    scoinInfo = { ...(scoinInfo || {}), ...info };
    const label = $('scoinMenuLabel');
    if (label) {
      label.textContent = scoinInfo.eligible && typeof scoinInfo.balance === 'number'
        ? `S-coin（${scoinInfo.balance.toLocaleString()} S）` : 'S-coin';
    }
    if (!$('scoinPanel').hidden) renderScoinPanel();
  }
  function scoinRow(left, right, cls) {
    const row = document.createElement('div');
    row.className = 'scoinRow';
    const a = document.createElement('span'); a.textContent = left;
    const b = document.createElement('span'); b.textContent = right;
    if (cls) b.className = cls;
    row.append(a, b);
    return row;
  }
  function renderScoinPanel() {
    const body = $('scoinBody');
    body.textContent = '';
    const info = scoinInfo || {};
    if (!info.eligible) {
      const note = document.createElement('p');
      note.className = 'scoinNote';
      note.textContent = 'S-coinはDiscordログインした人の口座に貯まりますよ〜。'
        + '匿名のままでもクイズや大喜利には参加できますが、貯めるにはログインしてくださいね〜。'
        + '同期チャンネルで「!残高」と書いても確認できますよ〜。';
      body.appendChild(note);
    } else {
      const bal = document.createElement('div');
      bal.className = 'scoinBalance';
      bal.textContent = `${Number(info.balance || 0).toLocaleString()} `;
      const unit = document.createElement('small'); unit.textContent = 'S-coin';
      bal.appendChild(unit);
      body.appendChild(bal);
      if (!info.persistent) {
        const note = document.createElement('p');
        note.className = 'scoinNote';
        note.textContent = '保存先が未設定なので、サーバーの再起動で残高は消えますよ〜。';
        body.appendChild(note);
      }
      const earn = document.createElement('p');
      earn.className = 'scoinNote';
      earn.textContent = '稼ぎ方：初回100S。クイズは7問セットの総合スコアがそのままS-coinになります'
        + '（速く正解するほど高得点、最後の問題は最大100点）。'
        + '大喜利参加10S（入賞+50S）・投票5S・リアクション1S。1日の上限がありますよ〜。'
        + '貯めたS-coinはスパチャ等で使えますよ〜。';
      body.appendChild(earn);
      const scHead = document.createElement('div');
      scHead.className = 'scoinSection'; scHead.textContent = 'S-coinでスパチャ';
      const scBtns = document.createElement('div'); scBtns.className = 'scoinBtns';
      for (const amount of [10, 50, 100]) {
        const btn = document.createElement('button');
        btn.type = 'button'; btn.textContent = `${amount} S`;
        btn.dataset.scoinSuperchat = String(amount);
        btn.disabled = Number(info.balance || 0) < amount;
        scBtns.appendChild(btn);
      }
      body.append(scHead, scBtns);
      if ((info.history || []).length) {
        const head = document.createElement('div');
        head.className = 'scoinSection'; head.textContent = '直近の増減';
        body.appendChild(head);
        for (const e of info.history) {
          body.appendChild(scoinRow(e.label || e.reason,
            `${e.delta > 0 ? '+' : ''}${e.delta} S`, e.delta > 0 ? 'plus' : 'minus'));
        }
      }
    }
    if ((info.ranking || []).length) {
      const head = document.createElement('div');
      head.className = 'scoinSection'; head.textContent = 'ランキング';
      body.appendChild(head);
      info.ranking.forEach((row, i) => {
        body.appendChild(scoinRow(`${i + 1}位 ${row.name}さん`,
          `${Number(row.balance).toLocaleString()} S`));
      });
    }
  }
  // ---- 舞台：狂気ゲージ・リアクション・スパチャ・コメント（Discord の出来事をサイトで見せる） ----
  let stageSince = -1;
  function loadSwitch(key, fallback) {
    try { const v = localStorage.getItem(key); return v === null ? fallback : v === '1'; } catch (_) { return fallback; }
  }
  function saveSwitch(key, on) { try { localStorage.setItem(key, on ? '1' : '0'); } catch (_) {} }
  let commentOn = loadSwitch('commentOn', true);
  const gaugeEl = $('gauge');
  gaugeEl.innerHTML = '<div class="gaugeLabel">狂気 <span id="gaugeText">0</span>%</div><div class="gaugeBars"></div>';
  const gaugeBars = gaugeEl.querySelector('.gaugeBars');
  for (let i = 0; i < 10; i++) gaugeBars.appendChild(document.createElement('div'));   // 上が10段目、下が1段目
  $('commentSwitch').checked = commentOn;
  $('commentLayer').hidden = !commentOn;
  $('commentSwitch').onchange = e => {
    commentOn = e.target.checked; saveSwitch('commentOn', commentOn);
    $('commentLayer').hidden = !commentOn;
    if (commentManager && !commentOn) commentManager.stop();
  };
  const gaugeTextEl = $('gaugeText');
  let lastGaugeLit = -1, lastGaugeText = '';
  function updateGauge(value) {
    if (typeof value !== 'number') return;
    const v = Math.max(0, Math.min(100, value));
    const lit = Math.round(v / 10);   // 0〜10段
    if (lit !== lastGaugeLit) {   // 変わったときだけ書き換える（毎ポーリングでDOMを触らない）
      lastGaugeLit = lit;
      [...gaugeBars.children].forEach((bar, i) => {
        const level = 10 - i;
        bar.className = level <= lit ? `lit ${level <= 4 ? 'y' : level <= 7 ? 'o' : 'r'}` : '';
      });
    }
    const text = String(Math.round(v));
    if (text !== lastGaugeText) { lastGaugeText = text; gaugeTextEl.textContent = text; }
  }
  let lastChatPlaceholder = '';
  function updateStage(stage) {
    // 表示で例外が出てもポーリング全体を止めない（固まったように見えるため）。
    // エラーはサーバーログへ送り、次のポーリングで取り直す
    try { updateStageInner(stage); }
    catch (err) { reportClientError(`updateStage: ${err && err.message}`, 'stage'); }
  }
  function updateStageInner(stage) {
    if (!stage) return;
    updateGauge(stage.gauge);
    if (stage.idle && stage.idle.name) {
      const changed = stage.idle.name !== serverIdleName;
      serverIdleName = stage.idle.name;
      serverIdleUntil = Date.now() + (stage.idle.until_in || 0) * 1000;
      if (changed) switchIdleTo(serverIdleName);
    }
    // 途中から入った人にも、いま出ているクイズ・大喜利を出す（同じものは出し直さない）
    if (stage.quiz && (stage.quiz.q !== quizShownQ || stage.quiz.question_no !== quizShownNo)) showQuiz(stage.quiz);
    else if (stage.quiz) syncQuiz(stage.quiz);   // カウントダウンをサーバーに合わせる
    if (!stage.quiz && stage.quiz_scoreboard) showQuizScoreboard(stage.quiz_scoreboard, true);
    else if (!stage.quiz && !stage.quiz_scoreboard && !$('quizScoreboard').hidden
             && Date.now() > quizRevealUntil) hideQuizScoreboard();
    if (!stage.oogiri && stage.oogiri_result) showOogiriResult(stage.oogiri_result);
    if (stage.oogiri && stage.oogiri.prompt !== oogiriShownPrompt) showOogiri(stage.oogiri);
    else if (stage.oogiri) syncOogiri(stage.oogiri);
    updateOogiriAnswerBar(stage.oogiri || null);
    renderPoll(stage.poll || null);
    const ph = stage.oogiri ? '大喜利の回答を入力...' : '#櫻井と仲良くなろうへメ...';
    if (ph !== lastChatPlaceholder) { lastChatPlaceholder = ph; $('chatText').placeholder = ph; }
  }
  function queueSpeak(sentences, crazy, quiz) {
    if (!sentences || !sentences.length) return;
    if (quiz === 'question') {
      // 次の問題は、残っていた解説や古い読み上げより優先する（解説の途中でも切り替える）
      betaQueue.length = 0;
      if (busy && currentQuiz !== 'question') skipCurrentSpeech();
    }
    betaQueue.push({ sentences, crazy: !!crazy, quiz: quiz || null });
    drainBeta();
  }
  function skipCurrentSpeech() {
    skipCurrent = true;
    stopFiller();
    replyEl.pause();
    if (resolvePlay) resolvePlay();
  }
  function applyPendingQuizEnd() {
    if (!quizEndPending) return;
    quizEndPending = false;
    quizBackgroundOn = false;
  }
  function floatReaction(meta) {
    const el = document.createElement('div');
    el.className = 'floatReaction';
    if (meta.url) { const img = document.createElement('img'); img.src = meta.url; img.alt = ''; el.appendChild(img); }
    else el.textContent = meta.emoji || '👏';
    el.style.left = `${8 + Math.random() * 84}%`;
    $('reactionLayer').appendChild(el);
    setTimeout(() => el.remove(), 2700);
  }
  // コメントは CommentCoreLibrary で流す（レーン割り当てで重なりにくい）。
  // CDN から読めなかったときは、今までの自前の流し方に落とす。
  let commentManager = null, commentManagerTried = false;
  function ensureCommentManager() {
    if (commentManager || commentManagerTried) return commentManager;
    if (typeof CommentManager === 'undefined') {
      // 弾幕ライブラリは初期ロードせず、最初のコメントで読み込む。
      // 読めるまでは自前の流し方で出す（コメント自体は止めない）。
      loadScript('vendor/CommentCoreLibrary.min.js')
        .then(() => ensureCommentManager()).catch(() => { commentManagerTried = true; });
      return null;
    }
    commentManagerTried = true;
    try {
      commentManager = new CommentManager($('commentStage'));
      commentManager.init();
      commentManager.options.scroll.scale = 1.25;   // ニコニコ寄りに約5秒で流す（既定は4秒）
      commentManager.options.global.opacity = 0.95;
      const fit = () => {
        const r = $('stage').getBoundingClientRect();
        if (r.width > 0 && r.height > 0) commentManager.setBounds(r.width, r.height);
      };
      fit();
      if (window.ResizeObserver) new ResizeObserver(fit).observe($('stage'));
      // ライブラリは10ms間隔のタイマーで動く。コメントが無い間も回し続けると
      // スマホで常時CPUを食うので、流れている間だけ動かす。
      commentManager.addEventListener('exitComment', () => {
        if (commentManager && !commentManager.runline.length) commentManager.stop();
      });
    } catch (_) { commentManager = null; }
    return commentManager;
  }
  // コメントは本文だけを流す。ニコニコ風コマンド（[red big ue] 等）は
  // サーバー側で分解され、色・大きさ・位置が meta.nico で届く。
  // 「#」「##」「###」は見出しとして大きさを変える（従来どおり）。
  const NICO_SIZE_RATIO = { small: 0.75, medium: 1, big: 1.5 };
  const NICO_MODE = { naka: 1, shita: 4, ue: 5 };   // CommentCoreLibrary のモード
  function nicoStyle(meta, headingLevel) {
    const nico = (meta && meta.nico) || {};
    const color = /^#[0-9a-fA-F]{6}$/.test(nico.color || '') ? nico.color : '#FFFFFF';
    let size = NICO_SIZE_RATIO[nico.size] ? nico.size : 'medium';
    if (headingLevel === 1) size = 'big';
    else if (headingLevel === 2 && size === 'medium') size = 'big';
    const position = NICO_MODE[nico.position] ? nico.position : 'naka';
    return { color, size, position };
  }
  function flowComment(raw, meta) {
    if (!commentOn) return;
    // カスタム絵文字は見出しの有無に関係なく :name: に置き換える
    const flat = String(raw).replace(/<a?:(\w{2,32}):\d{5,25}>/g, ':$1:');
    const h = /^([#＃]{1,3})\s*(.*)$/s.exec(flat);
    const text = (h ? h[2] : flat).slice(0, 75);
    if (!text) return;
    const style = nicoStyle(meta, h ? Math.min(h[1].length, 3) : 0);
    emitCanvasComment(text, style);   // Canvas合成PiP中は、そちらの弾幕にも同じコメントを流す
    const w = $('stage').getBoundingClientRect().width;
    const base = Math.max(18, Math.min(32, Math.round(w / 24)));
    const fontSize = Math.round(base * NICO_SIZE_RATIO[style.size]);
    const cm = ensureCommentManager();
    if (cm) {
      cm.start();   // 流れている間だけタイマーを回す（終わったら止まる）
      cm.send({ mode: NICO_MODE[style.position], text, stime: 0,
                size: fontSize, color: parseInt(style.color.slice(1), 16),
                shadow: true });
      return;
    }
    // ライブラリが読めないときの自前表示（色・大きさ・固定位置は同じ形）
    const layer = $('commentLayer');
    const old = layer.querySelectorAll('.comment');
    for (let i = 0; i < old.length - 40; i++) old[i].remove();
    const el = document.createElement('div');
    el.className = 'comment' + (style.position !== 'naka' ? ' fixed' : '');
    el.textContent = text;
    el.style.color = style.color;
    el.style.fontSize = `${fontSize}px`;
    if (style.color.toUpperCase() === '#000000') el.classList.add('reverseShadow');
    layer.appendChild(el);
    if (style.position !== 'naka') {
      el.style.left = '50%';
      el.style.transform = 'translateX(-50%)';
      el.style[style.position === 'ue' ? 'top' : 'bottom'] = '4%';
      setTimeout(() => el.remove(), 4000);   // 固定コメントは約4秒
      return;
    }
    el.style.top = `${4 + Math.random() * 70}%`;
    const anim = el.animate(
      [{ transform: `translateX(${w}px)` }, { transform: `translateX(-${el.offsetWidth}px)` }],
      { duration: 5000, easing: 'linear' });
    anim.onfinish = () => el.remove();
  }

  // ---- クイズ表示：映像の下部に問題と4択の青いバーを重ねる ----
  let quizShownQ = null, quizShownNo = null, quizHideTimer = null, quizScoreTimer = null;
  let quizRevealKey = null, quizRevealUntil = 0;   // 正解表示中は順位カードを先に出さない
  let quizView = null;   // Canvas合成PiP用に、いまのクイズ表示を覚えておく
  let myQuizChoice = null;   // 自分が選んだ選択肢（黄色く光らせる。本人の画面だけ）
  let quizEndsAt = 0, quizCountTimer = null;
  // millionaire-js の音源。React本体は組み込まず、上流コンポーネント
  // （QuestionContainer / AnswerBtn / BestScoreTable）の構造と音の
  // タイミングだけを、この画面のHTML/CSS/JSへ変換して使っている。
  // 音源は鳴らすものだけを読み込む（初期ロードとクイズ開始を重くしない）。
  const QUIZ_SOUND_NAMES = ['start', 'select', 'correct', 'wrong', 'scoreboard', 'final'];
  let quizSoundOn = loadSwitch('quizSoundOn', true);
  // 名前ごとに「読み込み中の Promise」を持つ。同時に2回来ても読み込みと Audio は1つだけ。
  const quizSoundPlayers = new Map();
  let quizSoundNow = null;   // 鳴っている音（同時に鳴らすのは1つだけ）
  function stopQuizSounds() {
    if (quizSoundNow) quizSoundNow.pause();
  }
  function loadQuizSound(name) {
    if (!quizSoundPlayers.has(name)) {
      const loading = (async () => {
        try { await loadScript(`vendor/millionaire-sound-${name}.js`); } catch (_) { return null; }
        const src = (window.MILLIONAIRE_SOUNDS || {})[name];
        if (!src) return null;
        const audio = new Audio(src);
        audio.volume = 0.55;
        return audio;
      })();
      quizSoundPlayers.set(name, loading);
      // 失敗したら次に鳴らすとき読み直す
      loading.then((audio) => { if (!audio) quizSoundPlayers.delete(name); });
    }
    return quizSoundPlayers.get(name);
  }
  async function playQuizSound(name) {
    // 音源は1つずつのファイルに分け、鳴らすものだけ読み込む（全部入り
    // 約1.2MBのダウンロードと解析でクイズ開始が固まらないように）。
    if (!quizSoundOn || !QUIZ_SOUND_NAMES.includes(name)) return;
    const audio = await loadQuizSound(name);
    if (!quizSoundOn || !audio) return;
    stopQuizSounds();   // 前の音（選択時の長い音など）と重ねない
    quizSoundNow = audio;
    audio.currentTime = 0;
    // 自動再生制限で鳴らせなくても、クイズ進行は止めない
    audio.play().catch(() => {});
  }
  const QUIZ_COUNTDOWN_SHOW_SECONDS = 15;
  function quizRemainingSeconds() {
    return Math.max(0, Math.ceil((quizEndsAt - Date.now()) / 1000));
  }
  function quizCountText() {
    // タイマーは数字だけ。制限20秒のうち残り15秒から表示する
    const left = quizRemainingSeconds();
    return left <= QUIZ_COUNTDOWN_SHOW_SECONDS ? String(left) : '';
  }
  // 選択肢の右下に溜まる小さいアイコン。選択中は表示せず、
  // 正解発表ではその選択肢を選んだ全員を選択した速さ順（左が最速）に並べる。
  // 多いときは10人まで重ねて出し、残りは「…」で示す（人数は出さない）
  const QUIZ_PICK_MAX = 10;
  function quizPickEl(person) {
    const el = document.createElement('span');
    el.className = 'quizPick';
    el.title = person.name || '参加者';
    if (person.avatar && /^https:\/\/cdn\.discordapp\.com\//.test(person.avatar)) {
      const img = document.createElement('img');
      img.src = person.avatar; img.alt = '';
      img.onerror = () => { img.remove(); el.textContent = [...(person.name || '参')][0]; };
      el.appendChild(img);
    } else {
      el.textContent = [...(person.name || '参')][0];   // アイコンが無い人は名前の頭文字
    }
    return el;
  }
  function renderQuizPicks(el, people) {
    const box = el.querySelector('.quizPicks');
    if (!box) return;
    box.textContent = '';
    (people || []).slice(0, QUIZ_PICK_MAX).forEach(person => box.appendChild(quizPickEl(person)));
    if ((people || []).length > QUIZ_PICK_MAX) {
      const more = document.createElement('span');
      more.className = 'quizPick quizPickMore'; more.textContent = '…';
      box.appendChild(more);
    }
  }
  function tickQuizCount() {
    const el = $('quizCount');
    if (!quizOn) { el.textContent = ''; el.classList.remove('show', 'warning', 'urgent'); return; }
    const left = quizRemainingSeconds();
    const text = quizCountText();
    if (el.textContent !== text) {
      el.textContent = text;
      el.classList.remove('tick');
      void el.offsetWidth;   // 数字が変わるたびに小さく弾むアニメーションを再生
      if (text) el.classList.add('tick');
    }
    el.classList.toggle('show', !!text);
    el.classList.toggle('warning', left <= 5 && left > 3);
    el.classList.toggle('urgent', left <= 3);
  }
  // 選択肢は必ず1行、問題文は2行まで。収まらない分は文字を小さくする
  // （18文字の選択肢でも折り返さず、六角形の中に収める）。
  function fitQuizText(el, maxLines) {
    if (!el) return;
    el.style.fontSize = '';
    let size = parseFloat(getComputedStyle(el).fontSize) || 16;
    const min = 8;
    const overflows = () => maxLines === 1
      ? el.scrollWidth > el.clientWidth + 1
      : el.scrollHeight > el.clientHeight + 1;
    while (size > min && overflows()) {
      size = Math.max(min, size - 1);
      el.style.fontSize = `${size}px`;
    }
  }
  function renderQuiz(meta, answer) {
    quizView = { meta, answer };
    $('quizOverlay').hidden = false;   // 文字を測る前に出しておく（隠れていると幅が取れない）
    $('quizQuestion').textContent = meta.q || '';
    fitQuizText($('quizQuestion'), 2);
    [...document.querySelectorAll('.quizOption')].forEach((el, i) => {
      const textEl = el.querySelector('.quizText');
      textEl.textContent = (meta.options || [])[i] || '';
      fitQuizText(textEl, 1);
      // 終了時：正解は緑、間違えている選択肢は赤。回答中は自分の選択だけ黄色
      el.classList.toggle('correct', answer === i);
      el.classList.toggle('wrong', answer != null && answer !== i);
      el.classList.toggle('selected', answer == null && myQuizChoice === i);
      if (answer != null) {
        // 発表時：選んだ全員を速さ順に（サーバーが並べて渡す）
        renderQuizPicks(el, Array.isArray(meta.choices) ? meta.choices[i] : []);
      } else {
        // 選択中はアイコンを出さない（自分の選択は黄色で分かる）
        renderQuizPicks(el, []);
      }
    });
    const why = $('quizWhy');
    why.hidden = !(answer != null && meta.why);
    why.textContent = meta.why ? `解説：${meta.why}` : '';
    setStageRatio(1280, 720);
  }
  function syncQuiz(meta) {
    // サーバーの残り時間に合わせ直す（全員のカウントダウンがそろう）
    if (typeof meta.ends_in === 'number') quizEndsAt = Date.now() + meta.ends_in * 1000;
    tickQuizCount();
  }
  function showQuiz(meta) {
    quizOn = true;
    quizEndPending = false;
    quizBackgroundOn = true;   // 解説・順位・総合順位まで背景はquiz.mp4のまま
    quizShownQ = meta.q || null;
    quizShownNo = meta.question_no || null;
    myQuizChoice = null;
    clearTimeout(quizHideTimer);
    clearTimeout(quizScoreTimer);
    $('quizScoreboard').hidden = true;
    renderQuiz(meta, null);
    $('quizOverlay').classList.remove('enter', 'reveal');   // カードの入場アニメーションは無し
    syncQuiz(meta);
    clearInterval(quizCountTimer);
    quizCountTimer = setInterval(tickQuizCount, 200);
    clearTimeout(quizTimer);
    // 終わりの知らせが届かなくても、制限時間のあとには止める
    const wait = (typeof meta.ends_in === 'number' ? meta.ends_in + 15 : 25) * 1000;
    quizTimer = setTimeout(() => finishQuiz({}), wait);
    showQuizVideo();   // 読み上げ中でも待たずに司会者姿へ（idle の切り替え待ちにしない）
    if ((meta.question_no || 1) === 1) playQuizSound('start');
  }
  // ---- 順位カード：ミリオネアの青と金で見せる（入場・並び替えアニメーションは無し） ----
  let quizScoreShownKey = null;
  let quizScoreboardView = null;   // Canvas合成PiP用
  // BestScoreTable の1行分。既存の行要素は player_id で使い回す
  function quizScoreRowEl(row, existing) {
    let el = existing.get(row.player_id);
    if (!el) {
      el = document.createElement('div');
      el.className = 'quizScoreRow';
      el.dataset.playerId = row.player_id;
      el.innerHTML = '<span class="quizScoreRank"></span>'
        + '<span class="quizScoreAvatar"></span>'
        + '<span class="quizScoreName"></span>'
        + '<span class="quizScoreDelta"></span>'
        + '<span class="quizScoreGain"></span>'
        + '<span class="quizScorePoints"></span>';
    }
    el.classList.toggle('top', row.rank === 1);
    el.querySelector('.quizScoreRank').textContent = `${row.rank}位`;
    const avatar = el.querySelector('.quizScoreAvatar');
    avatar.textContent = '';
    if (row.avatar && /^https:\/\/cdn\.discordapp\.com\//.test(row.avatar)) {
      const img = document.createElement('img');
      img.src = row.avatar; img.alt = '';
      img.onerror = () => { img.remove(); avatar.textContent = [...(row.name || '参')][0]; };
      avatar.appendChild(img);
    } else avatar.textContent = [...(row.name || '参')][0];
    el.querySelector('.quizScoreName').textContent = row.name || '参加者';
    const delta = row.rank_delta || 0;
    const deltaEl = el.querySelector('.quizScoreDelta');
    deltaEl.textContent = delta > 0 ? `▲${delta}` : delta < 0 ? `▼${-delta}` : '';
    deltaEl.className = `quizScoreDelta ${delta > 0 ? 'up' : delta < 0 ? 'down' : ''}`;
    el.querySelector('.quizScoreGain').textContent = row.gained ? `+${row.gained}` : '';
    el.dataset.score = row.score;
    el.querySelector('.quizScorePoints').textContent = `${row.score}点`;   // 数え上げアニメーションは無し
    return el;
  }
  function showQuizScoreboard(board, fromSnapshot = false) {
    if (!board || !Array.isArray(board.ranking)) return;
    const key = `${board.set_id || ''}:${board.question_no}:${board.final ? 'f' : 'q'}`;
    if (fromSnapshot && key === quizRevealKey && Date.now() < quizRevealUntil) return;
    if (fromSnapshot && key === quizScoreShownKey && !$('quizScoreboard').hidden) return;
    quizScoreShownKey = key;
    quizScoreboardView = board;
    playQuizSound(board.final ? 'final' : 'scoreboard');
    quizBackgroundOn = true;
    showQuizVideo();   // 途中順位・総合順位でも背景はquiz.mp4
    const box = $('quizScoreboard'), rows = $('quizScoreRows');
    // 途中順位は「2/7」だけ。最終ランキングだけ見出しと注記を出す
    $('quizScoreTitle').textContent = board.final
      ? '最終ランキング' : `${board.question_no}/${board.total_questions}`;
    $('quizScoreSub').textContent = board.final
      ? '総合スコアがそのままS-coinになりますよ〜' : '';
    const existing = new Map([...rows.children].map(el => [el.dataset.playerId, el]));
    const next = board.ranking.slice(0, 4).map(row => quizScoreRowEl(row, existing));
    rows.textContent = '';
    next.forEach(el => rows.appendChild(el));
    $('quizOverlay').hidden = true;
    box.hidden = false;
    setStageRatio(1280, 720);
    if (fromSnapshot && typeof board.ends_in === 'number') {
      clearTimeout(quizHideTimer);
      quizHideTimer = setTimeout(() => {
        hideQuizScoreboard();
        quizShownQ = null; quizShownNo = null; myQuizChoice = null;
        endQuizBackground();
      }, Math.max(0, board.ends_in * 1000));
    }
  }
  function hideQuizScoreboard() {
    quizRevealKey = null; quizRevealUntil = 0;
    $('quizScoreboard').hidden = true;
    $('quizScoreRows').textContent = '';
    quizScoreShownKey = null;
    quizScoreboardView = null;
  }
  function finishQuiz(meta) {
    quizOn = false;   // 回答受付は終わり。背景は解説・順位が終わるまでquiz.mp4のまま
    if (meta && typeof meta.answer === 'number') { quizBackgroundOn = true; showQuizVideo(); }
    clearTimeout(quizTimer);
    clearInterval(quizCountTimer);
    $('quizCount').textContent = ''; $('quizCount').classList.remove('show', 'warning', 'urgent', 'tick');
    if (meta && typeof meta.answer === 'number' && meta.q) {
      quizShownQ = meta.q;
      quizShownNo = meta.question_no || quizShownNo;
      renderQuiz(meta, meta.answer);   // 正解は緑・間違いは赤で短く見せてから順位カードへ
      playQuizSound(myQuizChoice !== null && myQuizChoice !== meta.answer ? 'wrong' : 'correct');
      $('quizOverlay').classList.remove('enter');
      $('quizOverlay').classList.add('reveal');
      clearTimeout(quizHideTimer);
      clearTimeout(quizScoreTimer);
      const board = { set_id: meta.set_id, question_no: meta.question_no,
                      total_questions: meta.total_questions, final: meta.final,
                      ranking: meta.ranking || [],
                      total_players: meta.total_players };
      // 各問：正解表示のあと順位カードを出し、合計5秒で次問へ。
      // 最終問：正解表示のあと最終ランキングを長めに見せる。
      const revealMs = meta.final ? 2500 : 1800;
      quizRevealKey = `${meta.set_id || ''}:${meta.question_no}:${meta.final ? 'f' : 'q'}`;
      quizRevealUntil = Date.now() + revealMs;
      const boardMs = meta.final ? 9500 : Math.max(0, (meta.next_in || 5) * 1000 - revealMs);
      quizScoreTimer = setTimeout(() => {
        $('quizOverlay').hidden = true;
        showQuizScoreboard(board);
      }, revealMs);
      quizHideTimer = setTimeout(() => {
        $('quizOverlay').hidden = true;
        hideQuizScoreboard();
        quizShownQ = null; quizShownNo = null; myQuizChoice = null;
        endQuizBackground();
      }, revealMs + boardMs);
    } else {
      $('quizOverlay').hidden = true;
      hideQuizScoreboard();
      quizShownQ = null;
      quizShownNo = null;
      myQuizChoice = null;
      endQuizBackground();
    }
  }
  // ---- 大喜利表示：背景画像を全面に出し、中央の画面にお題を重ねる ----
  let oogiriOn = false, oogiriShownPrompt = null, oogiriBgUrl = null, oogiriTimer = null;
  let oogiriResultKey = null;
  let oogiriPromptChat = null;   // お題メッセージ（返信先）
  function syncOogiri(meta) {
    if (meta.prompt_chat) oogiriPromptChat = meta.prompt_chat;
  }
  function updateOogiriAnswerBar(oogiri) {
    const bar = $('oogiriAnswerBar');
    if (!bar) return;
    if (oogiri) syncOogiri(oogiri);
    bar.hidden = !oogiri;
    if (oogiri && oogiri.total) {
      bar.textContent = `お題に返信して答える（${oogiri.answered || 0}/${oogiri.total}人回答）`;
    } else if (oogiri) {
      bar.textContent = 'お題に返信して答える';
    }
  }
  function loadOogiriBg() {
    if (oogiriBgUrl) return Promise.resolve(oogiriBgUrl);
    return fetch('api/oogiri/bg', { headers: authHeaders() })
      .then(r => (r.ok ? r.blob() : null))
      .then(b => (b ? (oogiriBgUrl = URL.createObjectURL(b)) : null)).catch(() => null);
  }
  function showOogiri(meta) {
    oogiriOn = true;
    if (!meta.result_text) oogiriResultKey = null;
    oogiriShownPrompt = meta.prompt || null;
    syncOogiri(meta);
    // お題の改行位置は oogiri.txt 側で決めてある（\n）。無い古いお題だけ句点で改行する
    const promptText = String(meta.prompt || '').replace(/\\n/g, '\n');
    $('oogiriPrompt').textContent = promptText.includes('\n') ? promptText : promptText.replace(/。(?=.)/g, '。\n');
    $('oogiriResult').hidden = true;
    $('oogiriResult').textContent = '';
    $('quizOverlay').hidden = true;
    hideQuizScoreboard();
    $('oogiriOverlay').hidden = false;
    $('oogiriOverlay').classList.remove('enter', 'reveal');   // カードの入場アニメーションは無し
    setStageRatio(1280, 720);
    loadOogiriBg().then(url => { if (url) $('oogiriBg').src = url; });
    clearTimeout(oogiriTimer);
    const wait = (typeof meta.ends_in === 'number' ? meta.ends_in + 15 : 135) * 1000;
    oogiriTimer = setTimeout(() => finishOogiri(), wait);
  }
  function showOogiriResult(meta) {
    const key = `${meta.prompt || ''}\n${meta.result_text || ''}`;
    if (key === oogiriResultKey && !$('oogiriOverlay').hidden) return;
    // 途中参加者向け：お題と結果カードだけを出す
    showOogiri({ prompt: meta.prompt, ends_in: meta.ends_in || 9 });
    finishOogiri(meta);
  }
  function finishOogiri(meta = {}) {
    oogiriOn = false;
    oogiriShownPrompt = null;
    oogiriPromptChat = null;
    updateOogiriAnswerBar(null);
    clearTimeout(oogiriTimer);
    if (meta && meta.result_text) {
      oogiriResultKey = `${meta.prompt || ''}\n${meta.result_text || ''}`;
      // 結果カードを少し見せてから消す（採点発表の間）
      const result = $('oogiriResult');
      result.textContent = meta.result_text;
      result.hidden = false;
      $('oogiriOverlay').classList.add('reveal');
      oogiriTimer = setTimeout(() => {
        $('oogiriOverlay').hidden = true;
        $('oogiriOverlay').classList.remove('enter', 'reveal');
        if (!speaking) showIdle();
      }, 9000);
    } else {
      $('oogiriOverlay').hidden = true;
      $('oogiriOverlay').classList.remove('enter', 'reveal');
      if (!speaking) showIdle();
    }
  }
  let scTimer = null;
  function superchatCard(meta) {
    const card = $('superchatCard');
    card.className = `on ${meta.tier || 'blue'}`;
    card.textContent = '';
    const head = document.createElement('div');
    head.className = 'scHead';
    const name = document.createElement('span');
    name.textContent = meta.name || '参加者';
    const amount = document.createElement('span');
    amount.className = 'scAmount';
    amount.textContent = meta.unit === 'S-coin'
      ? `${Number(meta.amount || 0).toLocaleString()} S`
      : `¥${Number(meta.amount || 0).toLocaleString()}`;
    head.append(name, amount);
    const body = document.createElement('div');
    body.className = 'scBody';
    body.textContent = meta.unit === 'S-coin' ? 'S-coinスパチャ' : 'スパチャ（実際の決済はありません）';
    card.append(head, body);
    clearTimeout(scTimer);
    scTimer = setTimeout(() => card.classList.remove('on'), 9000);
  }
  function handleStageEvent(e) {
    try { handleStageEventInner(e); }
    catch (err) { reportClientError(`handleStageEvent: ${err && err.message}`, 'stage'); }
  }
  function handleStageEventInner(e) {
    const meta = e.meta || {};
    if (typeof meta.gauge === 'number') updateGauge(meta.gauge);
    if (e.kind === 'quiz') {   // クイズの開始・終了（問題と4択を映像に重ね、正解は光らせる）
      if (meta.on) showQuiz(meta); else finishQuiz(meta);
      return;
    }
    if (e.kind === 'oogiri') {   // 大喜利の開始・終了（背景画像の中央にお題を出す）
      if (meta.on) showOogiri(meta); else finishOogiri(meta);
      return;
    }
    if (e.kind === 'poll') { renderPoll(meta.on ? meta : null); if (meta.on) return; }
    if (e.kind === 'comment') { flowComment(e.text, meta); return; }
    if (e.kind === 'reaction') {
      // 自分がタップした分は既に浮かべているので、配信分は重ねない
      const i = localReactions.findIndex(r => r.emoji === meta.emoji && Date.now() - r.at < 8000);
      if (i >= 0 && meta.name === betaName) { localReactions.splice(i, 1); return; }
      floatReaction(meta);
      return;
    }
    if (e.kind === 'superchat') superchatCard(meta);
    if (e.kind === 'gauge_full') {
      stage.classList.remove('shake');
      void stage.offsetWidth;
      stage.classList.add('shake');   // 満タンになると狂気状態に入る（動画は流さず、話し方だけ変える）
    }
    queueSpeak(e.sentences, e.crazy, meta.quiz);   // Discord に bot が書いた文は、サイトでも読み上げる
  }



  // ---- Discord風チャット（β版）：一覧表示・書き込み・＋メニュー・キーボード追従 ----
  let chatSince = -1;
  const chatSeen = new Set();
  // 直近のチャット履歴キャッシュ。入室のたびに80件を取り直して描き直さないよう、
  // この端末に残しておき、次回はキャッシュをすぐ出して差分だけ取る。
  // サーバー再起動で epoch が変わったら捨てる。ログアウトでも消す。
  const CHAT_CACHE_KEY = 'chatHistoryCacheV1';
  let chatEpoch = '', chatCacheEntries = [], chatCacheSaveTimer = null;
  function saveChatCache() {
    clearTimeout(chatCacheSaveTimer);
    chatCacheSaveTimer = setTimeout(() => {
      if (!chatEpoch) return;
      try {
        localStorage.setItem(CHAT_CACHE_KEY, JSON.stringify({
          epoch: chatEpoch, last: chatSince, entries: chatCacheEntries.slice(-80),
        }));
      } catch (_) { /* 保存できなくても動く */ }
    }, 400);
  }
  function clearChatCache() {
    chatEpoch = ''; chatCacheEntries = []; chatSince = -1;
    chatSeen.clear();
    $('chatMsgs').textContent = '';
    try { localStorage.removeItem(CHAT_CACHE_KEY); } catch (_) {}
  }
  function restoreChatCache() {
    if (chatCacheEntries.length) return;   // 同じ画面で出し直すときは描き直さない
    try {
      const raw = localStorage.getItem(CHAT_CACHE_KEY);
      if (!raw) { chatSince = -1; return; }
      const cache = JSON.parse(raw);
      if (!cache || !Array.isArray(cache.entries)) { chatSince = -1; return; }
      chatEpoch = String(cache.epoch || '');
      chatSince = typeof cache.last === 'number' ? cache.last : -1;
      renderChatEntries(cache.entries.slice(-80), false);
      scrollChatBottom(false);
    } catch (_) { chatSince = -1; }
  }
  let discordIdentity = null;
  // キーボード表示時に表示高さへ追従する（Android Chrome / アクティビティ内WebView）。
  // visualViewport の高さを CSS 変数に入れ、入力欄がキーボードに隠れず舞台が見えたままにする。
  let lastAppHeight = 0, fitQueued = false, viewportBaseHeight = 0;
  function fitVisualViewport() {
    const vv = window.visualViewport;
    if (!vv || fitQueued) return;
    fitQueued = true;
    // キーボードの開閉で resize/scroll が連続するので、描画のタイミングにまとめて高さを入れる
    requestAnimationFrame(() => {
      fitQueued = false;
      // アクティビティ内ではキーボード表示でiframe自体が縮み、innerHeightも
      // 同じだけ小さくなるため、差だけでは検出できない。これまでで一番大きい
      // 表示高さを基準にし、そこから大きく縮んだらキーボード表示とみなす。
      viewportBaseHeight = Math.max(viewportBaseHeight, vv.height);
      const keyboardOpen = vv.height < window.innerHeight - 120
        || vv.height < viewportBaseHeight - 120;
      // キーボードが出ている間は入力欄の下余白を無くす（通常時は少し上げる）
      $('chatPanel').classList.toggle('keyboard-open', keyboardOpen);
      // 切り捨てると画面下端に1px弱の隙間ができ、白い線に見えるので切り上げる
      const h = Math.ceil(vv.height);
      if (h === lastAppHeight) return;   // 変わっていないときは style を触らない
      lastAppHeight = h;
      document.documentElement.style.setProperty('--app-height', `${h}px`);
    });
  }
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', fitVisualViewport);
    window.visualViewport.addEventListener('scroll', fitVisualViewport);
    fitVisualViewport();
  }
  window.addEventListener('orientationchange', () => {
    viewportBaseHeight = 0;   // 向きが変わったら表示高さの基準を取り直す
    setTimeout(fitVisualViewport, 300);
  });
  // 入力欄にフォーカスすると、ブラウザが文書を動かして映像がずれる。部屋の画面の中では文書を動かさない
  window.addEventListener('scroll', () => { if (!$('room').hidden) window.scrollTo(0, 0); }, { passive: true });

  function scrollChatBottom(smooth = true) {
    const el = $('chatMsgs');
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
  }
  function chatNearBottom() {
    const el = $('chatMsgs');
    return el.scrollHeight - el.scrollTop - el.clientHeight < 60;
  }
  // ↓ ボタンは、一番下から離れているときだけ出す
  function updateChatDown() {
    const hide = chatNearBottom();
    if ($('chatDown').hidden !== hide) $('chatDown').hidden = hide;
  }
  $('chatMsgs').addEventListener('scroll', updateChatDown, { passive: true });
  // URLはクリックできるリンクにする（Discordと同じ青色）。
  // プレビューカードはサーバーが取得した分だけ後から付ける
  // リンク・カードのクリックでそのサイトへ飛ぶ。アクティビティ内は
  // iframe の制約で通常の遷移が効かないため、SDK の openExternalLink を使う
  // （Discord 側で確認ダイアログが出て、外部ブラウザで開く）。
  function openChatLink(url, event) {
    if (!/^https?:\/\//i.test(url || '')) return;
    if (inActivity && window.discordSdk && window.discordSdk.commands
        && window.discordSdk.commands.openExternalLink) {
      if (event) event.preventDefault();
      window.discordSdk.commands.openExternalLink({ url }).catch(() => {
        window.open(url, '_blank', 'noopener,noreferrer');
      });
    }
    // 通常ブラウザでは <a target="_blank"> の既定動作に任せる
  }
  const CHAT_URL_RE = /https?:\/\/[^\s<>"'、。）」』】]+/gi;
  function chatUrls(text) {
    const out = [];
    for (const m of String(text || '').matchAll(CHAT_URL_RE)) {
      let url = m[0].replace(/[.,;:!?…]+$/, '');
      while (url.endsWith(')') && (url.match(/\(/g) || []).length < (url.match(/\)/g) || []).length) url = url.slice(0, -1);
      if (url && !out.includes(url)) out.push(url);
    }
    return out;
  }
  const linkPreviewCache = new Map();
  let linkPreviewQueue = Promise.resolve();
  function loadLinkPreview(url, bodyEl) {
    if (!linkPreviewCache.has(url)) {
      linkPreviewCache.set(url, linkPreviewQueue = linkPreviewQueue.then(async () => {
        try {
          const r = await fetch(`api/link-preview?url=${encodeURIComponent(url)}`,
            { headers: authHeaders() });
          const j = r.ok ? await r.json() : null;
          return j && j.preview ? j.preview : null;
        } catch (_) { return null; }
      }));
    }
    linkPreviewCache.get(url).then(card => {
      if (!card || !bodyEl.isConnected || bodyEl.querySelector('.linkCard')) return;
      const a = document.createElement('a');
      a.className = 'linkCard'; a.href = card.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
      a.addEventListener('click', event => openChatLink(card.url, event));
      const site = document.createElement('div'); site.className = 'linkSite';
      site.textContent = card.site_name || '';
      const title = document.createElement('div'); title.className = 'linkTitle';
      title.textContent = card.title || card.url;
      a.append(site, title);
      if (card.description) {
        const desc = document.createElement('div'); desc.className = 'linkDesc';
        desc.textContent = card.description; a.appendChild(desc);
      }
      if (card.image && /^https?:\/\//.test(card.image)) {
        const img = document.createElement('img');
        img.className = 'linkImg'; img.loading = 'lazy'; img.alt = ''; img.src = card.image;
        img.onerror = () => img.remove();
        a.appendChild(img);
      }
      bodyEl.appendChild(a);
      if (chatNearBottom()) scrollChatBottom(false);
    });
  }
  // 句読点・括弧類の送り幅を詰めて、Discordアプリの折り返し位置に寄せる（試作v8と同じ）
  function appendChatText(el, text, plainOnly) {
    // Discordの見出し記法（# / ## / ###）は、本家と同じ大きい太字で出す。
    // 見出しでない行は今までどおり（リンク・カスタム絵文字・句読点詰め）。
    // 改行は \r や U+2028 でも切れるため、見出しの判定と同じ区切りで割る。
    // plainOnly の行は再帰しない（判定と割り方がずれると同じ文字列で呼び続けてしまう）。
    const rawAll = String(text || '');
    const lines = rawAll.split(/\r\n|\r|\n|\u2028|\u2029/);
    if (!plainOnly && lines.some(line => /^[#＃]{1,3}\s/.test(line))) {
      lines.forEach((line, i) => {
        if (i) el.appendChild(document.createTextNode('\n'));
        const m = /^([#＃]{1,3})\s+(.*)$/.exec(line);
        if (m) {
          const h = document.createElement('span');
          h.className = `chatHeading chatHeading${m[1].length}`;
          appendChatText(h, m[2]);
          el.appendChild(h);
        } else if (line) appendChatText(el, line, true);
      });
      return;
    }
    // Discord サーバーのカスタム絵文字 <:name:id> / <a:name:id> は画像で出す
    const raw = rawAll;
    const emojiRe = /<(a?):(\w{2,32}):(\d{5,25})>/g;
    let last = 0, m;
    const appendPlain = (chunk) => {
    for (const seg of chunk.split(/(https?:\/\/[^\s<>"'、。）」』】]+)/gi)) {
      if (/^https?:\/\//i.test(seg)) {
        let url = seg.replace(/[.,;:!?…]+$/, '');
        let tail = seg.slice(url.length);
        while (url.endsWith(')') && (url.match(/\(/g) || []).length < (url.match(/\)/g) || []).length) {
          tail = ')' + tail; url = url.slice(0, -1);
        }
        const a = document.createElement('a');
        a.className = 'chatLink'; a.href = url; a.target = '_blank';
        a.rel = 'noopener noreferrer'; a.textContent = url;
        a.addEventListener('click', event => openChatLink(url, event));
        el.appendChild(a);
        if (tail) el.appendChild(document.createTextNode(tail));
        continue;
      }
    for (const part of seg.split(/([、。！？：；」』）】〜・…])/)) {
      if (!part) continue;
      if (/^[、。！？：；」』）】〜・…]$/.test(part)) {
        const span = document.createElement('span');
        span.className = 'punc';
        span.textContent = part;
        el.appendChild(span);
      } else {
        el.appendChild(document.createTextNode(part));
      }
    }
    }
    };
    while ((m = emojiRe.exec(raw)) !== null) {
      if (m.index > last) appendPlain(raw.slice(last, m.index));
      const img = document.createElement('img');
      img.className = 'chatEmoji';
      img.src = `https://cdn.discordapp.com/emojis/${m[3]}.${m[1] ? 'gif' : 'png'}?size=48`;
      img.alt = `:${m[2]}:`;
      img.title = `:${m[2]}:`;
      img.loading = 'lazy';
      el.appendChild(img);
      last = m.index + m[0].length;
    }
    if (last < raw.length) appendPlain(raw.slice(last));
  }
  // batch のときはスクロール判定をしない（まとめて描く側が最後に1回だけ判定する）
  // frag があるときは、まとめて1回だけDOMへ入れる（履歴80件の描画を軽くする）
  function renderChatEntry(entry, batch = false, frag = null) {
    const seenKey = entry && entry.discord_id ? `d:${entry.discord_id}` : entry && entry.id;
    if (!entry || chatSeen.has(seenKey)) return;
    chatSeen.add(seenKey);
    chatSince = Math.max(chatSince, entry.id);
    chatCacheEntries.push({
      id: entry.id, discord_id: entry.discord_id || null, name: entry.name,
      text: entry.text, avatar: entry.avatar || null, color: entry.color || null,
      app: !!entry.app, at: entry.at, reply_to: entry.reply_to || null,
    });
    if (chatCacheEntries.length > 120) chatCacheEntries.splice(0, chatCacheEntries.length - 120);
    const near = batch ? false : chatNearBottom();
    const wrap = document.createElement('div');
    wrap.className = 'chatMsg';
    wrap._entry = entry;   // 長押しメニュー（返信・コピー）用
    const av = document.createElement('div');
    av.className = 'chatAv';
    if (entry.avatar && /^https:\/\/cdn\.discordapp\.com\//.test(entry.avatar)) {
      const img = document.createElement('img');
      img.loading = 'lazy';
      img.decoding = 'async';
      img.src = entry.avatar;
      img.alt = '';
      av.appendChild(img);
    } else {
      av.textContent = (entry.name || '参').slice(0, 1);
    }
    const body = document.createElement('div');
    body.className = 'chatBody';
    const nameRow = document.createElement('div');
    nameRow.className = 'chatName' + (entry.app ? '' : ' user');
    const nameText = document.createElement('span');
    nameText.textContent = entry.name || '参加者';
    if (entry.color) nameText.style.color = entry.color;
    nameRow.appendChild(nameText);
    if (entry.app) {
      const badge = document.createElement('span');
      badge.className = 'chatApp';
      badge.textContent = 'アプリ';
      nameRow.appendChild(badge);
    }
    const time = document.createElement('span');
    time.className = 'chatTime';
    const d = entry.at ? new Date(entry.at * 1000) : new Date();
    time.textContent = `${d.getHours()}:${String(d.getMinutes()).padStart(2, '0')}`;
    nameRow.appendChild(time);
    const textEl = document.createElement('div');
    textEl.className = 'chatText';
    appendChatText(textEl, entry.text || '');
    if (entry.reply_to && entry.reply_to.text) {
      const quote = document.createElement('div');
      quote.className = 'chatQuote';
      const qName = document.createElement('span');
      qName.className = 'chatQuoteName';
      qName.textContent = `@${entry.reply_to.name || '参加者'}`;
      const qText = document.createElement('span');
      qText.className = 'chatQuoteText';
      appendChatText(qText, entry.reply_to.text);
      quote.append(qName, qText);
      body.append(quote, nameRow, textEl);
    } else {
      body.append(nameRow, textEl);
    }
    wrap.append(av, body);
    const urls = chatUrls(entry.text || '');
    if (urls.length) loadLinkPreview(urls[0], body);
    const list = $('chatMsgs');
    (frag || list).appendChild(wrap);
    if (!frag) while (list.children.length > 120) list.firstChild.remove();
    if (batch) return;
    if (near) scrollChatBottom(true);   // 新着は滑らかに追う
    updateChatDown();
  }
  // 複数件をまとめて描く。スクロール判定は描く前に1回、スクロールは描いた後に1回だけ
  function renderChatEntries(entries, smooth) {
    if (!entries || !entries.length) return;
    const near = chatNearBottom();
    const frag = document.createDocumentFragment();
    for (const e of entries) renderChatEntry(e, true, frag);
    const list = $('chatMsgs');
    list.appendChild(frag);
    while (list.children.length > 120) list.firstChild.remove();
    if (near) scrollChatBottom(smooth);
    updateChatDown();
  }
  async function stageAction(body) {
    try {
      // 舞台操作は短めに打ち切る（クイズ開始がDiscord投稿待ちで固まらないように。
      // サーバー側もDiscord出題を後ろに回してすぐ返す）
      // クイズ開始だけは、1問目の音声生成が終わるまでサーバーが待つので長めに取る
      const r = await post('api/stage/action', { name: betaName, ...body }, null,
        body.action === 'quiz' ? 30000 : 12000);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) { statusEl.textContent = j.error || 'できませんでした'; showToast(j.error || 'できませんでした'); }
      if (j.chat) renderChatEntry(j.chat);
      if (j.reply_chat) renderChatEntry(j.reply_chat);
      if (j.id && j.sentences && !heard.has(j.id)) {
        heard.add(j.id);
        betaQueue.push({ sentences: j.sentences, crazy: !!j.crazy });
        drainBeta();
      }
      if (j.stage) updateStage(j.stage);   // 次のポーリングを待たずに舞台へ反映する
      if (j.superchat) superchatCard(j.superchat);
      if (j.scoin) updateScoin(j.scoin);
      if (r.ok) betaPoll();
      return j;
    } catch (_) {
      statusEl.textContent = '通信できませんでした';
      showToast('通信できませんでした');
      return {};
    }
  }
  // 入力がある間だけ青い送信ボタン、なければ絵文字アイコン（入れ替えは CSS のアニメーション）
  function updateChatTyping() {
    $('chatPill').classList.toggle('typing', !!$('chatText').value.trim());
  }
  let chatSending = false;
  const localReactions = [];   // 自分が浮かべた絵文字（配信分と二重に浮かべないため）
  // override があるときは絵文字パネルからの即送信（入力欄の中身はそのまま、入力中表示も出さない）
  async function sendChat(override) {
    const input = $('chatText');
    const text = (override || input.value).trim();
    if (!text) return;
    if (override) {
      // 絵文字は送信中でもタップを捨てない。まず自分の画面で即座に浮かべる
      // （配信は次のポーリングで届くため、それだけだと無反応に見える）。
      const m = /^<(a?):\w{2,32}:(\d{5,25})>$/.exec(text);
      floatReaction(m ? { url: `https://cdn.discordapp.com/emojis/${m[2]}.${m[1] ? 'gif' : 'png'}?size=64` }
                      : { emoji: text });
      localReactions.push({ emoji: text, at: Date.now() });
      if (localReactions.length > 20) localReactions.shift();
    } else if (chatSending) {
      showToast('送信中です。少し待ってくださいね〜');
      return;
    }
    if (!override) chatSending = true;
    if (!override) {
      input.value = '';
      updateChatTyping();
      setLocalTyping(true);   // 返事が来るまで「櫻井 が入力中...」を出す
    }
    noteBetaActivity();
    if (override) noteRecentEmoji(text);
    const replyTarget = override ? null : replyToEntry;
    try {
      const r = await post('api/beta/post', { text, name: betaName,
        reply_to_id: replyTarget ? replyTarget.id : null,
        reply_to_discord_id: replyTarget ? (replyTarget.discord_id || null) : null });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) {
        statusEl.textContent = j.error || '送れませんでした';
        if (!override) { showToast(j.error || '送れませんでした'); input.value = text; updateChatTyping(); }
        setLocalTyping(false);
        return;
      }
      if (!override) setReplyTo(null);   // 送れたら返信バーは閉じる
      if (!j.id) setLocalTyping(false);   // 返事が無い送信（共有しない分など）は入力中表示を残さない
      if (j.chat) renderChatEntry(j.chat);
      if (j.reply_chat) renderChatEntry(j.reply_chat);
      if (j.stage) updateStage(j.stage);
      if (j.superchat) superchatCard(j.superchat);
      if (j.scoin) updateScoin(j.scoin);
      if (j.id && !heard.has(j.id)) {
        heard.add(j.id);
        betaQueue.push({ sentences: j.sentences || [{ emotion: null, text: j.reply }], crazy: !!j.crazy });
        drainBeta();
      }
      showQuota(j);
      scrollChatBottom(true);
      betaPoll();   // 自分の発言と返事をチャット一覧にすぐ反映する（返事が来たら入力中表示も消える）
    } catch (_) {
      statusEl.textContent = '通信できませんでした';
      if (!override) { showToast('通信できませんでした'); input.value = text; updateChatTyping(); }
      setLocalTyping(false);
    } finally {
      if (!override) chatSending = false;
      if (!override && !emojiOpen) input.focus();   // 絵文字パネル表示中はキーボードを出さない
    }
  }
  $('chatText').addEventListener('input', updateChatTyping);
  $('chatText').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); sendChat(); }
  });
  $('chatText').addEventListener('focus', () => {
    closeEmojiPanel(false);   // 入力欄をタップしたらパネルを閉じてキーボードに戻る
    setTimeout(() => {
      fitVisualViewport();
      scrollChatBottom(true);
    }, 350);
  });
  // クリックイベント自体を override（絵文字）として渡すと text.trim() で例外になり無反応になる
  $('chatSend').onclick = () => sendChat();
  // タップで入力欄のフォーカスを奪わない（キーボードを下げない）
  $('chatSend').addEventListener('pointerdown', e => e.preventDefault());
  $('chatDown').onclick = () => scrollChatBottom(true);

  // ---- 返信と長押しメニュー（返信・テキストをコピー・最近使った絵文字） ----
  let replyToEntry = null;
  function setReplyTo(entry) {
    replyToEntry = entry || null;
    const bar = $('replyBar');
    bar.hidden = !replyToEntry;
    if (replyToEntry) {
      $('replyBarName').textContent = `${replyToEntry.name || '参加者'}に返信`;
      $('replyBarText').textContent = String(replyToEntry.text || '').slice(0, 80);
      $('chatText').focus();
    }
    syncBelowChat();
  }
  $('replyBarClose').onclick = () => setReplyTo(null);
  $('oogiriAnswerBar').onclick = () => {
    // お題メッセージへの返信として答える（お題がチャットに無いときは通常投稿でも回答になる）
    if (oogiriPromptChat) setReplyTo(oogiriPromptChat);
    else $('chatText').focus();
  };
  const RECENT_EMOJI_KEY = 'recentEmojisV1';
  const RECENT_EMOJI_DEFAULT = ['👍', '👏', '😂', '❤️', '🎉', '🤔', '👀'];
  function recentEmojis() {
    try {
      const list = JSON.parse(localStorage.getItem(RECENT_EMOJI_KEY) || '[]');
      if (Array.isArray(list) && list.length) return list.slice(0, 7);
    } catch (_) {}
    return [...RECENT_EMOJI_DEFAULT];
  }
  function noteRecentEmoji(emoji) {
    if (!emoji) return;
    const list = [emoji, ...recentEmojis().filter(e => e !== emoji)].slice(0, 7);
    try { localStorage.setItem(RECENT_EMOJI_KEY, JSON.stringify(list)); } catch (_) {}
  }
  let msgSheetEntry = null;
  function closeMsgSheet() {
    $('msgSheet').hidden = true;
    $('msgSheetBackdrop').hidden = true;
    msgSheetEntry = null;
  }
  function openMsgSheet(entry) {
    msgSheetEntry = entry;
    const row = $('msgSheetEmojis');
    row.textContent = '';
    for (const emoji of recentEmojis()) {
      const b = document.createElement('button');
      b.type = 'button';
      const m = /^<(a?):\w{2,32}:(\d{5,25})>$/.exec(emoji);
      if (m) {
        const img = document.createElement('img');
        img.src = `https://cdn.discordapp.com/emojis/${m[2]}.${m[1] ? 'gif' : 'png'}?size=64`;
        img.alt = emoji;
        b.appendChild(img);
      } else {
        b.textContent = emoji;
      }
      b.setAttribute('aria-label', emoji);
      b.onclick = () => { closeMsgSheet(); sendChat(emoji); };
      row.appendChild(b);
    }
    $('msgSheetBackdrop').hidden = false;
    $('msgSheet').hidden = false;
  }
  $('msgSheetBackdrop').onclick = closeMsgSheet;
  $('msgSheetReply').onclick = () => {
    const entry = msgSheetEntry;
    closeMsgSheet();
    if (entry) setReplyTo(entry);
  };
  $('msgSheetCopy').onclick = async () => {
    const text = msgSheetEntry ? String(msgSheetEntry.text || '') : '';
    closeMsgSheet();
    try {
      await navigator.clipboard.writeText(text);
      showToast('コピーしました');
    } catch (_) {
      showToast('コピーできませんでした');
    }
  };
  // 長押しでメニューを出す。スクロールし始めたら取り消す
  let pressTimer = null, pressStart = null, pressEl = null;
  function cancelPress() {
    clearTimeout(pressTimer);
    pressTimer = null; pressStart = null;
    if (pressEl) pressEl.classList.remove('pressing');
    pressEl = null;
  }
  $('chatMsgs').addEventListener('pointerdown', e => {
    const wrap = e.target.closest ? e.target.closest('.chatMsg') : null;
    if (!wrap || !wrap._entry) return;
    cancelPress();
    pressEl = wrap;
    pressStart = { x: e.clientX, y: e.clientY };
    pressTimer = setTimeout(() => {
      wrap.classList.add('pressing');
      if (navigator.vibrate) navigator.vibrate(10);
      openMsgSheet(wrap._entry);
      setTimeout(() => wrap.classList.remove('pressing'), 200);
    }, 450);
  });
  $('chatMsgs').addEventListener('pointermove', e => {
    if (!pressStart) return;
    if (Math.abs(e.clientX - pressStart.x) > 10 || Math.abs(e.clientY - pressStart.y) > 10) cancelPress();
  }, { passive: true });
  for (const ev of ['pointerup', 'pointercancel', 'pointerleave']) {
    $('chatMsgs').addEventListener(ev, cancelPress);
  }
  $('chatMsgs').addEventListener('contextmenu', e => {
    if (e.target.closest && e.target.closest('.chatMsg')) e.preventDefault();
  });

  // ---- 絵文字パネル：入力バーの下からスライドアップするボトムシート ----
  // タップした絵文字をそのまま送信する（絵文字1文字なのでリアクションとして数える）
  const EMOJIS = ['👍', '👏', '🎉', '😂', '❤️', '😀', '😁', '🤣', '😊', '😍', '😎', '🤔',
    '😴', '😭', '😡', '🥳', '🤯', '👀', '🙏', '💪', '🔥', '✨', '⭐', '💯',
    '🎵', '🍺', '🍣', '🍜', '🐱', '🐶', '🌸', '☀️', '🌙', '⚡', '💡', '📌',
    '✅', '❌', '💤', '💢', '💦', '🎤', '🎮', '📱', '💻', '🐛', '🚀', '🎂'];
  let emojiOpen = false, emojiHeight = 300, emojiBuilt = false;
  // 入力中表示と絵文字パネルの分だけ、↓ボタンと＋メニューを上へずらす
  function syncBelowChat() {
    // パネルは max-height:70% で頭打ちになるので、実際に見える高さで合わせる
    const panelH = emojiOpen ? Math.min(emojiHeight, $('chatPanel').clientHeight * 0.7) : 0;
    $('chatPanel').style.setProperty('--below-chat', `${panelH + (typingShownName ? 24 : 0)}px`);
  }
  let serverEmojisLoaded = false;
  async function loadServerEmojis() {
    if (serverEmojisLoaded) return;
    serverEmojisLoaded = true;
    try {
      const r = await fetchTimeout('api/emojis', { headers: authHeaders() }, 10000);
      if (!r.ok) return;
      const list = (await r.json()).emojis || [];
      if (!list.length) return;
      const grid = $('emojiGrid');
      const frag = document.createDocumentFragment();
      const label = document.createElement('div');
      label.className = 'emojiSection';
      label.textContent = 'サーバーの絵文字';
      frag.appendChild(label);
      for (const e of list) {
        const b = document.createElement('button');
        b.type = 'button';
        b.dataset.emoji = e.code;
        b.setAttribute('aria-label', `:${e.name}:`);
        b.title = `:${e.name}:`;
        const img = document.createElement('img');
        img.className = 'emojiImg';
        img.src = e.url;
        img.alt = `:${e.name}:`;
        img.loading = 'lazy';
        img.decoding = 'async';
        b.appendChild(img);
        frag.appendChild(b);
      }
      const label2 = document.createElement('div');
      label2.className = 'emojiSection';
      label2.textContent = '絵文字';
      frag.appendChild(label2);
      grid.prepend(frag);
    } catch (_) { /* サーバー絵文字なしで動く */ }
  }
  function buildEmojiGrid() {
    if (emojiBuilt) return;
    emojiBuilt = true;
    loadServerEmojis();
    const grid = $('emojiGrid');
    const frag = document.createDocumentFragment();
    for (const emoji of EMOJIS) {
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = emoji;
      b.dataset.emoji = emoji;
      b.setAttribute('aria-label', emoji);
      frag.appendChild(b);
    }
    grid.appendChild(frag);
  }
  function openEmojiPanel() {
    buildEmojiGrid();
    $('plusMenu').hidden = true;   // ＋メニューとは排他
    const near = chatNearBottom();
    emojiOpen = true;
    const panel = $('emojiPanel');
    panel.classList.add('open');
    panel.style.height = `${emojiHeight}px`;
    panel.setAttribute('aria-hidden', 'false');
    $('chatReact').setAttribute('aria-expanded', 'true');
    $('chatText').blur();   // キーボードを閉じて、その場所にパネルを出す
    syncBelowChat();
    if (near) setTimeout(() => scrollChatBottom(true), 300);   // 押し上がったあとも一番下を見せる
  }
  function closeEmojiPanel(refocus) {
    if (!emojiOpen) return;
    emojiOpen = false;
    const panel = $('emojiPanel');
    panel.classList.remove('open');
    panel.style.height = '0px';
    panel.setAttribute('aria-hidden', 'true');
    $('chatReact').setAttribute('aria-expanded', 'false');
    syncBelowChat();
    if (refocus) $('chatText').focus();   // 閉じたらキーボードに戻る
  }
  // ＋ボタンやメニューをタップしても入力欄のフォーカスを奪わない。
  // フォーカスが移るとキーボードが下がってしまうため、pointerdown で止める
  // （click はそのまま届く）。
  let plusMenuWasFocused = false;
  $('chatPlus').addEventListener('pointerdown', e => {
    plusMenuWasFocused = document.activeElement === $('chatText');
    e.preventDefault();
  });
  $('plusMenu').addEventListener('pointerdown', e => e.preventDefault());
  $('chatPlus').onclick = e => {
    e.stopPropagation();
    closeEmojiPanel(false);   // ＋メニューとは排他
    $('plusMenu').hidden = !$('plusMenu').hidden;
    if (plusMenuWasFocused) $('chatText').focus();   // キーボードを開いたままにする
  };
  $('chatReact').onclick = e => {
    e.stopPropagation();
    if (emojiOpen) closeEmojiPanel(true);
    else openEmojiPanel();
  };
  document.addEventListener('click', e => {
    if (!$('plusMenu').contains(e.target)) $('plusMenu').hidden = true;
    if (!$('scoinPanel').contains(e.target)
        && !(e.target.closest && e.target.closest('[data-act="scoin"]'))) {
      $('scoinPanel').hidden = true;
    }
    // パネルの外（チャットなど）をタップしたら閉じる。入力欄・絵文字ボタン・＋ボタンはそれぞれの処理に任せる
    if (emojiOpen && !$('emojiPanel').contains(e.target) && !$('chatInputBar').contains(e.target)) closeEmojiPanel(false);
  });
  $('emojiGrid').addEventListener('click', e => {
    // サーバー絵文字はボタンの中の img がタップ対象になる。e.target だけ見ると
    // dataset が無くて何も起きないので、closest でボタンを拾う
    const btn = e.target.closest ? e.target.closest('[data-emoji]') : null;
    const emoji = btn && btn.dataset.emoji;
    if (!emoji) return;
    sendChat(emoji);   // 押しただけで送信（パネルは開いたまま、続けて送れる）
  });
  // ドラッグハンドルで高さを変える（180〜420px）。小さく引いたら閉じてキーボードに戻る
  (() => {
    const handle = $('emojiHandle');
    const panel = $('emojiPanel');
    let startY = 0, startH = 0, curH = 0, dragging = false;
    handle.addEventListener('pointerdown', e => {
      if (!emojiOpen) return;
      dragging = true;
      startY = e.clientY;
      startH = emojiHeight;
      curH = emojiHeight;
      panel.classList.add('dragging');
      $('chatDown').style.transition = 'none';   // ↓ボタンもドラッグに遅れず付いてくるように
      try { handle.setPointerCapture(e.pointerId); } catch (_) {}
      e.preventDefault();
    });
    handle.addEventListener('pointermove', e => {
      if (!dragging) return;
      curH = Math.max(0, Math.min(460, startH + (startY - e.clientY)));
      panel.style.height = `${curH}px`;
      $('chatPanel').style.setProperty('--below-chat', `${curH + (typingShownName ? 24 : 0)}px`);
    });
    const endDrag = () => {
      if (!dragging) return;
      dragging = false;
      panel.classList.remove('dragging');
      $('chatDown').style.transition = '';
      if (curH < 140) { closeEmojiPanel(true); return; }
      emojiHeight = Math.max(180, Math.min(420, Math.round(curH)));
      panel.style.height = `${emojiHeight}px`;
      syncBelowChat();
    };
    handle.addEventListener('pointerup', endDrag);
    handle.addEventListener('pointercancel', endDrag);
  })();
  $('plusMenu').addEventListener('click', async e => {
    // アイコン（svg）部分がタップ対象になるので closest でボタンを拾う
    const btn = e.target.closest ? e.target.closest('[data-act]') : null;
    const act = btn && btn.dataset.act;
    if (!act) return;
    $('plusMenu').hidden = true;
    const refocusChat = () => { if (plusMenuWasFocused && betaOn) $('chatText').focus(); };
    if (act === 'topic') { stageAction({ action: 'topic' }); refocusChat(); }
    else if (act === 'quiz') { stageAction({ action: 'quiz' }); refocusChat(); }
    else if (act === 'oogiri') { stageAction({ action: 'oogiri' }); refocusChat(); }
    else if (act === 'superchat') {
      const amount = prompt('スパチャの金額（0〜50000、実際の決済はありません）', '500');
      refocusChat();
      if (amount !== null) stageAction({ action: 'superchat', amount: amount.trim() });
    } else if (act === 'vote') {
      const question = prompt('投票の質問', '次に何する？');
      if (!question) { refocusChat(); return; }
      const options = prompt('選択肢を「/」で区切ってください', 'ラーメン/踊る/寝る/狂う');
      refocusChat();
      if (!options) return;
      stageAction({ action: 'poll', question, options: options.split('/').map(o => o.trim()).filter(Boolean) });
    } else if (act === 'scoin') {
      $('scoinPanel').hidden = false;
      renderScoinPanel();
      stageAction({ action: 'scoin_me' });   // 最新の残高・履歴・ランキングを取り直す
      refocusChat();
    } else if (act === 'settings') {
      openSettings();
    } else if (act === 'logout') {
      try { await post('api/auth/logout', {}); } catch (_) {}
      clearRememberToken();
      clearChatCache();
      try { localStorage.removeItem('betaOn'); } catch (_) {}
      location.reload();
    } else if (act === 'normal') {
      $('room').classList.remove('show-settings');
      setBeta(false);
    }
  });
  $('scoinClose').onclick = () => { $('scoinPanel').hidden = true; };
  $('scoinPanel').addEventListener('pointerdown', e => e.preventDefault());
  $('scoinPanel').addEventListener('click', async e => {
    const sc = e.target.closest ? e.target.closest('[data-scoin-superchat]') : null;
    if (sc) {
      const j = await stageAction({ action: 'superchat_scoin',
        amount: Number(sc.dataset.scoinSuperchat) });
      if (j && j.ok) { $('scoinPanel').hidden = true; showToast('S-coinスパチャを送りましたよ〜'); }
    }
  });
  // クイズの選択肢を押して答える（β版のみ）
  document.querySelectorAll('.quizOption').forEach((el, i) => {
    el.addEventListener('click', async () => {
      if (!betaOn || !quizOn || myQuizChoice !== null) return;
      myQuizChoice = i;   // 自分の選択はすぐ黄色く光らせる（選び直しはできない）
      playQuizSound('select');
      if (quizView) renderQuiz(quizView.meta, null);
      const j = await stageAction({ action: 'quiz_answer', index: i });
      if (!j || j.selected !== i) {   // 受け付けられなかったら戻す
        myQuizChoice = null;
        if (quizView && quizOn) renderQuiz(quizView.meta, null);
        if (j && j.error) showToast(j.error);
      }
    });
  });
  let pollShownKey = null;
  function renderPoll(poll) {
    const card = $('pollCard');
    if (!poll) {
      if (pollShownKey !== null || !card.hidden) { card.hidden = true; pollShownKey = null; }
      return;
    }
    const key = `${poll.q}|${(poll.counts || []).join(',')}`;
    if (key === pollShownKey && !card.hidden) return;
    pollShownKey = key;
    card.textContent = '';
    const h = document.createElement('h4');
    h.textContent = `投票：${poll.q}`;
    card.appendChild(h);
    const total = (poll.counts || []).reduce((a, b) => a + b, 0);
    (poll.options || []).forEach((option, i) => {
      const btn = document.createElement('button');
      const bar = document.createElement('i');
      bar.style.width = total ? `${Math.round((poll.counts[i] || 0) / total * 100)}%` : '0';
      const label = document.createElement('span');
      label.textContent = `${option} ${poll.counts[i] || 0}票`;
      btn.append(bar, label);
      btn.onclick = async () => {
        const j = await stageAction({ action: 'poll_vote', index: i });
        if (j.poll) renderPoll(j.poll);
      };
      card.appendChild(btn);
    });
    card.hidden = false;
  }
  // 字幕は1行を長めに（約24字）取り、文の切れ目で詰める。長い時は新しい方の3行だけ出す
  function showSubtitle(text) {
    const el = $('subtitle');
    if (!betaOn || !$('subtitleSwitch').checked || !text) { el.hidden = true; return; }
    const MAX = 24;
    const lines = [];
    let line = '';
    for (const part of String(text).split(/(?<=[。！？!?、])/)) {
      let s = part.trim();
      while (s.length > MAX) {
        if (line) { lines.push(line); line = ''; }
        lines.push(s.slice(0, MAX)); s = s.slice(MAX);
      }
      if (!s) continue;
      if (line && line.length + s.length > MAX) { lines.push(line); line = s; }
      else line += s;
    }
    if (line) lines.push(line);
    el.textContent = lines.slice(-3).join('\n');
    el.hidden = false;
  }
  // 設定を開く前のキーボード状態を覚えて、閉じたら元に戻す。
  // 設定内のボタンやスイッチをタップしても入力欄のフォーカスを奪わない
  // （テキスト入力欄だけは、その欄へ入力できるようフォーカスを許す）。
  let settingsWasFocused = false;
  function openSettings() {
    settingsWasFocused = plusMenuWasFocused || document.activeElement === $('chatText');
    $('room').classList.add('show-settings');
    if (settingsWasFocused && betaOn) $('chatText').focus();   // キーボードを開いたままにする
  }
  function closeSettings() {
    if (!$('room').classList.contains('show-settings')) return;
    $('room').classList.remove('show-settings');
    if (settingsWasFocused && betaOn) $('chatText').focus();   // 開く前の状態に戻す
    settingsWasFocused = false;
  }
  $('ui').addEventListener('pointerdown', e => {
    if (!$('room').classList.contains('show-settings')) return;
    const t = e.target;
    if (t.closest && t.closest('input[type=text], input[type=password], textarea, select')) return;
    if (t.closest && t.closest('button, .switch, summary, .btn')) e.preventDefault();
  });
  $('settingsClose').onclick = closeSettings;
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    closeSettings();
    closeEmojiPanel(true);
  });
  $('subtitleSwitch').onchange = e => { if (!e.target.checked) $('subtitle').hidden = true; };
  $('quizSoundSwitch').checked = quizSoundOn;
  $('quizSoundSwitch').onchange = e => {
    quizSoundOn = e.target.checked;
    saveSwitch('quizSoundOn', quizSoundOn);
    if (!quizSoundOn) stopQuizSounds();
  };


  // 声入力はデフォルトでオン、手入力はデフォルトでオフ（それぞれ、この画面で切り替えられる）
  let voiceOn = loadSwitch('voiceOn', true);
  let textOn = loadSwitch('textOn', false);
  $('voiceSwitch').checked = voiceOn;
  $('textSwitch').checked = textOn;
  $('textRow').hidden = !textOn;
  $('textSwitch').onchange = e => { textOn = e.target.checked; saveSwitch('textOn', textOn); $('textRow').hidden = !textOn; };
  $('voiceSwitch').onchange = e => {
    voiceOn = e.target.checked;
    saveSwitch('voiceOn', voiceOn);
    if (voiceOn) beginListening();
    else { listening = false; stopRec(); statusEl.textContent = ''; }
  };


  // ---- Canvas合成PiP（試作）：スマホでも弾幕・クイズ・大喜利まで小窓に入れる ----
  // 映像＋重ね表示をCanvasに描き直し、captureStream → 隠し動画 → PiP に出す。
  // 弾幕は Danmaku（weizhenye/Danmaku）のcanvasエンジンで描いたレイヤーを合成する。
  // 通常表示の弾幕（CommentCoreLibrary）はそのまま。音声は今まで通り元の再生系から出す。
  // 入るもの: 映像（待機/会話/言葉/クイズ動画・静止画像）、大喜利背景＋お題、クイズの問題＋4択＋正解＋解説、弾幕。
  // 入らないもの: 狂気ゲージ、リアクション、スパチャ、字幕（現行DOMにも字幕表示はない）。
  const CP_W = 960, CP_H = 540;   // スマホの負荷を考えて 960x540（小窓表示には十分）
  let cpCanvas = null, cpCtx = null, cpVideo = null, cpStream = null, cpTimer = null;
  let cpDanmaku = null, cpDanmakuBox = null, cpOn = false;

  function ensureCanvasPipParts() {
    if (cpCanvas) return;
    cpCanvas = document.createElement('canvas');
    cpCanvas.width = CP_W; cpCanvas.height = CP_H;
    cpCtx = cpCanvas.getContext('2d');
    // Danmaku の舞台置き場（画面外。display:none だと大きさが取れないので置くだけ置く）
    cpDanmakuBox = document.createElement('div');
    cpDanmakuBox.style.cssText = `position:fixed;left:-9999px;top:0;width:${CP_W}px;height:${CP_H}px;overflow:hidden;pointer-events:none`;
    document.body.appendChild(cpDanmakuBox);
    cpVideo = document.createElement('video');
    cpVideo.muted = true; cpVideo.playsInline = true;
    cpVideo.style.cssText = 'position:fixed;left:-9999px;top:0;width:2px;height:2px;opacity:0;pointer-events:none';
    document.body.appendChild(cpVideo);
    cpVideo.addEventListener('leavepictureinpicture', stopCanvasPip);
  }
  function ensureCanvasDanmaku() {
    if (cpDanmaku || !window.Danmaku) return cpDanmaku;
    try {
      cpDanmaku = new window.Danmaku({ container: cpDanmakuBox, engine: 'canvas', speed: 220 });   // ニコニコ寄りに約5秒で流れる速さ
    } catch (_) { cpDanmaku = null; }   // 読めなければ弾幕なしで合成を続ける
    return cpDanmaku;
  }
  function emitCanvasComment(text, style) {
    if (!cpOn) return;
    const dm = ensureCanvasDanmaku();
    if (!dm) return;
    const nico = style || { color: '#FFFFFF', size: 'medium', position: 'naka' };
    const fontSize = Math.round(34 * (NICO_SIZE_RATIO[nico.size] || 1));
    const mode = { naka: 'rtl', ue: 'top', shita: 'bottom' }[nico.position] || 'rtl';
    try {
      dm.emit({ text, mode,
        style: { font: `700 ${fontSize}px sans-serif`, fillStyle: nico.color,
                 strokeStyle: nico.color.toUpperCase() === '#000000' ? '#ffffff' : '#000000',
                 lineWidth: 4 } });
    } catch (_) {}
  }
  // 画像・動画を、縦横比を保って枠いっぱい（contain）／枠を覆う（cover）形で描く
  function drawFitted(el, iw, ih, cover) {
    if (!iw || !ih) return;
    const scale = cover ? Math.max(CP_W / iw, CP_H / ih) : Math.min(CP_W / iw, CP_H / ih);
    const w = iw * scale, h = ih * scale;
    try { cpCtx.drawImage(el, (CP_W - w) / 2, (CP_H - h) / 2, w, h); } catch (_) {}
  }
  function wrapLines(text, maxWidth) {
    const lines = [];
    for (const para of String(text || '').split('\n')) {
      let line = '';
      for (const ch of para) {
        if (line && cpCtx.measureText(line + ch).width > maxWidth) { lines.push(line); line = ch; }
        else line += ch;
      }
      lines.push(line);
    }
    return lines;
  }
  // ミリオネア風の青いバー（六角形＋グラデーション＋水色の枠と横線）
  function drawQuizBar(x, y, w, h, state) {   // state: 'correct' 緑 / 'wrong' 赤 / 'selected' 黄 / null 青
    const cut = h * 0.55;
    const grad = cpCtx.createLinearGradient(0, y, 0, y + h);
    const stops = { correct: ['#2fae4e', '#14702e', '#0a4a1e'], wrong: ['#c62828', '#7f1414', '#4d0a0a'],
      selected: ['#d9a514', '#8a6408', '#5c4304'] }[state] || ['#1a3fae', '#0a1e6e', '#06124a'];
    grad.addColorStop(0, stops[0]); grad.addColorStop(.5, stops[1]); grad.addColorStop(1, stops[2]);
    cpCtx.beginPath();
    cpCtx.moveTo(x + cut, y); cpCtx.lineTo(x + w - cut, y); cpCtx.lineTo(x + w, y + h / 2);
    cpCtx.lineTo(x + w - cut, y + h); cpCtx.lineTo(x + cut, y + h); cpCtx.lineTo(x, y + h / 2);
    cpCtx.closePath();
    cpCtx.fillStyle = grad; cpCtx.fill();
    cpCtx.strokeStyle = { correct: '#8dffab', wrong: '#ff8a80', selected: '#ffe27a' }[state] || '#5db9ff'; cpCtx.lineWidth = 3; cpCtx.stroke();
    cpCtx.strokeStyle = '#5db9ff'; cpCtx.lineWidth = 3;
    cpCtx.beginPath();
    cpCtx.moveTo(Math.max(0, x - 46), y + h / 2); cpCtx.lineTo(x, y + h / 2);
    cpCtx.moveTo(x + w, y + h / 2); cpCtx.lineTo(Math.min(CP_W, x + w + 46), y + h / 2);
    cpCtx.stroke();
  }
  function drawQuizCanvas() {
    if (!quizView || $('quizOverlay').hidden) return;
    const { meta, answer } = quizView;
    const bw = CP_W * 0.88, bx = (CP_W - bw) / 2;
    cpCtx.textBaseline = 'middle';
    // 問題バー
    cpCtx.font = '700 25px sans-serif';
    const qLines = wrapLines(meta.q || '', bw * 0.82).slice(0, 2);
    const qH = Math.max(46, qLines.length * 32 + 18);
    // 選択肢バー（2列×2行）
    const ow = (bw - 22) / 2;
    // 選択肢は必ず1行。長い文は文字を小さくして収める
    const optFont = [0, 1, 2, 3].map(i => {
      let size = 20;
      cpCtx.font = `700 ${size}px sans-serif`;
      while (size > 10 && cpCtx.measureText((meta.options || [])[i] || '').width > ow * 0.68) {
        size -= 1; cpCtx.font = `700 ${size}px sans-serif`;
      }
      return size;
    });
    const optLines = [0, 1, 2, 3].map(i => [(meta.options || [])[i] || '']);
    const oH = Math.max(40, Math.max(...optLines.map(l => l.length)) * 26 + 14);
    const why = (answer != null && meta.why) ? `解説：${meta.why}` : '';
    cpCtx.font = '700 18px sans-serif';
    const whyLines = why ? wrapLines(why, bw * 0.9) : [];
    const whyH = whyLines.length ? whyLines.length * 24 + 6 : 0;
    let y = CP_H - CP_H * 0.035 - (qH + 10 + oH * 2 + 8 + whyH);
    drawQuizBar(bx, y, bw, qH, null);
    cpCtx.fillStyle = '#fff'; cpCtx.textAlign = 'center'; cpCtx.font = '700 25px sans-serif';
    qLines.forEach((ln, i) => cpCtx.fillText(ln, CP_W / 2, y + qH / 2 + (i - (qLines.length - 1) / 2) * 32));
    y += qH + 10;
    const labels = ['A:', 'B:', 'C:', 'D:'];
    for (let i = 0; i < 4; i++) {
      const ox = bx + (i % 2) * (ow + 22), oy = y + Math.floor(i / 2) * (oH + 8);
      drawQuizBar(ox, oy, ow, oH, answer != null ? (answer === i ? 'correct' : 'wrong') : (myQuizChoice === i ? 'selected' : null));
      cpCtx.textAlign = 'left'; cpCtx.font = `700 ${optFont[i]}px sans-serif`;
      cpCtx.fillStyle = '#ffb84d';
      cpCtx.fillText(labels[i], ox + ow * 0.14, oy + oH / 2);
      cpCtx.fillStyle = '#fff';
      optLines[i].forEach((ln, j) =>
        cpCtx.fillText(ln, ox + ow * 0.14 + 34, oy + oH / 2 + (j - (optLines[i].length - 1) / 2) * 26));
      // 右下の小さい丸（選択中は出さず、発表時は選んだ全員を速さ順に。最大10＋…）
      const people = answer != null
        ? (Array.isArray(meta.choices) ? meta.choices[i] || [] : [])
        : [];
      const shown = people.slice(0, QUIZ_PICK_MAX);
      const r = 13, step = 18;
      const totalW = shown.length ? r * 2 + (shown.length - 1) * step +
        (people.length > QUIZ_PICK_MAX ? step : 0) : 0;
      let px = ox + ow - ow * 0.06 - totalW + r;
      const py = oy + oH - 2;
      cpCtx.font = '700 13px sans-serif'; cpCtx.textAlign = 'center';
      const drawPick = label => {
        cpCtx.beginPath(); cpCtx.arc(px, py, r, 0, Math.PI * 2);
        cpCtx.fillStyle = '#3a3d46'; cpCtx.fill();
        cpCtx.strokeStyle = '#fff'; cpCtx.lineWidth = 2; cpCtx.stroke();
        cpCtx.fillStyle = '#fff'; cpCtx.fillText(label, px, py + 1);
        px += step;
      };
      shown.forEach(person => drawPick([...(person.name || '参')][0]));
      if (people.length > QUIZ_PICK_MAX) drawPick('…');
    }
    y += oH * 2 + 8;
    if (whyLines.length) {
      cpCtx.textAlign = 'center'; cpCtx.font = '700 18px sans-serif';
      cpCtx.shadowColor = '#000'; cpCtx.shadowBlur = 4; cpCtx.fillStyle = '#fff';
      whyLines.forEach((ln, i) => cpCtx.fillText(ln, CP_W / 2, y + 12 + i * 24));
      cpCtx.shadowBlur = 0;
    }
  }
  function drawOogiriCanvas() {
    const bg = $('oogiriBg');
    cpCtx.fillStyle = '#111'; cpCtx.fillRect(0, 0, CP_W, CP_H);
    if (bg && bg.naturalWidth) drawFitted(bg, bg.naturalWidth, bg.naturalHeight, true);
    cpCtx.textAlign = 'center'; cpCtx.textBaseline = 'middle';
    cpCtx.fillStyle = '#5a4614'; cpCtx.font = '700 26px sans-serif';
    cpCtx.fillText('お題', CP_W / 2, CP_H * 0.178);
    cpCtx.fillStyle = '#1a1a1a'; cpCtx.font = '700 32px sans-serif';
    const lines = wrapLines($('oogiriPrompt').textContent || '', CP_W * 0.54);
    lines.forEach((ln, i) => cpCtx.fillText(ln, CP_W / 2, CP_H * 0.255 + 24 + i * 46));
    const result = $('oogiriResult');
    if (result && !result.hidden && result.textContent) {
      cpCtx.font = '700 22px sans-serif';
      const rLines = wrapLines(result.textContent, CP_W * 0.72).slice(0, 5);
      const boxH = rLines.length * 32 + 28, boxY = CP_H - boxH - 28;
      cpCtx.fillStyle = 'rgba(20,16,8,.88)';
      cpCtx.beginPath(); cpCtx.roundRect(CP_W * 0.1, boxY, CP_W * 0.8, boxH, 16); cpCtx.fill();
      cpCtx.strokeStyle = '#d9a514'; cpCtx.lineWidth = 2; cpCtx.stroke();
      cpCtx.fillStyle = '#fff';
      rLines.forEach((ln, i) => cpCtx.fillText(ln, CP_W / 2, boxY + 30 + i * 32));
    }
  }
  function drawQuizScoreboardCanvas() {
    const board = quizScoreboardView;
    if (!board || $('quizScoreboard').hidden) return;
    // 舞台全体を深い青で覆い、金の差し色のカードで順位を出す（DOM版と同じ見立て）
    const grad = cpCtx.createLinearGradient(0, 0, 0, CP_H);
    grad.addColorStop(0, '#0a1e6e'); grad.addColorStop(1, '#030a2e');
    cpCtx.fillStyle = grad; cpCtx.fillRect(0, 0, CP_W, CP_H);
    cpCtx.textAlign = 'center'; cpCtx.textBaseline = 'middle';
    cpCtx.fillStyle = '#ffd75e'; cpCtx.font = '800 34px sans-serif';
    cpCtx.fillText(board.final ? '最終ランキング' : `${board.question_no}/${board.total_questions}`, CP_W / 2, 52);
    const rows = (board.ranking || []).slice(0, 4);
    const rowH = Math.min(58, (CP_H - 110) / Math.max(rows.length, 1));
    rows.forEach((row, i) => {
      const y = 92 + i * rowH, x = CP_W * 0.14, w = CP_W * 0.72;
      drawQuizBar(x, y, w, rowH - 8, null);
      cpCtx.font = '800 22px sans-serif'; cpCtx.textAlign = 'left';
      cpCtx.fillStyle = '#fff';
      cpCtx.fillText(`${row.rank}位`, x + 54, y + (rowH - 8) / 2);
      cpCtx.fillStyle = '#fff';
      cpCtx.fillText(row.name || '参加者', x + 130, y + (rowH - 8) / 2);
      cpCtx.textAlign = 'right';
      if (row.gained) {
        cpCtx.fillStyle = '#fff';
        cpCtx.fillText(`+${row.gained}`, x + w - 150, y + (rowH - 8) / 2);
      }
      cpCtx.fillStyle = '#fff';
      cpCtx.fillText(`${row.score}点`, x + w - 54, y + (rowH - 8) / 2);
    });
  }
  function drawCanvasFrame() {
    cpCtx.fillStyle = '#000'; cpCtx.fillRect(0, 0, CP_W, CP_H);
    if (!$('quizScoreboard').hidden) {
      drawQuizScoreboardCanvas();
    } else if (!$('oogiriOverlay').hidden) {
      drawOogiriCanvas();
    } else {
      // いま映っているもの（動画＞待機動画＞話している時の画像＞待機画像）
      const v = [cur, idleFront, idleBack].find(x => x && x.classList.contains('on') && x.readyState >= 2);
      if (v) drawFitted(v, v.videoWidth, v.videoHeight, false);
      else if (!talkPic.hidden && talkPic.naturalWidth) drawFitted(talkPic, talkPic.naturalWidth, talkPic.naturalHeight, false);
      else if (!pic.hidden && pic.naturalWidth && !pic.dataset.broken) drawFitted(pic, pic.naturalWidth, pic.naturalHeight, false);
      drawQuizCanvas();
    }
    // 弾幕レイヤー（Danmaku の canvas）を一番上に重ねる
    if (commentOn && cpDanmakuBox) {
      const layer = cpDanmakuBox.querySelector('canvas');
      if (layer) { try { cpCtx.drawImage(layer, 0, 0, CP_W, CP_H); } catch (_) {} }
    }
  }
  async function openCanvasPip() {
    if (cpOn) { statusEl.textContent = "映像は小窓に出しています"; return true; }
    ensureCanvasPipParts();
    if (!cpCanvas.captureStream || !cpVideo.requestPictureInPicture) return false;
    try { await ensureDanmakuLib(); } catch (_) { /* 読めなければ弾幕なしで合成を続ける */ }
    try {
      ensureCanvasDanmaku();
      if (cpDanmaku) { try { cpDanmaku.show(); } catch (_) {} }
      drawCanvasFrame();
      cpStream = cpCanvas.captureStream(30);
      cpVideo.srcObject = cpStream;
      await cpVideo.play();
      await cpVideo.requestPictureInPicture();
    } catch (_) {
      stopCanvasPip();
      return false;   // だめなら従来の動画だけPiPに落とす
    }
    cpOn = true;
    // requestAnimationFrame はページが隠れると止まるので、setInterval で描き続ける。
    // （背面では間隔が伸びることがあるが、映像が完全に固まるよりはまし、という試作の割り切り）
    clearInterval(cpTimer);
    cpTimer = setInterval(drawCanvasFrame, 33);
    statusEl.textContent = "映像を小窓に出しています（弾幕・クイズ・大喜利も入ります）";
    return true;
  }
  function stopCanvasPip() {
    const wasOn = cpOn;
    cpOn = false;
    clearInterval(cpTimer); cpTimer = null;
    if (cpStream) { cpStream.getTracks().forEach(t => t.stop()); cpStream = null; }
    if (cpVideo) { try { cpVideo.pause(); } catch (_) {} cpVideo.srcObject = null; }
    if (cpDanmaku) { try { cpDanmaku.hide(); } catch (_) {} }
    if (wasOn) statusEl.textContent = "小窓を閉じました";
  }

  // Discordログインが設定されているときだけ、参加画面にログインへのリンクを出す
  fetch('auth/discord/config').then(r => r.ok ? r.json() : null)
    // アクティビティ内では SDK でログインするので、リンク（/auth/discord/start）は出さない
    .then(j => { if (j && j.discord_login && !new URLSearchParams(location.search).has('frame_id')) $('discordLogin').hidden = false; })
    .catch(() => {});
  // ---- ミニプレイヤー：最小化・小さい表示領域では映像を止め、音声だけ流す ----
  // 検知: Discord SDK のレイアウトモード（PIP=1）を優先し、取れない環境では
  // ビューポートの高さ（キーボード表示時の 466px 程度では発動しない閾値）で見る。
  let miniMode = false;
  let layoutPip = false;
  function setMiniMode(on) {
    if (miniMode === on) return;
    miniMode = on;
    document.documentElement.classList.toggle('mini-mode', on);
    const player = $('miniPlayer');
    player.hidden = !on;
    if (on) {
      const icon = $('miniIcon');
      const picSrc = ($('pic') && $('pic').src) || '';
      if (picSrc && !picSrc.endsWith('/')) icon.src = picSrc;
      // 映像のデコードと弾幕描画を止める（音声再生系には触らない）
      for (const v of document.querySelectorAll('#stage video')) {
        try { v.pause(); } catch (_) {}
      }
      if (commentManager) { try { commentManager.stop(); } catch (_) {} }
      syncMiniSubtitle();
    } else {
      showIdle();   // 通常の舞台表示へ復帰（音声は途切れさせない）
      // 弾幕タイマーは次のコメントが来たときに再開する（空回ししない）
      noteBetaActivity();
    }
  }
  function syncMiniSubtitle() {
    const sub = $('subtitle');
    $('miniSubtitle').textContent = sub && !sub.hidden ? sub.textContent : '';
  }
  new MutationObserver(syncMiniSubtitle).observe($('subtitle'),
    { childList: true, characterData: true, subtree: true, attributes: true, attributeFilter: ['hidden'] });
  setInterval(() => {
    if (miniMode) $('miniPlayer').classList.toggle('speaking', !!busy);
  }, 300);
  function checkMiniMode() {
    if (!entered) return;
    const h = (window.visualViewport && window.visualViewport.height) || window.innerHeight;
    setMiniMode(layoutPip || h <= 280);
  }
  window.addEventListener('discord-layout-mode', (e) => {
    layoutPip = !!(e.detail && e.detail.layout_mode === 1);
    checkMiniMode();
  });
  window.addEventListener('resize', checkMiniMode);
  if (window.visualViewport) window.visualViewport.addEventListener('resize', checkMiniMode);

  restoreState();
})();
