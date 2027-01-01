"""Settings, read from the environment (PROPOSAL_STORE_*) or passed in directly.

The command line also reads a `.env` file in the current folder (see `load_env_file`), so a
publisher keeps its settings in one file instead of exporting them. Copy `.env.example` to start.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, fields
from pathlib import Path

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def load_env_file(path: str | Path = ".env") -> dict[str, str]:
    """Set the variables in a `.env` file that the environment doesn't already have.

    A variable already in the environment always wins, so a one-off `PROPOSAL_STORE_AGENT= ...` or a
    value from Docker or CI overrides the file. Reads `KEY=value` lines, as Node's `--env-file` does:
    `#` comments, an optional `export`, and single- or double-quoted values (`\\n` in double quotes is
    a newline). A missing file is fine. Returns what it set.
    """
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return {}
    found: dict[str, str] = {}
    for line in text.splitlines():
        m = _LINE.match(line)
        if not m or line.lstrip().startswith("#"):
            continue
        key, value = m.group(1), m.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1].replace("\\n", "\n") if value[0] == '"' else value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        found[key] = value
    added = {k: v for k, v in found.items() if k not in os.environ}
    os.environ.update(added)
    return added


@dataclass
class Settings:
    db_path: str = "proposal-store.db"
    seller_id: str = "reg:example-publisher"
    seller_name: str = "Example Publisher"
    # The registrable domain that identifies the seller (spec §4.1.3), as in ads.txt and sellers.json.
    seller_domain: str = ""
    # Bookings at or above this total wait for a person to approve. None: only templates that ask.
    approval_threshold: float | None = 250_000.0
    # Counters a buyer may send. None: as many as it likes; the floor always holds.
    max_counter_rounds: int | None = None
    # The most any counteroffer may take off the price a proposal was sent with, in percent, whoever
    # answers it. The rate card's setting wins. None: down to the floor.
    max_counter_discount: float | None = 10.0
    # Floors stay seller-side unless the publisher chooses to publish them (spec §5.5.1 `min_rate`).
    expose_floor: bool = False
    # Send issued_from, the template a proposal was issued from. Off by default: two buyers who
    # compare issued_from would learn they were offered the same template.
    share_template_ref: bool = False
    deal_prefix: str = "OP"
    # Requests a minute from one buyer or marketplace, then 429. 0: no limit.
    rate_limit: int = 300
    # Launch modules to run: any of audiences, creatives. The core needs none.
    modules: str = "audiences,creatives"
    # Where bookings go: gam (Google Ad Manager, deal-ID path) or opendirect (an OpenDirect OMS).
    execution: str = "gam"
    # What to call that system in the console and to buyers. Empty uses the adapter's own label.
    execution_label: str = ""
    gam_network_code: str = "sandbox"
    # Agent module. Empty runs the store with no agent: the team answers every request.
    agent: str = ""  # rules | http | claude
    # off: a person answers. suggest: the agent asks and drafts, and a person sends. issue: drafts that
    # pass the checks go out. What is chosen in the console wins over this.
    agent_mode: str = "suggest"
    # Questions the agent may put to one buyer about one request, with no person involved, before it is
    # the team's turn. 0: the agent asks nothing.
    agent_questions: int = 3
    agent_url: str = ""  # http agent: the vendor's endpoint
    agent_token: str = ""  # http agent: sent as a bearer token
    agent_model: str = "claude-opus-5-5"  # claude agent
    agent_timeout: float = 60.0  # seconds; a slower agent is treated as a failure
    # Agent Registry, for looking up buyers: off | sandbox | temporary (anonymous, no setup) |
    # permanent (a Tools Portal token). What is saved in the console wins over these.
    registry: str = "off"
    registry_url: str = "https://registry.iabtechlab.ai"
    registry_token: str = ""  # permanent mode; keep it in .env or a secret store, never in git

    # Buyer Passport: the registry whose proofs this store trusts, e.g. https://registry.example.
    # Empty: off. With it, set the address buyers reach this store at; signatures are checked against it.
    passport_issuer: str = ""
    passport_url: str = ""
    # People sign in from Claude or ChatGPT with a code sent to their work email. Off by default. It needs
    # the two settings above, seller_domain, a mail server, and this store registered in the registry.
    passport_sign_in: bool = False
    # The mail server codes are sent through. Port 465 is TLS from the start; any other upgrades to it.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""  # keep it in .env or a secret store, never in git
    mail_from: str = ""  # e.g. Harbor Street Media <deals@harborstreet.example>

    @classmethod
    def from_env(cls, **overrides: object) -> Settings:
        values: dict[str, object] = {}
        for f in fields(cls):
            raw = os.environ.get(f"PROPOSAL_STORE_{f.name.upper()}")
            if raw is None:
                continue
            if f.name in ("approval_threshold", "max_counter_discount"):
                values[f.name] = None if raw.lower() in ("", "none", "off") else float(raw)
            elif f.name in ("max_counter_rounds", "agent_questions", "rate_limit", "smtp_port"):
                values[f.name] = int(raw)
            elif f.name == "agent_timeout":
                values[f.name] = float(raw)
            elif f.name in ("expose_floor", "share_template_ref", "passport_sign_in"):
                values[f.name] = raw.lower() in ("1", "true", "yes")
            else:
                values[f.name] = raw
        values.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**values)  # type: ignore[arg-type]
