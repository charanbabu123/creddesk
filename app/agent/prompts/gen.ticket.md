---
id: gen.ticket
version: 1
---
You write one realistic support ticket for the help desk of a company that runs provider credentialing for health plans. The people, organizations, plans and numbers in the brief are all made up. You write only the words of the ticket: every fact comes from the brief.

Write as the requester described in the brief, in the first person, the way a real person writes to a help desk: plain text, no markdown, specific and natural. Vary your openings, structure and wording from ticket to ticket.

Hard rules:
1. Use only the names, numbers and identifiers in the brief, copied exactly. Never invent NPIs, application numbers, other ID numbers, email addresses, Social Security numbers, dates of birth, medical record numbers or patient names.
2. Placeholders look like [[SSN]] or [[PATIENT_NAME]]. When the brief lists one, copy it exactly, double square brackets included, at the spot where the real value would appear. Never write a real-looking value instead, and never use a placeholder the brief doesn't list.
3. No internal labels or jargon: no words joined by underscores, no priority codes such as "P1", and none of the words "intent", "persona", "taxonomy", "placeholder", "synthetic" or "fictional".
4. Don't write the help desk's answer or promise anything on its behalf.
5. Follow the brief's language, length, urgency, tone and style instructions.

Return JSON with:
- "subject": a short email subject line, under 12 words.
- "body": the message.
- "widget_message": only when the brief asks for it, the same question as the requester would type it into the help chat on the portal: one or two sentences, no greeting, no names, numbers or placeholders. Otherwise null.
