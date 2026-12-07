// Site adapters. Everything site-specific lives here; content.js / inject.js are generic.
// To support a new AI chat site, add an entry (selectors + request shape) and its host to manifest.json.
// eslint-disable-next-line no-unused-vars
const VEIL_SITES = {
  chatgpt: {
    label: "ChatGPT",
    hosts: ["chatgpt.com", "chat.openai.com"],
    // Each selector lists the older chatgpt.com layout first, then the current one (seen Dec 2026:
    // answers in [data-chatgpt-assistant-response], user turns in [data-user-message-bubble]).
    composer: '#prompt-textarea, div.ProseMirror[contenteditable="true"], textarea[name="prompt-textarea"], div[contenteditable="true"][data-composer-markdown], div[contenteditable="true"][role="textbox"][aria-label*="ChatGPT"]',
    sendButton: 'button[data-testid="send-button"], button#composer-submit-button, fieldset button[type="submit"], button[aria-label^="Send" i]',
    stopButton: 'button[data-testid="stop-button"], button[aria-label^="Stop" i]:not([data-composer-voice-start]):not([data-dictation-button])',
    fileInput: 'input[type="file"]:not([accept^="image"])',
    messages: '[data-message-author-role], [data-chatgpt-assistant-response], [data-user-message-bubble]',
    assistant: '[data-message-author-role="assistant"], [data-chatgpt-assistant-response]',
    copyButton: '[data-testid="copy-turn-action-button"], button[aria-label="Copy"], button[aria-label="Copy message"]',
    conversationId: () => (location.pathname.match(/\/c\/([\w-]+)/) || [])[1] || null,
    // Outbound chat request: which JSON strings carry user text.
    isChatRequest: (url, method) => method === "POST" && /\/backend-api\/(f\/)?conversation(\?|$)/.test(url),
    textSlots: body => {
      const slots = [];
      for (const m of body.messages || []) {
        const parts = m && m.content && m.content.parts;
        if (Array.isArray(parts)) parts.forEach((p, i) => { if (typeof p === "string") slots.push([parts, i]); });
      }
      return slots;
    },
    model: body => body.model || null,
    isUpload: (url, method) => (method === "PUT" || method === "POST") && /oaiusercontent\.com|\/backend-api\/files\/[^/]+\/upload/.test(url),
    extraHosts: ["oaiusercontent.com"], // uploads and generated files live here
  },
  // Local stand-in with ChatGPT's DOM + request shapes, used by the automated extension tests.
  mockchat: {
    label: "MockChat",
    hosts: ["localhost:8790", "127.0.0.1:8790"],
    composer: '#prompt-textarea',
    sendButton: 'button[data-testid="send-button"]',
    stopButton: 'button[data-testid="stop-button"]',
    fileInput: 'input[type="file"]',
    messages: '[data-message-author-role]',
    assistant: '[data-message-author-role="assistant"]',
    copyButton: '[data-testid="copy-turn-action-button"]',
    conversationId: () => new URLSearchParams(location.search).get("c") || "local",
    isChatRequest: (url, method) => method === "POST" && /\/backend-api\/conversation$/.test(new URL(url, location.href).pathname),
    textSlots: body => {
      const slots = [];
      for (const m of body.messages || []) {
        const parts = m && m.content && m.content.parts;
        if (Array.isArray(parts)) parts.forEach((p, i) => { if (typeof p === "string") slots.push([parts, i]); });
      }
      return slots;
    },
    model: body => body.model || null,
    isUpload: (url, method) => method === "PUT" && /\/upload\//.test(url),
  },
};

// claude.ai-style request bodies: user text can sit under several keys (prompt, content blocks,
// text files Claude reads in the browser and sends inline as attachments[].extracted_content).
// Walk the whole body and redact every string under these keys, so small shape changes still
// get caught instead of slipping through.
const VEIL_TEXT_KEYS = new Set(["prompt", "text", "extracted_content", "content"]);
function veilTextSlotsDeep(body) {
  const slots = [];
  const walk = (v, depth) => {
    if (!v || typeof v !== "object" || depth > 8) return;
    for (const k of Object.keys(v)) {
      const x = v[k];
      if (typeof x === "string" && (Array.isArray(v) ? false : VEIL_TEXT_KEYS.has(k)) && x.trim()) slots.push([v, k]);
      else if (x && typeof x === "object") walk(x, depth + 1);
    }
  };
  walk(body, 0);
  return slots;
}

VEIL_SITES.claude = {
  label: "Claude",
  hosts: ["claude.ai"],
  composer: '[data-testid="chat-input"], div[contenteditable="true"][aria-label*="prompt" i], div.ProseMirror[contenteditable="true"]',
  sendButton: 'button[data-testid="chat-input-send"], button[aria-label="Send message"], button[aria-label="Send Message"]',
  // the assistant message carries data-is-streaming="true" while the reply is still arriving
  stopButton: '[data-testid="assistant-message"][data-is-streaming="true"], [data-is-streaming="true"], button[aria-label^="Stop" i]',
  fileInput: 'input[data-testid="file-upload"], input[type="file"]',
  messages: '[data-testid="user-message"], [data-testid="assistant-message"], .font-claude-response, .font-claude-message',
  assistant: '[data-testid="assistant-message"], .font-claude-response, .font-claude-message',
  copyButton: '[data-testid="action-bar-copy"], button[aria-label="Copy"]',
  conversationId: () => (location.pathname.match(/\/chat\/([\w-]+)/) || [])[1] || null,
  // any write to a conversation (completion, retry, edit) is checked; only text keys are rewritten
  isChatRequest: (url, method) => ["POST", "PUT", "PATCH"].includes(method) && /\/api\/.*chat_conversations/.test(new URL(url, location.href).pathname),
  textSlots: veilTextSlotsDeep,
  model: body => body.model || null,
  // every file sent to Claude's API (multipart upload, convert, wiggle file store) must be one Veil produced
  isUpload: (url, method) => ["POST", "PUT"].includes(method) && /\/api\//.test(new URL(url, location.href).pathname),
};

// Local stand-in with claude.ai's DOM + request shapes, used by the automated extension tests.
VEIL_SITES.mockclaude = {
  ...VEIL_SITES.claude,
  label: "MockClaude",
  hosts: ["localhost:8791", "127.0.0.1:8791"],
  conversationId: () => "local",
};

function veilDetectSite() {
  const h = location.host;
  for (const [key, s] of Object.entries(VEIL_SITES)) if (s.hosts.includes(h)) return { key, ...s };
  return null;
}
