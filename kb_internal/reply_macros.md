---
title: Reply macros
audience: internal
synthetic: true
owner: support-ops
updated_at: 2026-11-26
---

# Reply macros

Internal macros for agents and CredDesk. Synthetic. Placeholders in angle brackets are filled by
code from verified data only.

## Safe reply (unverified requester)

Use it word for word whenever the requester isn't verified for the practitioner. It reads the same
whether or not the practitioner, application or account exists.

> Thanks for reaching out. To protect providers' information, we can only discuss an application
> with the practitioner or with an office administrator linked to their account. Please write to
> us from the email address registered for the practitioner, or ask a linked administrator to
> contact us and include the practitioner's NPI or application ID.

## Ask for the NPI (ambiguous match)

> Thanks for your message. More than one practitioner linked to your account matches that name.
> Please reply with the practitioner's NPI or application ID so we can look at the right
> application.

## Missing information

> The application is waiting for the following item(s): <item types>. Once they are received and
> accepted, review continues. You can upload them from the application page in the portal.

## Auto-reply footer

> This reply was written by CredDesk AI. Reply "agent" at any time to reach a person.

## Escalation acknowledgement

> Thank you for telling us. A member of our team is looking at this personally and will follow up
> with you.

## Non-English handoff

> Gracias por su mensaje. Un miembro de nuestro equipo le responderá. / Thank you for your message.
> A member of our team will reply to you.

## PII received

> For your security, please don't send Social Security numbers or dates of birth by email or ticket.
> We don't need them to answer this question.
