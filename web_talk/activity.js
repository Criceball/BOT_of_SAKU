// Discordアクティビティ（Embedded App SDK）の初期化。
// アクティビティ内（frame_id 付き）でだけ SDK を読み込んで ready を送る。
// 通常のブラウザでは何もしない。SDK の読み込みに失敗しても画面はそのまま使える。
//
// Discordログイン（アクティビティ内）: SDK の authorize で code を得て、サーバーで
// トークン交換し（/auth/discord/activity）、authenticate で Discord に紐づける。
// リダイレクトは使わないので、アクティビティの iframe で止まらない。得た session は
// X-Discord-Session ヘッダーで送る（別ドメインの Cookie は使えないため）。
const params = new URLSearchParams(location.search);
// アクティビティの URL は <応用ID>.discordsays.com。client_id が無ければ、そこから取る
const clientId = params.get('client_id') || location.hostname.split('.')[0];

let sessionToken = '';

// 書き込みなどのAPI呼び出しに、ログイン済みならセッションを付ける
const nativeFetch = window.fetch.bind(window);
window.fetch = (input, init = {}) => {
  if (!sessionToken) return nativeFetch(input, init);
  const headers = new Headers(init.headers || {});
  headers.set('X-Discord-Session', sessionToken);
  return nativeFetch(input, { ...init, headers });
};

async function loginInActivity(sdk, needGuild) {
  const scope = needGuild ? ['identify', 'guilds.members.read'] : ['identify'];
  const { code } = await sdk.commands.authorize({
    client_id: clientId, response_type: 'code', state: '', prompt: 'none', scope,
  });
  const r = await nativeFetch('auth/discord/activity', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code }),
  });
  if (!r.ok) throw new Error('サーバーでログインを確認できませんでした');
  const j = await r.json();
  await sdk.commands.authenticate({ access_token: j.access_token });
  sessionToken = j.session;
  window.discordIdentity = j.identity;
  window.dispatchEvent(new Event('discord-activity-login'));   // 参加画面で、キーの代わりに参加できるようにする
}

if (params.has('frame_id') && clientId) {
  try {
    const { DiscordSDK } = await import('./vendor/discord-embedded-app-sdk.mjs');
    const sdk = new DiscordSDK(clientId);
    await sdk.ready();
    window.discordSdk = sdk;
    // 最小化（ミニプレイヤー）検知: レイアウトモード変更を画面側へ知らせる
    // layout_mode: 0=FOCUSED / 1=PIP / 2=GRID
    try {
      await sdk.subscribe('ACTIVITY_LAYOUT_MODE_UPDATE', (data) => {
        window.dispatchEvent(new CustomEvent('discord-layout-mode',
          { detail: { layout_mode: data && data.layout_mode } }));
      });
    } catch (e) {
      console.warn('[Discord] レイアウトモードの購読に失敗しました', e);
    }
    const cfg = await nativeFetch('auth/discord/config').then(r => r.ok ? r.json() : null);
    if (cfg && cfg.discord_login) {
      try {
        await loginInActivity(sdk, cfg.guild);
      } catch (e) {
        // ログインできなくても、舞台は使える（名前は入力した名前になる）
        console.warn('[Discord] アクティビティ内のログインに失敗しました', e);
      }
    }
  } catch (_) {
    // SDK が使えなくても、舞台の表示自体は続ける
  }
}
