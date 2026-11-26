# Setting up Jira Service Management for CredDesk (Day 2)

A checklist for configuring the sandbox JSM site by hand (SPEC §10, ADR-002). It takes about two
hours. JSM owns routing (JQL queues), queues and SLA timers. CredDesk only writes the fields in
`config/jsm_fields.yaml`, through its own Atlassian account, in the sandbox project only.

Facts were checked against Atlassian's documentation on 2026-11-26 (links inline). Items marked
**unverified** couldn't be confirmed from the docs; check them in the UI and correct this file.
Phase 3 starts with read-only checks that the site matches this document.

The examples use the project key `CRED`; if you pick another key, replace it everywhere.

## 0. Plan limits that matter

- JSM Free: 3 agents, unlimited customers. Jira Free: 10 users. CredDesk's account takes one of
  the 3 agent seats. ([plans](https://support.atlassian.com/jira-cloud-administration/docs/explore-jira-cloud-plans/))
- On Free, permissions, roles and issue security can't be customized; everyone with Jira access
  administers every space, but is not a global Jira admin.
  ([Free plan](https://support.atlassian.com/jira-cloud-administration/docs/what-is-the-free-jira-cloud-plan/))
- Automation on Free: 1,250 rule *steps* a month for JSM (150 for Jira), counted per subscription.
  Flows stop at the limit unless pay-as-you-go is on (it must stay off: no spending).
  ([usage](https://support.atlassian.com/cloud-automation/docs/how-is-my-usage-calculated/))
- **Unverified:** whether Free allows custom SLA goals and calendars (the plan table didn't load).
  If it doesn't, keep the default goals and note the gap here; CredDesk's SLA monitor still reads
  whatever JSM reports.

## 1. Site and projects

1. Create the JSM Free site, then add Jira Free to the same site.
2. Create the service space from a template and choose **company-managed**. The custom-field API,
   contexts and screens below only apply to company-managed spaces; team-managed spaces keep their
   own fields. ([templates](https://support.atlassian.com/jira-service-management-cloud/docs/create-a-project-using-a-service-project-template/),
   [team-managed fields](https://support.atlassian.com/jira-service-management-cloud/docs/customize-request-fields-in-next-gen-service-projects/))
3. Create two Jira projects for product intelligence (Phase 6) and put their keys in `.env`:
   `JIRA_ENG_PROJECT_KEY` (engineering) and `JIRA_OPS_PROJECT_KEY` (support ops).
4. Put the site URL (`https://<site>.atlassian.net`) in `.env` as `JSM_BASE_URL`. It never goes in
   a committed file.

## 2. CredDesk's own Atlassian account

CredDesk writes through its own account, never yours, so the changelog can tell AI changes from
people's (CLAUDE.md rule 5).

1. Sign up a new Atlassian account with your 6th address (the one not in `DEMO_EMAILS`), named
   e.g. "CredDesk AI".
2. Invite it to the site and make it an **agent** on the `CRED` service space.
3. Logged in **as CredDesk**, create an API token (Atlassian account settings → Security → API
   tokens). Put `JSM_EMAIL` (CredDesk's address) and `JSM_API_TOKEN` in `.env`. Never paste the
   token anywhere else.

## 3. Custom fields (bootstrap)

The bootstrap creates the nine custom fields (SPEC §10) and their options from
`config/jsm_fields.yaml` and `config/schema.yaml`, and writes `config/jsm_mapping.yaml`.

| field | type | values |
|---|---|---|
| Product area | select | schema `product_area` |
| Request intent | select | schema `intent` |
| Requester persona | select | schema `persona` |
| Product component | select | schema `component` |
| Root cause | select | schema `root_cause` |
| Resolution code | select | schema `resolution_code` |
| Customer tier | select | schema `customer_tier` |
| AI mode | select | auto, draft, escalate |
| AI confidence | number | — |

Creating fields, contexts and options needs the **Administer Jira** global permission
([fields API](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-fields/)),
which an agent doesn't have. As decided on 2026-11-26:

1. Grant CredDesk's account Jira admin for this one run: Atlassian Administration → Directory →
   Users → CredDesk AI → Grant access → **App admin** for Jira Administration (needs an
   organization admin, i.e. you).
   ([admin permissions](https://support.atlassian.com/user-management/docs/give-users-admin-permissions/))
2. Dry run, and review the output with Claude:
   `uv run python -m app.integrations.jsm.bootstrap`
3. Only after your OK: `uv run python -m app.integrations.jsm.bootstrap --apply`
   (it's idempotent: re-running it creates nothing new).
4. **Revoke** CredDesk's admin access straight away.
5. Commit `config/jsm_mapping.yaml` (field, context and option ids; no URLs or secrets).

## 4. Put the fields on the screens

A field must be on the issue's edit screen before the API can set it, and script access can't
bypass screens ([issues API](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/)).

1. Project settings → Screens: note the screens used by the service space's work types (view and
   edit).
2. Add the nine fields to those screens, but **not** to the customer request forms (customers
   never see or set them).
3. Alternatively, while CredDesk still has admin access, pass the screen ids to the bootstrap:
   `--apply --screen-ids 10001,10002` (adds each field to the first tab).

## 5. Request types

Create these six request types (SPEC §3, field 1). Each customer form has just Summary and
Description: **no priority** and none of CredDesk's fields.

| request type | schema value |
|---|---|
| Application status | application_status |
| Credentialing question | credentialing_question |
| Portal access | portal_access |
| Roster issue | roster_issue |
| API integration | api_integration |
| Other | other |

## 6. Priorities

Keep JSM's native priorities. CredDesk maps P0 → Highest, P1 → High, P2 → Medium, P3 → Low
(`config/jsm_fields.yaml`) and never sets Highest itself: a suggested P0 becomes High plus the
label `p0-suggested`, and a person confirms it.
([priorities](https://support.atlassian.com/jira-cloud-administration/docs/manage-priorities/))

## 7. Queues (JQL)

The queues don't overlap: Escalations and Needs triage come first, and the three pods exclude
them and each other. If a field name clashes with another field, use the `cf[...]` form from
`config/jsm_mapping.yaml` (key `jql`) instead of the quoted name.
([JQL fields](https://support.atlassian.com/jira-software-cloud/docs/jql-fields/),
[keywords](https://support.atlassian.com/jira-software-cloud/docs/jql-keywords/))

- **Escalations**
  `project = CRED AND resolution = Unresolved AND ("AI mode" = escalate OR labels = p0-suggested)`
- **Needs triage**
  `project = CRED AND resolution = Unresolved AND ("AI mode" is EMPTY OR labels = needs-human-triage) AND NOT ("AI mode" = escalate OR labels = p0-suggested)`
- **Integrations & Engineering**
  `project = CRED AND resolution = Unresolved AND "AI mode" in (auto, draft) AND (labels is EMPTY OR labels not in (p0-suggested, needs-human-triage)) AND ("Request intent" = api_integration OR "Root cause" = product_defect)`
- **Client Operations**
  `project = CRED AND resolution = Unresolved AND "AI mode" in (auto, draft) AND (labels is EMPTY OR labels not in (p0-suggested, needs-human-triage)) AND ("Request intent" = roster_error OR "Requester persona" = client_ops) AND "Request intent" != api_integration AND ("Root cause" is EMPTY OR "Root cause" != product_defect)`
- **Provider Support**
  `project = CRED AND resolution = Unresolved AND "AI mode" in (auto, draft) AND (labels is EMPTY OR labels not in (p0-suggested, needs-human-triage)) AND "Request intent" not in (api_integration, roster_error) AND ("Requester persona" is EMPTY OR "Requester persona" != client_ops) AND ("Root cause" is EMPTY OR "Root cause" != product_defect)`

Queues can be listed through the API but not created there, so create them in the UI.
([service desk API](https://developer.atlassian.com/cloud/jira/service-desk/rest/api-group-servicedesk/))
No auto-assignment rules this week: agents pull from the queues.

## 8. SLA goals and calendar

1. Create a calendar "CredDesk business hours": time zone America/New_York, Monday to Friday
   09:00–17:00, no holidays yet. Find calendars under the calendar icon on the SLAs page.
   ([calendars](https://support.atlassian.com/jira-service-management-cloud/docs/set-up-sla-calendars/))
2. Service space → Request management → SLAs → edit each SLA. Add one goal per priority with
   "Apply to work items" set to JQL ([goals](https://support.atlassian.com/jira-service-management-cloud/docs/set-up-sla-goals/)).
   The goals are SPEC §4's, all illustrative assumptions:

   | JQL | time to first response | time to resolution | calendar |
   |---|---|---|---|
   | `priority = Highest` | 30m | 4h | 24/7 |
   | `priority = High` | 1h | 8h (1 business day) | CredDesk business hours |
   | `priority = Medium` | 4h | 24h (3 business days) | CredDesk business hours |
   | `priority = Low` | 8h (1 business day) | 40h (5 business days) | CredDesk business hours |

3. Under "Pause counting time when", pause both SLAs in status **Waiting for customer**.
   ([conditions](https://support.atlassian.com/jira-service-management-cloud/docs/set-up-sla-conditions/))

## 9. System webhook

Jira admin → Settings → System → WebHooks → Create a WebHook
([webhooks](https://developer.atlassian.com/cloud/jira/platform/webhooks/)):

- URL: `https://<NGROK_DOMAIN>/webhooks/jsm` (your ngrok static domain).
- Secret: the value of `JSM_WEBHOOK_SECRET`. System webhooks support a secret: Jira signs each
  delivery with `X-Hub-Signature: sha256=<hmac>`, so no token goes in the URL. The secret can't be
  read back after saving.
- Events: Issue created, Issue updated, Comment created.
- JQL filter: `project = CRED`.
- Leave "Exclude body" off.

Each delivery carries `X-Atlassian-Webhook-Identifier`, which stays the same across retries, so
CredDesk deduplicates on it. Jira retries up to 5 times (on 408, 409, 425, 429, 5xx or timeouts,
5–15 minutes apart), so duplicates can happen. CredDesk drops events authored by its own account
(the loop guard).

## 10. Automation review

Space settings → Automation → Legacy automation. Turn off every default rule CredDesk doesn't need
(rule → "Rule enabled" off) ([disable a rule](https://support.atlassian.com/jira-service-management-cloud/docs/disable-an-automation-rule/)).
No rules are added for intake, routing or SLA alerts (ADR-002).

Rules to keep (the synthetic histories assume this behavior), with expected monthly runs:

| rule | why it stays | expected runs a month (assumption) |
|---|---|---|
| When a customer comments → transition to In progress | resumes work after Waiting for customer | ~1 per demo ticket reply, under 50 |
| When a customer comments on a resolved request → reopen | reopen flow | under 10 |

Record here any other rule you keep, with its expected runs, and keep the total far below the
1,250 steps.
([default rules](https://support.atlassian.com/jira/kb/unable-to-add-some-system-rules-in-jira-automation/))

## 11. Portal customers

Add one portal customer for each address in `DEMO_EMAILS` (4 practitioners and 1 provider admin):
Customers → Add customers. Don't write the addresses into this file or any other committed file.

## 12. Service desk id

With `.env` filled in, run:

`uv run python -m app.integrations.jsm.bootstrap --lookup-service-desk CRED`

It prints `JSM_SERVICE_DESK_ID=<id>`; put that in `.env`.
([service desk API](https://developer.atlassian.com/cloud/jira/service-desk/rest/api-group-servicedesk/))

## 13. Done when

- [ ] Company-managed `CRED` service space, plus the ENG and OPS Jira projects; keys in `.env`
- [ ] CredDesk's account is an agent; `JSM_EMAIL`, `JSM_API_TOKEN` and `JSM_BASE_URL` in `.env`
- [ ] Bootstrap applied, `config/jsm_mapping.yaml` committed, admin access revoked
- [ ] The nine fields on the view and edit screens, not on customer forms
- [ ] Six request types, with no priority on their forms
- [ ] Five JQL queues
- [ ] SLA goals per priority on the business-hours calendar, paused in Waiting for customer
- [ ] System webhook with the secret, JQL filter and three events
- [ ] Default automation reviewed; kept rules recorded in section 10
- [ ] Five portal customers; `JSM_SERVICE_DESK_ID` in `.env`
- [ ] ngrok static domain in `NGROK_AUTHTOKEN` and `NGROK_DOMAIN`
