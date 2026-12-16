import { getIdentity } from "../cursor/identity.js";
import readline from "node:readline";

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

for await (const line of rl) {
  let safe;
  try {
    const parsed = JSON.parse(line);
    const headers = parsed && typeof parsed === "object" ? parsed : {};
    const identity = await getIdentity(headers);
    if (!identity || identity.verified !== true) {
      const reason = identity && typeof identity.reason === "string" ? identity.reason : "unverified";
      safe = { verified: false, reason };
    } else {
      safe = {
        verified: true,
        sub: identity.sub,
        email: typeof identity.email === "string" ? identity.email : "",
        name: typeof identity.name === "string" ? identity.name : "",
        kind: identity.kind,
        stage: identity.stage === "preview" ? "preview" : "production",
      };
    }
  } catch {
    safe = { verified: false, reason: "verifier_failed" };
  }
  process.stdout.write(JSON.stringify(safe) + "\n");
}
