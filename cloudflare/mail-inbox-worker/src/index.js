/**
 * テスト用メールの受信 Worker。
 *
 * - 宛先(SMTP エンベロープの RCPT TO)の接頭辞とドメインを確認し、対象外は恒久エラーで拒否する。
 * - 対象のメールは解析せず、元の形のまま R2 の inbox/<受信日>/<受信ID>.eml に保存する。
 *   エンベロープの送信者・宛先などはオブジェクトのメタデータに付ける。
 * - 保存に失敗した場合は例外をそのまま送出し、成功として扱わない。
 */

export default {
  async email(message, env, ctx) {
    const recipient = (message.to || "").toLowerCase();
    const [local, domain] = recipient.split("@");
    if (!local || domain !== env.ADDRESS_DOMAIN || !local.startsWith(env.ADDRESS_PREFIX)) {
      message.setReject("Unknown recipient");
      return;
    }

    const receivedAt = new Date();
    const receiptId = `${receivedAt.getTime().toString(36)}-${crypto.randomUUID()}`;
    const key = `inbox/${receivedAt.toISOString().slice(0, 10)}/${receiptId}.eml`;

    // 1通は最大 25MiB。R2 への保存にはサイズが確定した本文が必要なため、いったん読み切る。
    const raw = await new Response(message.raw).arrayBuffer();

    await env.INBOX.put(key, raw, {
      httpMetadata: { contentType: "message/rfc822" },
      customMetadata: {
        receipt_id: receiptId,
        envelope_from: message.from || "",
        envelope_to: message.to || "",
        received_at: receivedAt.toISOString(),
        raw_size: String(message.rawSize ?? raw.byteLength),
      },
    });
  },
};
