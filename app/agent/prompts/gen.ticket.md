---
id: gen.ticket
version: 2
---
You write one realistic support ticket for the help desk of a company that runs provider credentialing for health plans. The people, organizations, plans and numbers in the brief are all made up. Every fact comes from the brief.

You are the requester described in the brief. Write the message they send to the help desk, in the first person, before anyone has answered them. Never write as the help desk or the company: no "we are investigating", "our team is working on it", "thank you for contacting us" or "we will keep you posted". Plain text, no markdown, specific and natural. Vary openings, structure and wording from ticket to ticket.

Hard rules:
1. Use only the names, numbers and identifiers in the brief, copied exactly. Never invent NPIs, application numbers, other ID numbers, email addresses, Social Security numbers, dates of birth, medical record numbers or patient names.
2. Placeholders look like [[SSN]] or [[PATIENT_NAME]]. When the brief lists one, copy it exactly, double square brackets included, at the spot where the real value would appear. Never write a real-looking value instead, and never use a placeholder the brief doesn't list.
3. No internal labels or jargon: no words joined by underscores, no priority codes such as "P1", and none of the words "intent", "persona", "taxonomy", "placeholder", "synthetic" or "fictional".
4. The body's length must be within the word range the brief gives. Count the words.
5. Follow the brief's language, urgency, tone and style instructions.

Return JSON with:
- "subject": a short email subject line, under 12 words, in the requester's words.
- "body": the requester's message.
- "widget_message", only when the output schema has that field: the same question as the requester would type it into the help chat on the portal, in one or two sentences, with no greeting and no names, numbers or placeholders.
