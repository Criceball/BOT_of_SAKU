(() => {
  const $ = id => document.getElementById(id);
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

  let recognition = null;
  let listening = false;  // 話しかけを受け付けている
  let speaking = false;   // AIが返事をしている間は true（音声認識を止める）
  let busy = false;       // 返事を待っている
  let fillerUrl = null;   // 相づちの音声
  let talkUrl = null;     // 話している時の動画
  let moods = [];         // [{ kw, name, blob, url }] 言葉ごとの動画
  let imageEntry = null;  // 選んだ画像 { blob, name }（保存用）
  let talkEntry = null;   // 選んだ話している時の動画 { blob, name }（保存用）
  let talkImgUrl = null;  // 話している時の画像
  let talkImgEntry = null;// 話している時の画像 { blob, name }（保存用）
  let idleVids = [];      // 待機時の動画（複数）[{ blob, name, url }]。待機中はランダムに流す
  // 待機の動画は2本を重ね、次の動画を裏で読み込んでから表に出す（切り替えの黒いコマを出さない）
  const idleVideo = $('idleVideo');
  const idleVideo2 = $('idleVideo2');
  let idleFront = idleVideo, idleBack = idleVideo2, idleOn = false;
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
          moods: moods.map(({ kw, name, blob }) => ({ kw, name, blob })),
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
      moods = (saved.moods || []).map(m => ({ ...m, url: URL.createObjectURL(m.blob) }));
      renderMoods();
      idleVids = (saved.idle || []).map(m => ({ ...m, url: URL.createObjectURL(m.blob) }));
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
  $('join-btn').onclick = async () => {
    $('join-btn').disabled = true;
    $('joinMsg').textContent = '確かめています…';
    let quota = null;
    try {
      const r = await fetch('api/check', { method: 'POST', headers: authHeaders() });
      if (!r.ok) {
        $('joinMsg').textContent = r.status === 401 ? 'アクセスキーが違います' : '画面を開けませんでした（もう一度お試しください）';
        $('join-btn').disabled = keyMissing();
        return;
      }
      quota = await r.json().catch(() => null);
    } catch (_) {
      $('joinMsg').textContent = '通信できませんでした。もう一度お試しください';
      $('join-btn').disabled = keyMissing();
      return;
    }
    $('joinMsg').textContent = '';
    // 参加ボタンの操作の中で音声を有効化しておく（アクティビティ内の自動再生制限対策）
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      if (audioCtx.state === 'suspended') await audioCtx.resume();
    } catch (_) {}
    await loadFiller();
    try {
      const me = await fetch('api/auth/me', { headers: authHeaders() });
      if (me.ok) discordIdentity = (await me.json()).identity;
      if (discordIdentity) betaName = discordIdentity.name;
    } catch (_) {}
    $('join').hidden = true;
    $('room').hidden = false;
    showIdle();
    showUi();
    showQuota(quota);
    if (inActivity) {
      // アクティビティでは舞台（β版）固定。小窓・全画面・β版切替は出さない
      for (const id of ['pip', 'fullscreen']) $(id).hidden = true;
      $('betaSwitch').closest('.switch').hidden = true;
      setBeta(true);
    } else if (voiceOn) beginListening();   // 声入力は、入ったら自動で聞き始める
    await loadPackageFromServer();   // アクセスキーが合ったら、パッケージ（Google ドライブの zip）を最初に読み込む
  };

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

  // ---- 画像（ブラウザの中だけで扱い、サーバーには送らない） ----
  $('file').addEventListener('change', e => {
    const f = e.target.files[0];
    if (!f) return;
    pic.dataset.broken = '';
    pic.src = URL.createObjectURL(f);
    imageEntry = { blob: f, name: f.name };
    saveState();
  });
  // 窓の縦横比を、画像・動画の大きさに合わせる
  function setStageRatio(w, h) {
    if (w > 0 && h > 0) $('stage').style.setProperty('--ar', (w / h).toFixed(4));
  }
  pic.addEventListener('load', () => { pic.dataset.broken = ''; setStageRatio(pic.naturalWidth, pic.naturalHeight); showIdle(); });
  talkPic.addEventListener('load', () => setStageRatio(talkPic.naturalWidth, talkPic.naturalHeight));
  pic.addEventListener('error', () => { pic.dataset.broken = '1'; showIdle(); });

  // 待機中の表示：基本の画像を出す（動画と話している時の画像は隠す）。画像がなければ案内の文字
  // クイズ中は、Drive の quiz.mp4 をループで流す（一度だけ取って、そのあとは使い回す）
  let quizOn = false, quizUrl = null, quizTimer = null;
  function loadQuizUrl() {
    if (quizUrl) return Promise.resolve(quizUrl);
    return fetch('api/quiz/video').then(r => (r.ok ? r.blob() : null))
      .then(b => (b ? (quizUrl = URL.createObjectURL(b)) : null)).catch(() => null);
  }
  function showIdle() {
    if (quizOn && quizUrl) { playVideo(quizUrl); return; }
    if (cur) { cur.classList.remove('on'); cur.pause(); cur = null; }
    talkPic.hidden = true;
    if (idleVids.length && betaOn) {
      // β版のときだけ、待機の動画をランダムに流す（終わるたびに次を選ぶ）
      if (!idleOn) {
        idleOn = true;
        // 動画を入れてから準備を待つ（前の動画の準備状態で先に始めないように）
        loadIdle(idleFront).then(() => whenReady(idleFront, () => { if (idleOn) showFront(); }));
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
  // 待機の動画を1本選んで、el に入れる。サーバーから取るものは、使うときに取る
  async function loadIdle(el) {
    const skip = el === idleFront ? null : idleFront.dataset.name;
    const pool = idleVids.length > 1 ? idleVids.filter(v => v.name !== skip) : idleVids;
    const v = pool[Math.floor(Math.random() * pool.length)];
    if (!v) { if (el === idleFront) { idleOn = false; showIdle(); } return; }
    el.dataset.name = v.name;
    let url = v.url;
    if (!url) {
      try {
        const r = await fetch(`api/package/file/${encodeURIComponent(v.name)}`, { headers: authHeaders() });
        if (!r.ok) throw new Error(String(r.status));
        url = URL.createObjectURL(await r.blob());
      } catch (_) {
        idleVids = idleVids.filter(x => x !== v);   // 取れなかった動画は外して、次を選ぶ
        updateIdleName();
        return loadIdle(el);
      }
      if (el._blobUrl) URL.revokeObjectURL(el._blobUrl);
      el._blobUrl = url;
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
    // 次の動画を、裏で読み込んでおく（前の動画がまだ映っているときは、消えてから読む）
    if (!idleBack.classList.contains('on')) loadIdle(idleBack);
  }
  function stopIdle() {
    idleOn = false;
    [idleVideo, idleVideo2].forEach(v => { v.classList.remove('on'); v.pause(); });
  }
  [idleVideo, idleVideo2].forEach(v => {
    v.addEventListener('ended', () => {
      if (!idleOn || v !== idleFront) return;
      // 裏の動画の準備ができてから、表と入れ替える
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
          if (idleOn) loadIdle(old);
        }, 300);
      });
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
    idleVids.forEach(v => URL.revokeObjectURL(v.url));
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
    if (typeof JSZip === 'undefined') {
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
    moods.forEach((m, i) => {
      zip.file(`mood${i}`, m.blob);
      manifest.moods.push({ kw: m.kw, name: m.name, file: `mood${i}` });
    });
    zip.file('manifest.json', JSON.stringify(manifest, null, 2));
    const blob = await zip.generateAsync({ type: 'blob' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'web-talk-package.zip';
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    statusEl.textContent = `パッケージを保存しました（言葉 ${moods.length} 件）`;
  };
  // パッケージ（zip）を読み込み、画面に反映する。途中で失敗したら、今の内容はそのまま残す
  // zip の中身を取り出して、読み込む（保存した zip を読むとき）
  async function applyZip(file) {
    if (typeof JSZip === 'undefined') throw new Error('パッケージの機能を読み込めませんでした（通信を確かめてください）');
    const zip = await JSZip.loadAsync(file);
    const manifest = JSON.parse(await zip.file('manifest.json').async('string'));
    return applyPackage(manifest, async name => { const f = zip.file(name); return f ? f.async('arraybuffer') : null; });
  }
  // manifest と、中身を取り出す関数から読み込む（zip でも、Drive のフォルダでも同じ）
  async function applyPackage(manifest, getFile, lazy = false) {
    const load = async entry => {
      const b = await getFile(entry.file);
      if (!b) throw new Error(`中身がありません: ${entry.file}`);
      return new Blob([b], { type: guessType(entry.name) });
    };
    const talkBlob = manifest.talk ? await load(manifest.talk) : null;
    const imageBlob = manifest.image ? await load(manifest.image) : null;
    const talkImgBlob = manifest.talkImage ? await load(manifest.talkImage) : null;
    const moodBlobs = [];
    for (const m of manifest.moods || []) moodBlobs.push({ kw: m.kw, name: m.name, blob: await load(m) });
    const idleBlobs = [];   // 待機の動画（manifest の idle に、ファイル名の一覧）。lazy のときは、取るのを使うときまで待つ
    if (!lazy) for (const f of manifest.idle || []) idleBlobs.push({ blob: await load({ file: f, name: f }), name: f });

    moods.forEach(m => URL.revokeObjectURL(m.url));
    moods = moodBlobs.map(m => ({ ...m, url: URL.createObjectURL(m.blob) }));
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
    saveState();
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
      const m = await fetch('api/package/manifest', { headers: authHeaders() });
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
        URL.revokeObjectURL(m.url);
        moods.splice(i, 1);
        renderMoods();
        saveState();
      };
      li.append(label, del);
      list.appendChild(li);
    });
  }
  // 文の中に言葉があれば、その動画を選ぶ（最初に当てはまったもの）
  function pickVideo(emotion, sentence) {
    // 1. 言葉（または感情のタグ）に反応したら、その動画（狂気時でも優先）
    const hit = moods.find(m => m.kw !== '狂気' && (m.kw === emotion || sentence.includes(m.kw)));
    if (hit) return hit.url;
    // 2. 狂気時の返事で、言葉に反応しなかった文は「狂気」の動画
    if (replyCrazy) {
      const crazy = moods.find(m => m.kw === '狂気');
      if (crazy) return crazy.url;
    }
    // 3. それ以外は「話している時の動画」
    return talkUrl;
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
    return { 'Content-Type': 'application/json', 'X-Access-Key': $('key').value };
  }
  // 通信が止まっても返事が止まらないように、30秒で打ち切る。止めるボタンでも中断できる。
  async function post(url, body, signal) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 30000);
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
      const r = await fetch('api/filler', { headers: authHeaders() });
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
      cues.push({ url: m.url, start: idx / len, end: (idx + m.kw.length) / len });
    }
    return cues;
  }
  async function speakReply(sentences, myGen, signal) {
    const jobs = sentences.map(s => fetchSentence(s.text, signal, s.emotion));
    for (let i = 0; i < jobs.length; i++) {
      showSubtitle(sentences[i].text);
      const job = jobs[i];
      const gap = job.ready ? null : playFiller();   // 間に合わないときだけ「はい！」
      const url = await job.promise;
      stopFiller();
      if (gap) await gap;
      if (myGen !== gen) return;   // 止められた
      // 基本の動画（感情・狂気・話している時の動画）。言葉の動画は、読まれている時間に合わせて重ねる
      const base = pickVideo(sentences[i].emotion, '');
      const cuesFrac = keywordCues(sentences[i].text, sentences[i].emotion);
      let cueTimes = null;   // 音声の解析ができたら、秒で持つ（できるまでは割合で代用）
      let shown = base;
      const show = u => { if (u) playVideo(u); else showTalkBase(); };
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
        if (hit && !fired.has(hit) && !moodOn) {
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
      if (myGen !== gen) return;
    }
  }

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
    const myGen = ++gen;
    if (talkUrl) playVideo(talkUrl); else showTalkBase();   // 待っている間も、話している時の動画（か画像）を出す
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
      } else {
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
    gen++;
    betaQueue.length = 0;
    if (abortCtl) abortCtl.abort();
    replyEl.pause();
    fillerEl.pause();
    stopFiller();
    if (resolvePlay) resolvePlay();
    resolvePlay = null;
    busy = false;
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
  const heard = new Set(); // 聞いた（読み上げに入れた）AI の返事の番号。二重に読まないため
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
    $('betaSwitch').checked = on;
    $('room').classList.toggle('beta', on);
    $('chatPanel').hidden = !on;
    $('gauge').hidden = true;   // バーは出さない（狂気の状態は内部で続ける）
    $('plusNormal').hidden = inActivity;
    if (!on) { $('room').classList.remove('show-settings'); $('subtitle').hidden = true; }
    if (on) { fitVisualViewport(); setTimeout(() => scrollChatBottom(false), 50); }
    // β版では「話し始める」「話すのをやめる」「リセット」は出さない（通常版では今まで通り）
    for (const id of ['talk', 'stop', 'reset']) $(id).hidden = on;
    clearInterval(betaTimer);
    betaTimer = null;
    betaQueue.length = 0;
    if (!speaking) showIdle();   // 待機の動画は、β版のときだけ
    if (on) { lastSeen = -1; stageSince = -1; chatSince = -1; betaTimer = setInterval(betaPoll, 3000); betaPoll(); }
  }
  $('betaSwitch').onchange = e => setBeta(e.target.checked);
  async function betaPoll() {
    try {
      const r = await fetch(`api/beta/feed?since=${lastSeen}&stage_since=${stageSince}&chat_since=${chatSince}`, { headers: authHeaders() });
      if (!r.ok) return;
      const j = await r.json();
      if (lastSeen < 0) {   // 入ったときは、今までの分は読み上げない（チャット一覧と舞台の今の様子だけ出す）
        lastSeen = j.last; stageSince = j.stage_last;
        for (const e of j.chat_entries || []) renderChatEntry(e);
        chatSince = j.chat_last ?? chatSince;
        updateStage(j.stage);
        scrollChatBottom(false);
        return;
      }
      for (const e of j.chat_entries || []) renderChatEntry(e);
      for (const e of j.stage_entries || []) {
        stageSince = Math.max(stageSince, e.id);
        handleStageEvent(e);
      }
      updateStage(j.stage);
      for (const e of j.entries) {
        lastSeen = Math.max(lastSeen, e.id);
        if (e.speaker === 'AI') {
          if (heard.has(e.id)) continue;
          heard.add(e.id);
          replyCrazy = !!e.crazy;
          betaQueue.push({ sentences: e.sentences || [{ emotion: null, text: e.text }], crazy: !!e.crazy });
        }
      }
      drainBeta();
    } catch (_) { /* 次の回に、また取りに行く */ }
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
        replyCrazy = !!item.crazy;
        await speakReply(item.sentences || item, myGen, abortCtl.signal);
      }
    } finally {
      if (myGen === gen) {
        busy = false; speaking = false; abortCtl = null;
        showIdle();
        statusEl.textContent = listening ? "聞いています…" : "";
        startRec();
      }
    }
  }

  // ---- 舞台：狂気ゲージ・リアクション・疑似スパチャ・コメント（Discord の出来事をサイトで見せる） ----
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
    if (commentManager) { if (commentOn) commentManager.start(); else commentManager.stop(); }
  };
  function updateGauge(value) {
    if (typeof value !== 'number') return;
    const v = Math.max(0, Math.min(100, value));
    const lit = Math.round(v / 10);   // 0〜10段
    [...gaugeBars.children].forEach((bar, i) => {
      const level = 10 - i;
      bar.className = level <= lit ? `lit ${level <= 4 ? 'y' : level <= 7 ? 'o' : 'r'}` : '';
    });
    $('gaugeText').textContent = Math.round(v);
  }
  function updateStage(stage) {
    if (!stage) return;
    updateGauge(stage.gauge);
    // 途中から入った人にも、いま出ているクイズ・大喜利を出す（同じものは出し直さない）
    if (stage.quiz && stage.quiz.q !== quizShownQ) showQuiz(stage.quiz);
    if (stage.oogiri && stage.oogiri.prompt !== oogiriShownPrompt) showOogiri(stage.oogiri);
    renderPoll(stage.poll || null);
    $('chatText').placeholder = stage.oogiri
      ? '大喜利の回答を入力...'
      : '#櫻井と仲良くなろうへメ...';
  }
  function queueSpeak(sentences, crazy) {
    if (!sentences || !sentences.length) return;
    betaQueue.push({ sentences, crazy: !!crazy });
    drainBeta();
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
    commentManagerTried = true;
    if (typeof CommentManager === 'undefined') return null;
    try {
      commentManager = new CommentManager($('commentStage'));
      commentManager.init();
      commentManager.options.scroll.scale = 2.2;   // 既定の4秒では速いので、約9秒かけて流す
      commentManager.options.global.opacity = 0.95;
      const fit = () => {
        const r = $('stage').getBoundingClientRect();
        if (r.width > 0 && r.height > 0) commentManager.setBounds(r.width, r.height);
      };
      fit();
      if (window.ResizeObserver) new ResizeObserver(fit).observe($('stage'));
      if (commentOn) commentManager.start();
    } catch (_) { commentManager = null; }
    return commentManager;
  }
  // コメントは本文だけを流す。「#」「##」「###」で始まるものは見出しとして大・中・既定の大きさにし、太字にする
  function flowComment(raw) {
    if (!commentOn) return;
    const h = /^([#＃]{1,3})\s*(.*)$/s.exec(raw);
    const text = h ? h[2] : raw;
    emitCanvasComment(text);   // Canvas合成PiP中は、そちらの弾幕にも同じコメントを流す
    const w = $('stage').getBoundingClientRect().width;
    const base = Math.max(16, Math.min(28, Math.round(w / 45)));
    if (!h) {
      const cm = ensureCommentManager();
      if (cm) {
        cm.send({ mode: 1, text, stime: 0, size: base, color: 0xffffff });
        return;
      }
    }
    const level = h ? Math.min(h[1].length, 3) : 0;   // 1=大きい、2=中くらい、3=既定
    const ratio = { 1: 1.6, 2: 1.3, 3: 1, 0: 1 }[level];
    const layer = $('commentLayer');
    const old = layer.querySelectorAll('.comment');
    for (let i = 0; i < old.length - 40; i++) old[i].remove();
    const el = document.createElement('div');
    el.className = 'comment';
    el.textContent = text;
    if (h) { el.style.fontWeight = 'bold'; el.style.fontSize = `${Math.round(base * ratio)}px`; }
    el.style.top = `${4 + Math.random() * 70}%`;
    layer.appendChild(el);
    const anim = el.animate(
      [{ transform: `translateX(${w}px)` }, { transform: `translateX(-${el.offsetWidth}px)` }],
      { duration: 9000 + Math.random() * 3000, easing: 'linear' });
    anim.onfinish = () => el.remove();
  }

  // ---- クイズ表示：映像の下部に問題と4択の青いバーを重ねる ----
  let quizShownQ = null, quizHideTimer = null;
  let quizView = null;   // Canvas合成PiP用に、いまのクイズ表示を覚えておく
  function renderQuiz(meta, answer) {
    quizView = { meta, answer };
    $('quizQuestion').textContent = meta.q || '';
    [...document.querySelectorAll('.quizOption')].forEach((el, i) => {
      el.querySelector('.quizText').textContent = (meta.options || [])[i] || '';
      el.classList.toggle('correct', answer === i);
    });
    const why = $('quizWhy');
    why.hidden = !(answer != null && meta.why);
    why.textContent = meta.why ? `解説：${meta.why}` : '';
    $('quizOverlay').hidden = false;
    setStageRatio(1280, 720);
  }
  function showQuiz(meta) {
    quizOn = true;
    quizShownQ = meta.q || null;
    clearTimeout(quizHideTimer);
    renderQuiz(meta, null);
    clearTimeout(quizTimer);
    // 終わりの知らせが届かなくても、制限時間のあとには止める
    const wait = (typeof meta.ends_in === 'number' ? meta.ends_in + 15 : 75) * 1000;
    quizTimer = setTimeout(() => finishQuiz({}), wait);
    loadQuizUrl().then(() => { if (quizOn && !speaking) showIdle(); });
  }
  function finishQuiz(meta) {
    quizOn = false;
    clearTimeout(quizTimer);
    if (meta && typeof meta.answer === 'number' && meta.q) {
      quizShownQ = meta.q;
      renderQuiz(meta, meta.answer);   // 正解を光らせて、しばらく見せてから消す
      clearTimeout(quizHideTimer);
      quizHideTimer = setTimeout(() => { $('quizOverlay').hidden = true; quizShownQ = null; }, 12000);
    } else {
      $('quizOverlay').hidden = true;
      quizShownQ = null;
    }
    if (!speaking) showIdle();
  }

  // ---- 大喜利表示：背景画像を全面に出し、中央の画面にお題を重ねる ----
  let oogiriOn = false, oogiriShownPrompt = null, oogiriBgUrl = null, oogiriTimer = null;
  function loadOogiriBg() {
    if (oogiriBgUrl) return Promise.resolve(oogiriBgUrl);
    return fetch('api/oogiri/bg', { headers: authHeaders() })
      .then(r => (r.ok ? r.blob() : null))
      .then(b => (b ? (oogiriBgUrl = URL.createObjectURL(b)) : null)).catch(() => null);
  }
  function showOogiri(meta) {
    oogiriOn = true;
    oogiriShownPrompt = meta.prompt || null;
    $('oogiriPrompt').textContent = meta.prompt || '';
    $('oogiriOverlay').hidden = false;
    setStageRatio(1280, 720);
    loadOogiriBg().then(url => { if (url) $('oogiriBg').src = url; });
    clearTimeout(oogiriTimer);
    const wait = (typeof meta.ends_in === 'number' ? meta.ends_in + 15 : 135) * 1000;
    oogiriTimer = setTimeout(() => finishOogiri(), wait);
  }
  function finishOogiri() {
    oogiriOn = false;
    oogiriShownPrompt = null;
    clearTimeout(oogiriTimer);
    $('oogiriOverlay').hidden = true;
    if (!speaking) showIdle();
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
    amount.textContent = `¥${Number(meta.amount || 0).toLocaleString()}`;
    head.append(name, amount);
    const body = document.createElement('div');
    body.className = 'scBody';
    body.textContent = '疑似スパチャ（実際の決済はありません）';
    card.append(head, body);
    clearTimeout(scTimer);
    scTimer = setTimeout(() => card.classList.remove('on'), 9000);
  }
  function handleStageEvent(e) {
    const meta = e.meta || {};
    if (typeof meta.gauge === 'number') updateGauge(meta.gauge);
    if (e.kind === 'quiz') {   // クイズの開始・終了（問題と4択を映像に重ね、正解は光らせる）
      if (meta.on) showQuiz(meta); else finishQuiz(meta);
      return;
    }
    if (e.kind === 'oogiri') {   // 大喜利の開始・終了（背景画像の中央にお題を出す）
      if (meta.on) showOogiri(meta); else finishOogiri();
      return;
    }
    if (e.kind === 'poll') { renderPoll(meta.on ? meta : null); if (meta.on) return; }
    if (e.kind === 'comment') { flowComment(e.text); return; }
    if (e.kind === 'reaction') { floatReaction(meta); return; }
    if (e.kind === 'superchat') superchatCard(meta);
    if (e.kind === 'gauge_full') {
      stage.classList.remove('shake');
      void stage.offsetWidth;
      stage.classList.add('shake');   // 満タンになると狂気状態に入る（動画は流さず、話し方だけ変える）
    }
    queueSpeak(e.sentences, e.crazy);   // Discord に bot が書いた文は、サイトでも読み上げる
  }



  // ---- Discord風チャット（β版）：一覧表示・書き込み・＋メニュー・キーボード追従 ----
  let chatSince = -1;
  const chatSeen = new Set();
  let discordIdentity = null;
  // キーボード表示時に表示高さへ追従する（Android Chrome / アクティビティ内WebView）。
  // visualViewport の高さを CSS 変数に入れ、入力欄がキーボードに隠れず舞台が見えたままにする。
  function fitVisualViewport() {
    const vv = window.visualViewport;
    if (!vv) return;
    document.documentElement.style.setProperty('--app-height', `${Math.round(vv.height)}px`);
  }
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', fitVisualViewport);
    window.visualViewport.addEventListener('scroll', fitVisualViewport);
    fitVisualViewport();
  }
  window.addEventListener('orientationchange', () => setTimeout(fitVisualViewport, 300));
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
  function updateChatDown() { $('chatDown').hidden = chatNearBottom(); }
  $('chatMsgs').addEventListener('scroll', updateChatDown, { passive: true });
  // 句読点・括弧類の送り幅を詰めて、Discordアプリの折り返し位置に寄せる（試作v8と同じ）
  function appendChatText(el, text) {
    for (const part of String(text || '').split(/([、。！？：；」』）】〜・…])/)) {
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
  function renderChatEntry(entry) {
    if (!entry || chatSeen.has(entry.id)) return;
    chatSeen.add(entry.id);
    chatSince = Math.max(chatSince, entry.id);
    const near = chatNearBottom();
    const wrap = document.createElement('div');
    wrap.className = 'chatMsg';
    const av = document.createElement('div');
    av.className = 'chatAv';
    if (entry.avatar && /^https:\/\/cdn\.discordapp\.com\//.test(entry.avatar)) {
      const img = document.createElement('img');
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
    body.append(nameRow, textEl);
    wrap.append(av, body);
    const list = $('chatMsgs');
    list.appendChild(wrap);
    while (list.children.length > 120) list.firstChild.remove();
    if (near) scrollChatBottom(false);
    updateChatDown();
  }
  async function stageAction(body) {
    try {
      const r = await post('api/stage/action', { name: betaName, ...body });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) statusEl.textContent = j.error || 'できませんでした';
      return j;
    } catch (_) {
      statusEl.textContent = '通信できませんでした';
      return {};
    }
  }
  let chatSending = false;
  async function sendChat() {
    const input = $('chatText');
    const text = input.value.trim();
    if (!text || chatSending) return;
    chatSending = true;
    input.value = '';
    $('chatPill').classList.remove('typing');
    try {
      const r = await post('api/beta/post', { text, name: betaName });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) {
        statusEl.textContent = j.error || '送れませんでした';
        input.value = text;
        $('chatPill').classList.add('typing');
        return;
      }
      if (j.shared === false) statusEl.textContent = '「-」始まりは共有しませんでした';
      if (j.chat) renderChatEntry(j.chat);
      if (j.id && !heard.has(j.id)) {
        heard.add(j.id);
        betaQueue.push({ sentences: j.sentences || [{ emotion: null, text: j.reply }], crazy: !!j.crazy });
        drainBeta();
      }
      showQuota(j);
      scrollChatBottom(false);
      betaPoll();   // 自分の発言と返事をチャット一覧にすぐ反映する
    } catch (_) {
      statusEl.textContent = '通信できませんでした';
      input.value = text;
    } finally {
      chatSending = false;
      input.focus();
    }
  }
  $('chatText').addEventListener('input', e =>
    $('chatPill').classList.toggle('typing', !!e.target.value.trim()));
  $('chatText').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); sendChat(); }
  });
  $('chatText').addEventListener('focus', () => setTimeout(() => {
    fitVisualViewport();
    scrollChatBottom(false);
  }, 350));
  $('chatSend').onclick = sendChat;
  $('chatDown').onclick = () => scrollChatBottom(true);
  $('chatPlus').onclick = e => {
    e.stopPropagation();
    $('emojiMenu').hidden = true;
    $('plusMenu').hidden = !$('plusMenu').hidden;
  };
  $('chatReact').onclick = e => {
    e.stopPropagation();
    $('plusMenu').hidden = true;
    $('emojiMenu').hidden = !$('emojiMenu').hidden;
  };
  document.addEventListener('click', e => {
    if (!$('plusMenu').contains(e.target)) $('plusMenu').hidden = true;
    if (!$('emojiMenu').contains(e.target)) $('emojiMenu').hidden = true;
  });
  $('emojiMenu').addEventListener('click', e => {
    const emoji = e.target.dataset && e.target.dataset.emoji;
    if (!emoji) return;
    $('emojiMenu').hidden = true;
    stageAction({ action: 'react', emoji });
  });
  $('plusMenu').addEventListener('click', async e => {
    const act = e.target.dataset && e.target.dataset.act;
    if (!act) return;
    $('plusMenu').hidden = true;
    if (act === 'quiz') stageAction({ action: 'quiz' });
    else if (act === 'oogiri') stageAction({ action: 'oogiri' });
    else if (act === 'superchat') {
      const amount = prompt('疑似スパチャの金額（0〜50000、実際の決済はありません）', '500');
      if (amount !== null) stageAction({ action: 'superchat', amount: amount.trim() });
    } else if (act === 'vote') {
      const question = prompt('投票の質問', '次に何する？');
      if (!question) return;
      const options = prompt('選択肢を「/」で区切ってください', 'ラーメン/踊る/寝る/狂う');
      if (!options) return;
      stageAction({ action: 'poll', question, options: options.split('/').map(o => o.trim()).filter(Boolean) });
    } else if (act === 'settings') {
      $('room').classList.toggle('show-settings');
    } else if (act === 'normal') {
      $('room').classList.remove('show-settings');
      setBeta(false);
    }
  });
  // クイズの選択肢を押して答える（β版のみ）
  document.querySelectorAll('.quizOption').forEach((el, i) => {
    el.addEventListener('click', () => { if (betaOn) stageAction({ action: 'quiz_answer', index: i }); });
  });
  let pollShownKey = null;
  function renderPoll(poll) {
    const card = $('pollCard');
    if (!poll) { card.hidden = true; pollShownKey = null; return; }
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
  // 字幕は、句読点で行を区切り、1行を約28字に収める。長い時は新しい方の3行だけ出す
  function showSubtitle(text) {
    const el = $('subtitle');
    if (!betaOn || !$('subtitleSwitch').checked || !text) { el.hidden = true; return; }
    const lines = [];
    for (const part of String(text).split(/(?<=[。！？!?])/)) {
      let s = part.trim();
      while (s.length > 28) { lines.push(s.slice(0, 28)); s = s.slice(28); }
      if (s) lines.push(s);
    }
    el.textContent = lines.slice(-3).join('\n');
    el.hidden = false;
  }
  $('settingsClose').onclick = () => $('room').classList.remove('show-settings');
  document.addEventListener('keydown', e => { if (e.key === 'Escape') $('room').classList.remove('show-settings'); });
  $('subtitleSwitch').onchange = e => { if (!e.target.checked) $('subtitle').hidden = true; };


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
  // 入らないもの: 狂気ゲージ、リアクション、疑似スパチャ、字幕（現行DOMにも字幕表示はない）。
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
    if (cpDanmaku || typeof Danmaku === 'undefined') return cpDanmaku;
    try {
      cpDanmaku = new Danmaku({ container: cpDanmakuBox, engine: 'canvas', speed: 110 });   // 約9秒で流れる速さ
    } catch (_) { cpDanmaku = null; }   // 読めなければ弾幕なしで合成を続ける
    return cpDanmaku;
  }
  function emitCanvasComment(text) {
    if (!cpOn) return;
    const dm = ensureCanvasDanmaku();
    if (!dm) return;
    try {
      dm.emit({ text, mode: 'rtl',
        style: { font: '700 28px sans-serif', fillStyle: '#ffffff', strokeStyle: '#000000', lineWidth: 3 } });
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
  function drawQuizBar(x, y, w, h, correct) {
    const cut = h * 0.55;
    const grad = cpCtx.createLinearGradient(0, y, 0, y + h);
    if (correct) { grad.addColorStop(0, '#2fae4e'); grad.addColorStop(.5, '#14702e'); grad.addColorStop(1, '#0a4a1e'); }
    else { grad.addColorStop(0, '#1a3fae'); grad.addColorStop(.45, '#0a1e6e'); grad.addColorStop(1, '#06124a'); }
    cpCtx.beginPath();
    cpCtx.moveTo(x + cut, y); cpCtx.lineTo(x + w - cut, y); cpCtx.lineTo(x + w, y + h / 2);
    cpCtx.lineTo(x + w - cut, y + h); cpCtx.lineTo(x + cut, y + h); cpCtx.lineTo(x, y + h / 2);
    cpCtx.closePath();
    cpCtx.fillStyle = grad; cpCtx.fill();
    cpCtx.strokeStyle = correct ? '#8dffab' : '#5db9ff'; cpCtx.lineWidth = 2; cpCtx.stroke();
    cpCtx.strokeStyle = '#5db9ff'; cpCtx.lineWidth = 2;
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
    const qLines = wrapLines(meta.q || '', bw * 0.82);
    const qH = Math.max(46, qLines.length * 32 + 18);
    // 選択肢バー（2列×2行）
    cpCtx.font = '700 20px sans-serif';
    const ow = (bw - 22) / 2;
    const optLines = [0, 1, 2, 3].map(i => wrapLines((meta.options || [])[i] || '', ow * 0.68));
    const oH = Math.max(40, Math.max(...optLines.map(l => l.length)) * 26 + 14);
    const why = (answer != null && meta.why) ? `解説：${meta.why}` : '';
    cpCtx.font = '700 18px sans-serif';
    const whyLines = why ? wrapLines(why, bw * 0.9) : [];
    const whyH = whyLines.length ? whyLines.length * 24 + 6 : 0;
    let y = CP_H - CP_H * 0.035 - (qH + 10 + oH * 2 + 8 + whyH);
    drawQuizBar(bx, y, bw, qH, false);
    cpCtx.fillStyle = '#fff'; cpCtx.textAlign = 'center'; cpCtx.font = '700 25px sans-serif';
    qLines.forEach((ln, i) => cpCtx.fillText(ln, CP_W / 2, y + qH / 2 + (i - (qLines.length - 1) / 2) * 32));
    y += qH + 10;
    const labels = ['A:', 'B:', 'C:', 'D:'];
    for (let i = 0; i < 4; i++) {
      const ox = bx + (i % 2) * (ow + 22), oy = y + Math.floor(i / 2) * (oH + 8);
      drawQuizBar(ox, oy, ow, oH, answer === i);
      cpCtx.textAlign = 'left'; cpCtx.font = '700 20px sans-serif';
      cpCtx.fillStyle = '#ffb84d';
      cpCtx.fillText(labels[i], ox + ow * 0.14, oy + oH / 2);
      cpCtx.fillStyle = '#fff';
      optLines[i].forEach((ln, j) =>
        cpCtx.fillText(ln, ox + ow * 0.14 + 34, oy + oH / 2 + (j - (optLines[i].length - 1) / 2) * 26));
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
    cpCtx.fillStyle = '#1a1a1a'; cpCtx.font = '700 33px sans-serif';
    const lines = wrapLines($('oogiriPrompt').textContent || '', CP_W * 0.54);
    lines.forEach((ln, i) => cpCtx.fillText(ln, CP_W / 2, CP_H * 0.285 + 26 + i * 51));
  }
  function drawCanvasFrame() {
    cpCtx.fillStyle = '#000'; cpCtx.fillRect(0, 0, CP_W, CP_H);
    if (!$('oogiriOverlay').hidden) {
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
  restoreState();
})();
