import { freshSession } from "./auth";
import { SSEParser } from "./sse";
import type { ConversationSummary, FilterOptions, Message, RuntimeConfig, SSEMessage } from "./types";

const EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";

async function hexSha256(body: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function authenticatedFetch(
  config: RuntimeConfig,
  path: string,
  init: RequestInit = {},
): Promise<Response> {
  const session = await freshSession(config);
  if (!session) throw new Error("SESSION_EXPIRED");
  const body = typeof init.body === "string" ? init.body : "";
  const headers = new Headers(init.headers);
  headers.set("X-Cognito-Token", session.idToken);
  headers.set("Authorization", `Bearer ${session.idToken}`);
  headers.set("X-Amz-Content-Sha256", body ? await hexSha256(body) : EMPTY_SHA256);
  if (body) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { ...init, headers });
  if (response.status === 401) throw new Error("SESSION_EXPIRED");
  return response;
}

export async function listConversations(config: RuntimeConfig): Promise<ConversationSummary[]> {
  const response = await authenticatedFetch(config, "/api/conversations");
  if (!response.ok) throw new Error("Unable to load conversations");
  return ((await response.json()) as { conversations: ConversationSummary[] }).conversations;
}

/** Deliver each server-sent event in a streamed response as it arrives. */
async function readEventStream(response: Response, onEvent: (message: SSEMessage) => void): Promise<void> {
  if (!response.body) return;
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const parser = new SSEParser();
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    parser.push(decoder.decode(value, { stream: true })).forEach(onEvent);
  }
  parser.push(decoder.decode()).concat(parser.finish()).forEach(onEvent);
}

/**
 * Ask the backend to load its models and wake the database, reporting progress as `status`
 * events. Resolves when warm-up has finished. Best effort: never throws.
 */
export async function warmUpBackend(
  config: RuntimeConfig,
  onEvent: (message: SSEMessage) => void = () => {},
): Promise<void> {
  try {
    const response = await authenticatedFetch(config, "/api/warmup/stream", { method: "POST" });
    if (response.ok) await readEventStream(response, onEvent);
  } catch {
    // Warmup only improves first-question latency; failures must not affect the session.
  }
}

export interface ModelCatalog {
  default: string;
  models: { id: string; label: string }[];
}

export async function getModels(config: RuntimeConfig): Promise<ModelCatalog> {
  const response = await authenticatedFetch(config, "/api/models");
  if (!response.ok) throw new Error("Unable to load chat models");
  return response.json();
}

/** Shows and asset types a search can be limited to. */
export async function getFilterOptions(config: RuntimeConfig): Promise<FilterOptions> {
  const response = await authenticatedFetch(config, "/api/filters");
  if (!response.ok) throw new Error("Unable to load search filters");
  return (await response.json()) as FilterOptions;
}

export async function getConversation(config: RuntimeConfig, id: string): Promise<Message[]> {
  const response = await authenticatedFetch(config, `/api/conversations/${encodeURIComponent(id)}`);
  if (!response.ok) throw new Error("Unable to load conversation");
  const data = (await response.json()) as { conversation: { messages: Message[] } };
  return data.conversation.messages;
}

export async function deleteConversation(config: RuntimeConfig, id: string): Promise<void> {
  const response = await authenticatedFetch(config, `/api/conversations/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
  if (!response.ok) throw new Error("Unable to delete conversation");
}

export async function streamChat(
  config: RuntimeConfig,
  payload: Record<string, unknown>,
  onEvent: (message: SSEMessage) => void,
  signal?: AbortSignal,
): Promise<void> {
  const body = JSON.stringify(payload);
  const response = await authenticatedFetch(config, "/api/chat", { method: "POST", body, signal });
  if (response.status === 429 || response.status === 503) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "Chat is temporarily unavailable.");
  }
  if (!response.ok || !response.body) throw new Error(`Chat request failed (${response.status})`);
  await readEventStream(response, onEvent);
}

export async function imageToBase64(file: File): Promise<{ data: string; preview: string }> {
  const bitmap = await createImageBitmap(file);
  const canvas = document.createElement("canvas");
  canvas.width = 512;
  canvas.height = 512;
  const context = canvas.getContext("2d");
  if (!context) throw new Error("Image processing is unavailable");
  context.fillStyle = "#000";
  context.fillRect(0, 0, 512, 512);
  const scale = Math.min(512 / bitmap.width, 512 / bitmap.height);
  const width = bitmap.width * scale;
  const height = bitmap.height * scale;
  context.drawImage(bitmap, (512 - width) / 2, (512 - height) / 2, width, height);
  bitmap.close();
  const preview = canvas.toDataURL("image/jpeg", 0.85);
  return { data: preview.split(",")[1], preview };
}
