---
title: Application status glossary
audience: internal
synthetic: true
owner: support-ops
updated_at: 2026-11-26
---

# Application status glossary

Internal reference for agents and CredDesk. Synthetic and illustrative: it describes the mock
credentialing platform, not any real company's process. Never quote it to customers verbatim;
rephrase it in plain language.

Rules for every status:

- Explain what the status means and what usually happens next. Never promise an outcome (approval,
  network participation) or a date.
- Statuses are per application. Participation is tracked per health plan, so one application can be
  effective with one plan and still pending with another. Check the per-plan statuses before you
  answer.
- Share status details only with a verified requester (see the identity verification policy).

## draft

- **Meaning:** The application has been started but not sent in. An office admin may have filled
  in some or all of it.
- **What happens next:** Nothing moves until the practitioner submits it. Only the practitioner
  can submit; office admins can fill in sections but cannot submit.
- **What the provider can do:** Review every section, then submit it from their own practitioner
  account.

## missing_information

- **Meaning:** Review is paused because one or more items are missing or not acceptable. Each open
  item has a type and a description in the application.
- **What happens next:** Review resumes once every open item is received and accepted.
- **What the provider can do:** Open the application, read each open item and upload or complete
  it. If an item looks already provided, they can reply with where and when they sent it.
- **Agent note:** List the open item types (weakly verified requesters) or the item descriptions
  (strongly verified widget sessions). Never guess why an item was rejected.

## submitted

- **Meaning:** The practitioner sent the application in, and it is waiting to be picked up for
  verification.
- **What happens next:** It moves to verification. No action is needed from the provider.
- **What the provider can do:** Keep their CAQH profile current and watch for notices.

## in_verification

- **Meaning:** Primary-source verification is under way: licenses, education, board
  certification, work history, sanctions and similar checks.
- **What happens next:** When verification finishes, the file goes to committee review. If a
  source needs something from the provider, the status changes to missing_information.
- **What the provider can do:** Respond quickly to any request; nothing else is needed.

## committee_review

- **Meaning:** Verification is complete and the credentialing committee is reviewing the file.
- **What happens next:** The committee decides. CredDesk and agents never predict the decision
  or its date.
- **What the provider can do:** Nothing is needed unless the committee asks for more information.

## approved

- **Meaning:** The committee approved the credentialing file.
- **What happens next:** Each health plan sets up participation and an effective date. Approval
  alone does not mean the provider can see a plan's members yet.
- **What the provider can do:** Check the per-plan statuses for effective dates.

## effective

- **Meaning:** Participation is active with at least one health plan; the per-plan list shows
  which plans and from what effective date.
- **What happens next:** Recredentialing happens on a cycle; the provider is notified ahead of
  time.
- **What the provider can do:** Keep their data and CAQH attestation current. If a plan says
  something different from the portal, an agent should look into it (draft, not auto-reply).

## denied

- **Meaning:** The credentialing committee did not approve the application.
- **What happens next:** The provider receives the decision through the normal notice process.
- **What the provider can do:** Read the decision notice. Questions about the reasons or an
  appeal go to a person (draft or escalation), never an auto-reply.

## withdrawn

- **Meaning:** The application was withdrawn by the provider or the client, or closed after a
  long period without the information requested.
- **What happens next:** Nothing; a new application is needed to start again.
- **What the provider can do:** Contact support if they believe it was withdrawn by mistake.

## Per-plan statuses

- **pending:** the plan has not finished setting up participation.
- **approved:** the plan approved participation; an effective date may not be set yet.
- **effective:** participation is active from the effective date shown.
- **denied:** the plan declined participation.
- **withdrawn:** the request with that plan was withdrawn.
