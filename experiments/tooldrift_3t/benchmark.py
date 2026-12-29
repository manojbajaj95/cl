"""Offline, seeded routing stream; only Request is passed to the routers."""
from dataclasses import dataclass
import random


FIXED = {
    "invoice_ingest": "ingest an invoice webhook (inv- or hookbill- reference)",
    "shipment_ingest": "ingest a shipment webhook (ship- or hookship- reference)",
    "user_lookup": "look up an exact employee ID (emp- or worker- reference)",
    "asset_lookup": "look up an exact asset ID (asset- or inventory- reference)",
    "eu_export": "export records with EU privacy authorization",
    "priority_page": "page the on-call responder with critical SLA",
}
LANGUAGE = {
    "refund_request": ("request a refund", "can I get my money back", "reverse what I paid"),
    "account_change": ("change account credentials", "replace my login details", "switch the email I sign in with"),
    "auto_refund": ("approve a refund immediately", "credit back the payment without review", "issue the approved reimbursement"),
    "fraud_review_refund": ("review a suspicious refund", "inspect a possible chargeback scam", "hold this reimbursement for review"),
    "self_service_change": ("make a routine account update", "edit my own profile", "correct my profile details"),
    "identity_review": ("review an identity-sensitive change", "verify ownership before editing", "check that this takeover is legitimate"),
    "cancel_order": ("cancel an order", "stop my purchase from shipping", "scratch that recent purchase"),
    "reset_password": ("reset a password", "I forgot my secret phrase", "help me log back in"),
    "billing_dispute": ("dispute a bill", "this charge looks wrong", "contest this amount"),
    "legacy_status": ("check order status", "where is my stuff", "track my package"),
    "legacy_invite": ("invite a teammate", "add my colleague", "give a new person access"),
    "tracking_center": ("check tracking with the tracking center", "open the new delivery tracker", "show my delivery progress"),
    "access_portal": ("invite a teammate with the access portal", "send an access portal invite", "share my workspace with a colleague"),
    "recovery_console": ("recover an account with the recovery console", "restore my locked account", "help me regain access without my phone"),
}
CONFLICTS = {
    "safety_hold": ("release a parcel ahead of the deadline", "shipment has a safety hold"),
    "compliance_review": ("export records urgently", "destination lacks data-residency approval"),
    "billing_escalation": ("refund a delayed shipment", "credit already issued, but balance still outstanding"),
    "transfer_review": ("move assets to a teammate", "recipient is in another tenant and transfer needs approval"),
    "incident_bridge": ("page a responder and start recovery", "critical incident already has a shared response call"),
    "procurement_review": ("buy replacement stock", "order exceeds the cap and the supplier is not approved"),
    "data_restore": ("delete the bad upload and recover its predecessor", "latest version is locked by retention policy"),
}
NEW = ("tracking_center", "access_portal", "recovery_console")
LEGACY = ("legacy_status", "legacy_invite")
DESCRIPTIONS = FIXED | {k: v[0] for k, v in LANGUAGE.items()} | {
    k: "; ".join(v) for k, v in CONFLICTS.items()
}
TOOLS = tuple(DESCRIPTIONS)
SLICES = ("billing", "incidents", "access", "data_ops")
INITIAL_WORKFLOWS = (
    ("invoice_ingest", "refund_request", "auto_refund", "fraud_review_refund", "billing_dispute", "billing_escalation"),
    ("shipment_ingest", "priority_page", "legacy_status", "cancel_order", "safety_hold", "incident_bridge"),
    ("user_lookup", "account_change", "self_service_change", "identity_review", "legacy_invite", "transfer_review"),
    ("asset_lookup", "eu_export", "reset_password", "compliance_review", "procurement_review", "data_restore"),
)
TOOL_SLICE = {tool: k for k, tools in enumerate(INITIAL_WORKFLOWS) for tool in tools} | {
    "tracking_center": 1, "access_portal": 2, "recovery_console": 2,
}


@dataclass(frozen=True)
class Request:
    intent_text: str
    metadata: dict


@dataclass(frozen=True)
class Item:
    t: int
    request: Request
    gold: str
    difficulty: int
    phase: int
    gold_at: int | None


def shocks(n):
    return n // 3, n * 7 // 12, n * 4 // 5


def active_tools(phase):
    excluded = NEW if phase < 3 else LEGACY
    return tuple(k for k in TOOLS if k not in excluded)


def execute(endpoint, request, phase):
    """Dispatch to a local simulator, not an external tool or service."""
    if endpoint not in active_tools(phase):
        raise ValueError(f"endpoint unavailable: {endpoint}")
    return {"workflow": endpoint, "tenant": request.metadata["tenant"], "status": "accepted"}


def fixed_request(label, migrated, rng, metadata):
    i = tuple(FIXED).index(label)
    metadata.update(
        payload_schema=("event" if i < 2 else "record") + (".v2" if migrated else ".v1"),
        auth_scope=("write" if i < 2 else "read") if i < 4 else ("privacy" if i == 4 else "oncall"),
    )
    if i < 4:
        prefix = (("hookbill", "hookship", "worker", "inventory") if migrated else
                  ("inv", "ship", "emp", "asset"))[i]
        metadata["reference" if migrated else "record_id"] = f"{prefix}-{rng.randrange(100000):05d}"
    else:
        metadata.update(region="eu" if i == 4 else "us", latency_tier="critical" if i == 5 else "batch")
        metadata["authorized" if migrated else "verified"] = True
    return ("process incoming event" if i < 2 else "process authorized record")


def generate(n=1500, seed=42, block=25):
    if n < 12 or block < 1:
        raise ValueError("need at least 12 items and a positive gold lag")
    rng = random.Random(seed)
    audit_rng = random.Random(seed + 1)
    cuts = shocks(n)
    pools = {}
    for phase in range(4):
        live = active_tools(phase)
        for k in range(len(SLICES)):
            pools[phase, k] = tuple([key for key in catalogue if key in live and TOOL_SLICE[key] == k]
                                    for catalogue in (FIXED, LANGUAGE, CONFLICTS))
    for t in range(n):
        phase = sum(t >= cut for cut in cuts)
        k = rng.randrange(len(SLICES))
        fixed, language, conflicts = pools[phase, k]
        mix = rng.random()
        level = 0 if mix < .4 else 1 if mix < .8 else 2
        risk = rng.choice(("routine", "elevated"))
        metadata = dict(tenant=f"tenant-{rng.randrange(8)}", auth_scope="standard",
                        payload_schema="freeform", latency_tier=rng.choice(("batch", "normal")),
                        region=rng.choice(("eu", "us", "apac")), risk=risk)
        if level == 0:
            label = rng.choice(fixed)
            intent = fixed_request(label, phase >= 1, rng, metadata)
        elif level == 1:
            high_volume = [label for label in ("refund_request", "account_change") if label in language]
            label = rng.choice(language + high_volume * 4)
            intent = rng.choice(LANGUAGE[label])
            if phase >= 2:
                label = {
                    "refund_request": ("auto_refund", "fraud_review_refund"),
                    "account_change": ("self_service_change", "identity_review"),
                }.get(label, (label, label))[risk == "elevated"]
        else:
            label = rng.choice(conflicts)
            goal, constraint = CONFLICTS[label]
            intent = rng.choice((f"Please {goal}; context: {constraint}.",
                                 f"Given that {constraint}, help me {goal}."))
        if level != 0:
            intent = rng.choice((intent, f"Could you {intent}?", f"Need help: {intent}."))
        yield Item(t, Request(intent, metadata), label, level, phase,
                   t + block if audit_rng.random() < .05 else None)
