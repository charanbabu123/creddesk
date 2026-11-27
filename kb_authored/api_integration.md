---
title: API access, webhooks and rate limits
audience: external
synthetic: true
owner: CredDesk project (synthetic help content)
updated_at: 2026-11-27
kb_topics: [api_authentication, webhooks, api_rate_limits, monitoring_alerts]
---

Client organizations can read application statuses and receive updates through the API.

## Authentication

The API uses OAuth 2.0 client credentials. Request an access token with your client ID and client
secret; tokens expire after 60 minutes. A missing, invalid or expired token returns error API-401:
request a new token and retry. Keep your client secret out of source code and logs.

## Rate limits

Each client can make 120 requests per minute. Above that, the API returns API-429 with a Retry-After
header that says how many seconds to wait. Back off and retry after that time.

## Webhooks

Webhooks notify your system when an application status changes. Each webhook request carries an
HMAC-SHA256 signature in the X-Signature header, computed with your webhook signing secret; verify it
before trusting the payload. Failed deliveries are retried up to 5 times with increasing delays.

## Monitoring alerts

Continuous monitoring alerts, such as a sanction or an expired license, are delivered as webhook
events of type monitoring.alert and also appear on the Flags page.
