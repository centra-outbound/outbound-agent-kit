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

# Accounts the gateway says are usable, with the daily volume the user agreed to.
listed = gateway.call("list_accounts")["data"]["accounts"]
accounts = [
    {"id": a["account_id"], "daily_capacity": 20, "eligible": a["status"] == "active" and a["usable_by_you"]}
    for a in listed if "linkedin" in a["capabilities"]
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

`daily_capacity` is a ceiling the user chooses, not a target. The gateway enforces its own hard limit per account regardless.

For LinkedIn, `alias["value"]` is the stored profile identifier. The send tool needs the member ID; resolve it first with the free `linkedin.get_profile` tool and use the ID it returns.

# Following up

Call this as often as you like (for example once a day). It plans at most one message per person and never a second while one is waiting.

```python
def followup_for(person, previous):
    # previous: {"step", "tool_id", "args", "sent_at"} of the last message this person was sent
    text = followup_drafts.get((person["id"], previous["step"] + 1))
    return {"text": text} if text else None      # None = no draft yet, nothing planned

report = campaigns.plan_followups(db, campaign_id, accounts, followup_for, wait_days=4, max_steps=3)
print(report)   # planned, completed, skipped (with reasons), deferred_no_capacity
```

- `wait_days` is the gap between one message and the next; `max_steps` counts every message, the first included.
- The follow-up goes out from the account that sent the first message. If that account has no room or is no longer usable, nothing is planned and the person is reported under `deferred_no_capacity`: a different account would open a second conversation.
- On LinkedIn it is sent with `linkedin.reply` in the existing chat. By email it is sent with `email.send` as a reply in the thread; the subject defaults to `Re: ` plus the original unless you return one.
- Planned follow-ups are not approved. Show them, then `approve --campaign NAME`.
- `skipped` reasons: `previous_not_confirmed` (the last send failed or its outcome is unknown: a person decides), `replied`, `suppressed`, `no_draft`.
