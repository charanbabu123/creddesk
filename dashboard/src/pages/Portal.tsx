import { useEffect, useRef, useState } from "react";
import {
  escalate,
  feedback,
  identities,
  sendMessage,
  startSession,
  type AssistEvent,
  type Citation,
  type Identity,
  type Session,
} from "../assist";

// A mock provider portal (generic, no third-party branding) with the CredDesk help widget
// (SPEC §17). The identity selector simulates the logged-in user; the server decides what that
// user may see.

interface Message {
  id: string;
  role: "user" | "assistant" | "system";
  text: string;
  citations?: Citation[];
  kind?: string;
  askFeedback?: boolean;
}

const STAGES: Record<string, string> = {
  received: "Reading your question…",
  verifying: "Checking your account access…",
  searching: "Searching the help center…",
  looking_up: "Looking up your application…",
  composing: "Writing an answer…",
  checking: "Checking the answer against our sources…",
  escalating: "Creating a support request…",
};

function safeHref(url: string): string | undefined {
  // Only http(s) links are clickable; anything else (javascript:, data:) is shown as text.
  return /^https?:\/\//i.test(url) ? url : undefined;
}

export function Portal() {
  const [people, setPeople] = useState<Identity[]>([]);
  const [identityId, setIdentityId] = useState("");
  const [session, setSession] = useState<Session | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [stage, setStage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [ticket, setTicket] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(true);
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    identities()
      .then((list) => {
        setPeople(list);
        if (list.length) setIdentityId(list[0].id);
      })
      .catch(() => setError("The help widget is unavailable right now."));
  }, []);

  // Block body on purpose: an effect must return nothing or a cleanup function, and current
  // Chrome returns a Promise from scrollIntoView(). Returning it made React call the Promise as a
  // cleanup on the next update, which crashed the whole page (blank screen after "Send").
  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, stage]);

  const add = (m: Message) => setMessages((prev) => [...prev, m]);

  const begin = async () => {
    setError(null);
    setTicket(null);
    setMessages([]);
    try {
      const s = await startSession(identityId);
      setSession(s);
      add({
        id: "hello",
        role: "system",
        text:
          `Hi ${s.display_name}. I'm the CredDesk AI assistant, not a person. I can answer ` +
          "questions from our help articles and, once your access is confirmed, about your own " +
          "applications. You can ask for a person at any time.",
      });
    } catch {
      setError("Could not start a session.");
    }
  };

  const onEvent = (e: AssistEvent) => {
    switch (e.event) {
      case "progress":
        setStage(e.data.stage);
        break;
      case "answer":
        setStage(null);
        add({
          id: String(e.data.message_id),
          role: "assistant",
          text: e.data.text,
          citations: e.data.citations,
          kind: e.data.kind,
          askFeedback: e.data.kind === "answer",
        });
        break;
      case "escalated":
        setStage(null);
        setTicket(e.data.ticket_key);
        add({
          id: `esc-${e.data.ticket_key}`,
          role: "system",
          text:
            e.data.message ??
            `A person will follow up. Your request number is ${e.data.ticket_key}.`,
        });
        break;
      case "error":
        setStage(null);
        add({ id: `err-${Date.now()}`, role: "system", text: e.data.message });
        break;
      case "done":
        setStage(null);
        break;
    }
  };

  const send = async () => {
    if (!session || !input.trim() || busy) return;
    const text = input.trim();
    setInput("");
    add({ id: `u-${Date.now()}`, role: "user", text });
    setBusy(true);
    try {
      await sendMessage(session, text, onEvent);
    } catch {
      add({ id: `err-${Date.now()}`, role: "system", text: "Something went wrong. Please retry." });
    } finally {
      setBusy(false);
      setStage(null);
    }
  };

  const answerFeedback = async (messageId: string, solved: boolean) => {
    if (!session) return;
    setMessages((prev) => prev.map((m) => (m.id === messageId ? { ...m, askFeedback: false } : m)));
    setBusy(true);
    if (!solved) setStage("escalating");
    try {
      const result = await feedback(session, solved);
      if (result.ticket_key) {
        setTicket(result.ticket_key);
        add({
          id: `fb-${messageId}`,
          role: "system",
          text: `Sorry that didn't solve it. A person will follow up on request ${result.ticket_key}.`,
        });
      } else {
        add({ id: `fb-${messageId}`, role: "system", text: "Glad that helped." });
      }
    } catch {
      add({ id: `fb-err-${messageId}`, role: "system", text: "Could not record that." });
    } finally {
      setBusy(false);
      setStage(null);
    }
  };

  const talkToPerson = async () => {
    if (!session || busy) return;
    setBusy(true);
    setStage("escalating");
    try {
      const result = await escalate(session);
      setTicket(result.ticket_key);
      add({
        id: `esc-${result.ticket_key}`,
        role: "system",
        text: `A person will follow up. Your request number is ${result.ticket_key}.`,
      });
    } catch {
      add({ id: `esc-err-${Date.now()}`, role: "system", text: "Could not create a request." });
    } finally {
      setBusy(false);
      setStage(null);
    }
  };

  return (
    <div className="portal">
      <header className="portal-bar">
        <strong>Provider Portal</strong>
        <span className="muted">Demo environment · synthetic data</span>
      </header>
      <main className="portal-main">
        <h2>My applications</h2>
        <p className="muted">
          This is a mock portal page. Choose a demo identity to simulate the signed-in user, then
          use the help widget.
        </p>
        <label className="identity">
          Signed in as{" "}
          <select
            value={identityId}
            onChange={(e) => {
              setIdentityId(e.target.value);
              setSession(null);
              setMessages([]);
            }}
          >
            {people.map((p) => (
              <option key={p.id} value={p.id}>
                {p.display_name} ({p.persona.replace(/_/g, " ")})
              </option>
            ))}
          </select>
        </label>
        {error && <p className="error">{error}</p>}
      </main>

      <aside className={`widget ${open ? "open" : ""}`} aria-label="Help widget">
        <button className="widget-toggle" onClick={() => setOpen(!open)}>
          {open ? "Close help" : "Need help?"}
        </button>
        {open && (
          <div className="widget-body">
            <div className="widget-title">
              Help · <span className="muted">AI assistant</span>
            </div>
            {!session ? (
              <button className="primary" onClick={() => void begin()} disabled={!identityId}>
                Start a conversation
              </button>
            ) : (
              <>
                <div className="messages" aria-live="polite">
                  {messages.map((m) => (
                    <div key={m.id} className={`msg msg-${m.role}`}>
                      <div className="msg-text">{m.text}</div>
                      {m.citations && m.citations.length > 0 && (
                        <ol className="citations">
                          {m.citations.map((c, i) => {
                            const href = safeHref(c.url);
                            const label = c.section ? `${c.title} — ${c.section}` : c.title;
                            return (
                              <li key={i}>
                                {href ? (
                                  <a href={href} target="_blank" rel="noreferrer noopener">
                                    {label}
                                  </a>
                                ) : (
                                  <span title={c.url}>{label}</span>
                                )}
                              </li>
                            );
                          })}
                        </ol>
                      )}
                      {m.askFeedback && (
                        <div className="feedback">
                          Did this solve it?{" "}
                          <button onClick={() => void answerFeedback(m.id, true)} disabled={busy}>
                            Yes
                          </button>{" "}
                          <button onClick={() => void answerFeedback(m.id, false)} disabled={busy}>
                            No
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                  {stage && <div className="stage">{STAGES[stage] ?? "Working…"}</div>}
                  <div ref={endRef} />
                </div>
                {ticket && (
                  <div className="ticket">
                    Request <strong>{ticket}</strong> created. A person will reply.
                  </div>
                )}
                <form
                  className="composer"
                  onSubmit={(e) => {
                    e.preventDefault();
                    void send();
                  }}
                >
                  <textarea
                    value={input}
                    maxLength={2000}
                    placeholder="Ask a question…"
                    onChange={(e) => setInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.shiftKey) {
                        e.preventDefault();
                        void send();
                      }
                    }}
                  />
                  <div className="composer-actions">
                    <button type="button" onClick={() => void talkToPerson()} disabled={busy}>
                      Talk to a person
                    </button>
                    <button className="primary" type="submit" disabled={busy || !input.trim()}>
                      Send
                    </button>
                  </div>
                </form>
                <p className="fineprint">
                  Don't share Social Security numbers or patient details here.
                </p>
              </>
            )}
          </div>
        )}
      </aside>
    </div>
  );
}
