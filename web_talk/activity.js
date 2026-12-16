// Discordアクティビティ（Embedded App SDK）の初期化。
// アクティビティ内（frame_id 付き）でだけ SDK を読み込んで ready を送る。
// 通常のブラウザでは何もしない。SDK の読み込みに失敗しても画面はそのまま使える。
//
// 認証について: 舞台の閲覧・発言は今まで通りアクセスキーで守る（Discord認証で
// 自動的に通すことはしない）。そのため OAuth の authorize/authenticate と
// サーバー側のトークン交換は使っていない。将来「Discordの表示名をそのまま
// 使う」等が必要になったら、identify スコープで authorize → サーバーで
// トークン交換（client secret は環境変数）→ authenticate の順に足すこと。
const params = new URLSearchParams(location.search);
const clientId = params.get('client_id');

if (params.has('frame_id') && clientId) {
  try {
    const { DiscordSDK } = await import('./vendor/discord-embedded-app-sdk.mjs');
    const sdk = new DiscordSDK(clientId);
    await sdk.ready();
    window.discordSdk = sdk;
  } catch (_) {
    // SDK が使えなくても、舞台の表示自体は続ける
  }
}
