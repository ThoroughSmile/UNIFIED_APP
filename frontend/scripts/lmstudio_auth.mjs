const LM_STUDIO_API_TOKEN_PATTERN = /^sk-lm-[A-Za-z0-9]{8}:[A-Za-z0-9]{20}$/;

export function resolveLmStudioApiToken(providedToken, environmentToken = "") {
  const explicitToken = typeof providedToken === "string" ? providedToken.trim() : "";
  const fallbackToken = typeof environmentToken === "string" ? environmentToken.trim() : "";
  const token = explicitToken || fallbackToken;
  if (!token) return null;
  if (!LM_STUDIO_API_TOKEN_PATTERN.test(token)) {
    throw new Error(
      "The configured server credential is not a valid LM Studio API token. Reasoning-budget and SDK MCP requests require a token generated in LM Studio Developer → Server Settings → Manage Tokens; a generic Bearer API key cannot authenticate the SDK."
    );
  }
  return token;
}
