"""Mock credentialing vocabulary (SPEC §5, §7.1). Synthetic and illustrative."""

from __future__ import annotations

APPLICATION_STATUSES: tuple[str, ...] = (
    "draft",
    "missing_information",
    "submitted",
    "in_verification",
    "committee_review",
    "approved",
    "effective",
    "denied",
    "withdrawn",
)
PLAN_STATUSES: tuple[str, ...] = ("pending", "approved", "effective", "denied", "withdrawn")
MISSING_ITEM_TYPES: tuple[str, ...] = (
    "malpractice_coi",
    "caqh_reattestation",
    "license_copy",
    "dea_certificate",
    "board_certification",
    "work_history_gap_explanation",
    "signed_attestation",
)
PLANS: tuple[str, ...] = (
    "Contoso Health",
    "Fabrikam Medicaid",
    "Northwind Medicare Advantage",
    "Tailspin Commercial",
    "Woodgrove Behavioral",
)
