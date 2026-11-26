---
title: Identity verification policy
audience: internal
synthetic: true
owner: support-ops
updated_at: 2026-11-26
---

# Identity verification policy

Internal policy for agents and CredDesk (SPEC §14). Synthetic. Application and account data are
shared only with a requester who is verified for that practitioner.

## Who is verified

- **The practitioner:** the requester's email is the practitioner's email on file.
- **A linked provider admin:** the requester's email belongs to a provider admin linked to the
  practitioner, and the request names the practitioner by NPI, application id or full name, and
  that identifier resolves to exactly one practitioner linked to that admin.
- Anyone else is not verified: other office staff, a personal address the practitioner never
  registered, a health plan, a family member.

## Ambiguous matches

- If a linked admin names a practitioner by a name that matches more than one linked practitioner,
  don't pick one. Draft a reply asking for the practitioner's NPI or application id.

## Strength

- **Weak (email match):** email and portal tickets. Share application statuses, per-plan statuses
  and the types of missing items only, and reply to the registered address.
- **Strong (widget session):** the requester is signed in to the provider portal. Item descriptions
  may also be shared.
- Sender authentication (SPF/DKIM) is not available to CredDesk, so email requesters are at most
  weak.

## When verification fails

- Reply with the safe-reply macro, worded the same whether or not the practitioner exists. Never
  confirm or deny that a practitioner, application or account exists.
- Never share another practitioner's data, even with a verified admin who manages both.
- Never ask for or accept an SSN or a date of birth to verify identity. If a requester sends one,
  don't repeat it.
