import { writeSync } from "node:fs";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";

// Run only in the host helper. Pi owns the OAuth exchange and credential-store lock.
export default async function () {
  try {
    const runtime = await ModelRuntime.create({
      authPath: process.env.AW2_PI_AUTH_PATH,
      modelsPath: null,
      refreshOnCreate: false,
    });
    const result = await runtime.getAuth("openai-codex", { signal: AbortSignal.timeout(20000) });
    if (result?.source?.toLowerCase() !== "oauth" || !result.auth?.apiKey) process.exit(2);
    const token = result.auth.apiKey;
    const claims = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString("utf8"));
    const accountId = claims["https://api.openai.com/auth"]?.chatgpt_account_id;
    if (!accountId) process.exit(1);
    writeSync(1, JSON.stringify([token, accountId]));
    process.exit(0);
  } catch {
    // OAuth errors may contain credential details. The launcher reports a fixed message.
    process.exit(1);
  }
}
