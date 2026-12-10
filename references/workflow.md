# Enrolling a list

Enrollment needs a draft per person, which you write, so it is called from Python rather than the command line.

```python
import os, sys
sys.path.insert(0, "scripts")
from kit import campaigns
from kit.db import connect
from kit.gateway import Gateway

db = connect(os.environ["OUTBOUND_DB"])
gateway = Gateway()

# The accounts the user chose for this campaign, out of those the gateway says are usable.
# The daily limit comes from the settings.
chosen = {"..."}   # account IDs the user named when you asked; never your own pick
listed = gateway.call("list_accounts")["data"]["accounts"]
accounts = [
    {"id": a["account_id"], "eligible": a["status"] == "active" and a["usable_by_you"]}
    for a in listed if a["account_id"] in chosen and "linkedin" in a["capabilities"]
]

drafts = {}   # person id -> text you wrote, grounded in real facts about that person

def message_for(person, alias):
    text = drafts.get(person["id"])
    return {"user_id": alias["value"], "text": text} if text else None   # None = no draft, not enrolled

campaign_id = campaigns.create_campaign(db, "Recruteurs Lyon", "linkedin")
report = campaigns.enroll(db, campaign_id, list_id, accounts, message_for, gateway=gateway)
print(report)   # enrolled, excluded (with reasons), deferred_no_capacity
```

Always pass `gateway=`. Without it, contact made from another machine or before a data loss is invisible.

The daily limit per account comes from the settings (`outbound.py settings`): 25 emails, 25 LinkedIn messages. To change it for every account, change the setting. Add `"daily_capacity": N` to one account only when the user wants a different limit for that account. Either way it is a ceiling, not a target, and the gateway enforces its own hard limit per account regardless.

Each message gets a time inside the sending window (08:00 to 18:00 on weekdays, in the user's time zone, unless the settings say otherwise), spread across the day. Enrolling in the afternoon uses what is left of the day; enrolling after hours starts the next working day. `enroll` and `plan_followups` raise `SettingsError` until the time zone is set.

For LinkedIn, `alias["value"]` is the stored profile identifier. The send tool needs the member ID; resolve it first with the free `linkedin.get_profile` tool and use the ID it returns.

# Following up

Call this as often as you like (for example once a day). It plans at most one message per person and never a second while one is waiting.

```python
def followup_for(person, previous):
    # previous: {"step", "tool_id", "args", "sent_at"} of the last message this person was sent
    text = followup_drafts.get((person["id"], previous["step"] + 1))
    return {"text": text} if text else None      # None = no draft yet, nothing planned

report = campaigns.plan_followups(db, campaign_id, accounts, followup_for)
print(report)   # planned, completed, skipped (with reasons), deferred_no_capacity
```

- By default a follow-up is planned 4 working days after the previous message, and a person gets 3 messages in all, the first included. Both come from the settings; `wait_days=` and `max_steps=` override them for one call.
- The follow-up goes out from the account that sent the first message. If that account has no room or is no longer usable, nothing is planned and the person is reported under `deferred_no_capacity`: a different account would open a second conversation.
- On LinkedIn it is sent with `linkedin.reply` in the existing chat. By email it is sent with `email.send` as a reply in the thread; the subject defaults to `Re: ` plus the original unless you return one.
- Pass the same accounts the user chose for the campaign.
- Planned follow-ups are not approved. Show them (`drafts --campaign NAME`), then `approve --campaign NAME`.
- `skipped` reasons: `previous_not_confirmed` (the last send failed or its outcome is unknown: a person decides), `replied`, `suppressed`, `no_draft`.
