"""Effective settings for one lead: its flow (WaqFlow) or the global WaqSettings.

A lead that carries a campaign_id takes the on/off switch, the responsible
user, the stage, the template project fallback, every bot reply and the test
numbers from its flow only: an empty value there is never filled from the
global settings. A lead whose campaign_id has no flow (deleted after the lead
arrived) gets an all-empty, switched-off set: nothing is sent, the deal is not
moved. Everything else (sender, templates, buttons, caps, stop list, autostop,
reminders) stays global and is read from WaqSettings directly.

A lead without a campaign_id behaves exactly as before the flows existed.
"""

from dataclasses import dataclass

REPLY_FIELDS = (
    "reply_qual",
    "reply_qual_question",
    "reply_bot",
    "reply_not_me",
    "reply_stop",
    "reply_who",
    "reply_company",
    "reply_clarify",
)


@dataclass(frozen=True)
class Effective:
    in_flow: bool
    enabled: bool
    responsible_user_id: int | None
    qualified_stage_id: str
    project_fallback: str
    reply_qual: str
    reply_qual_question: str
    reply_bot: str
    reply_not_me: str
    reply_stop: str
    reply_who: str
    reply_company: str
    # Flow only (WaqSettings has no such text): the clarifying question.
    reply_clarify: str
    # Normalized E.164 numbers of the test mode.
    test_phones: tuple = ()
    # Test mode on: the flow's test_phones field is not empty. With no number
    # readable from it (junk, blanks, text) nobody passes - it never means
    # "no restriction".
    test_restricted: bool = False

    def allows_phone(self, phone):
        return not self.test_restricted or phone in self.test_phones


def is_flow_lead(lead):
    """The lead came with a campaign_id (whether or not its flow still exists)."""
    return bool(lead.flow_id or (lead.campaign_id or "").strip())


def _from(source, in_flow, enabled, test_phones=(), test_restricted=False):
    return Effective(
        in_flow=in_flow,
        enabled=bool(enabled),
        test_restricted=bool(test_restricted),
        responsible_user_id=getattr(source, "responsible_user_id", None) or None,
        qualified_stage_id=(getattr(source, "qualified_stage_id", "") or "").strip(),
        project_fallback=(getattr(source, "project_fallback", "") or "").strip(),
        test_phones=tuple(test_phones),
        **{name: getattr(source, name, "") or "" for name in REPLY_FIELDS},
    )


def effective(cfg, lead):
    """Effective settings for `lead`. `cfg` (WaqSettings) is used only for a
    lead without a flow. The flow is read through `lead.flow` - fresh from the
    database for a lead row that was just (re)loaded."""
    if not is_flow_lead(lead):
        return _from(cfg, in_flow=False, enabled=cfg.enabled)
    flow = lead.flow if lead.flow_id else None
    if flow is None:
        return _from(None, in_flow=True, enabled=False)
    return _from(
        flow,
        in_flow=True,
        enabled=flow.enabled,
        test_phones=flow.test_phone_list(),
        test_restricted=flow.test_restricted(),
    )
