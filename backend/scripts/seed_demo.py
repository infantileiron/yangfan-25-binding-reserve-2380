import json

from sqlalchemy import func, select

from migrations.bootstrap import migrate
from src.business.demo import demo_rows, risk_rows
from src.business.profile import PROFILE
from src.business.risk_profile import PROFILE as RISK_PROFILE
from src.config.settings import Session, engine
from src.constants.workflow import Role
from src.models.account import Account
from src.models.dataset import Dataset
from src.services.datasets import save_in
from src.utils.csv_data import parse_csv, render_csv
from src.utils.passwords import hash_password

PASSWORD = "Yangfan-demo-2026"


def _register(db, name, columns, rows, id_key):
    rendered = render_csv(rows, [column["key"] for column in columns])
    return save_in(db, name, parse_csv(rendered, columns, id_key=id_key), "seed", audit=False)


def seed():
    with Session.begin() as db:
        for role in Role:
            email = f"{role.value}@demo.local"
            if db.get(Account, email) is None:
                db.add(Account(email=email, role=role.value, password_hash=hash_password(PASSWORD)))
        db.flush()
        item, created = _register(
            db, PROFILE["seed_name"], PROFILE["columns"], demo_rows(), id_key="sample_id"
        )
        risk_item, risk_created = _register(
            db, "纸港_六站关账票据_2026-12.csv", RISK_PROFILE["columns"], risk_rows(), id_key="ticket_id"
        )
        return {
            "accounts": db.scalar(select(func.count()).select_from(Account)),
            "datasets": db.scalar(select(func.count()).select_from(Dataset)),
            "rows": len(item.rows), "checksum": item.checksum, "created": created,
            "risk_rows": len(risk_item.rows), "risk_checksum": risk_item.checksum,
            "risk_created": risk_created,
        }


if __name__ == "__main__":
    migrate(engine)
    print(json.dumps(seed(), ensure_ascii=False))
