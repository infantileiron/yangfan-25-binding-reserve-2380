import json
from pathlib import Path

PROFILE = json.loads(Path(__file__).with_name("risk_profile.json").read_text(encoding="utf-8"))
