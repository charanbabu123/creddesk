---
title: Roster files for client organizations
audience: external
synthetic: true
owner: CredDesk project (synthetic help content)
updated_at: 2026-11-27
kb_topics: [roster_format, roster_validation]
---

Client organizations can add or update many practitioners at once by uploading a roster file
instead of entering each practitioner by hand.

## File format

Use the CSV template from the Rosters tab. Required columns:

- NPI
- First name and last name
- Specialty
- Practice address
- Tax ID
- Effective date, written as YYYY-MM-DD

Save the file as UTF-8 CSV. Each row is one practitioner at one location.

## Validation errors

| Code | Meaning |
|---|---|
| ROS-301 | A required column is missing or misnamed |
| ROS-302 | An NPI fails the check-digit test |
| ROS-303 | The same NPI and location appear twice |
| ROS-304 | A date is not in YYYY-MM-DD format |

Rows with errors are skipped; the rest of the file is processed. Download the error report from the
Rosters tab, fix the rows and upload only those rows again.
