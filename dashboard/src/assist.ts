// Help-widget client (SPEC §17). Messages stream back as server-sent events over a POST response,
// so the stream is parsed from fetch()'s ReadableStream (EventSource can only GET).

export interface Identity {
  id: string;
  display_name: string;
  persona: string;
}

export interface Session {
  session_id: string;
  csrf_token: string;
  display_name: string;
  persona: string;
}

export interface Citation {
  title: string;
  url: string;
  section?: string | null;
}

export type AssistEvent =
  | { event: "progress"; data: { stage: string } }
  | {
      event: "answer";
      data: { message_id: string | number; text: string; citations: Citation[]; kind: string };
    }
  | { event: "escalated"; data: { ticket_key: string; message?: string } }
  | { event: "error"; data: { message: string } }
  | { event: "done"; data: Record<string, never> };

async function json<T>(response: Response): Promise<T> {
  if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
  return (await response.json()) as T;
}

export async function identities(): Promise<Identity[]> {
  const body = await json<{ identities: Identity[] }>(await fetch("/assist/identities"));
  return body.identities;
}

export async function startSession(identityId: string): Promise<Session> {
  return json<Session>(
    await fetch("/assist/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ identity_id: identityId }),
    }),
  );
}

function csrfPost(session: Session, path: string, body: unknown): Promise<Response> {
  return fetch(`/assist/sessions/${encodeURIComponent(session.session_id)}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": session.csrf_token },
    body: JSON.stringify(body),
  });
}

export async function feedback(
  session: Session,
  solved: boolean,
): Promise<{ outcome: string; ticket_key?: string | null }> {
  return json(await csrfPost(session, "/feedback", { solved }));
}

export async function escalate(session: Session): Promise<{ ticket_key: string }> {
  return json(await csrfPost(session, "/escalate", {}));
}

/** Parse one SSE block ("event: x\ndata: {...}") into an event, or null for comments/keep-alives. */
export function parseBlock(block: string): AssistEvent | null {
  let event = "message";
  const data: string[] = [];
  for (const line of block.split(/\r?\n/)) {
    if (line.startsWith(":")) continue;
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
  }
  if (data.length === 0) return null;
  try {
    return { event, data: JSON.parse(data.join("\n")) } as AssistEvent;
  } catch {
    return null;
  }
}

export async function sendMessage(
  session: Session,
  text: string,
  onEvent: (e: AssistEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await fetch(
    `/assist/sessions/${encodeURIComponent(session.session_id)}/messages`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
        "X-CSRF-Token": session.csrf_token,
      },
      body: JSON.stringify({ text }),
      signal,
    },
  );
  if (!response.ok || !response.body) {
    onEvent({ event: "error", data: { message: `Request failed (${response.status}).` } });
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let index: number;
    while ((index = buffer.search(/\r?\n\r?\n/)) !== -1) {
      const block = buffer.slice(0, index);
      buffer = buffer.slice(index).replace(/^\r?\n\r?\n/, "");
      const parsed = parseBlock(block);
      if (parsed) onEvent(parsed);
    }
  }
  const tail = parseBlock(buffer);
  if (tail) onEvent(tail);
}
