"""The pinned product feature inventory, distinct from runtime completion."""
import csv
from pathlib import Path

PLAN_REPOSITORY = "https://github.com/muhwagwa0112/substance-mcp-development-plan"
PLAN_REVISION = "254ba75dced1e0c677eaf028ec9b2cd210db6110"


def feature_scope(product):
    with Path(__file__).with_name("feature_scope.csv").open(encoding="utf-8-sig", newline="") as stream:
        return [{key: value for key, value in row.items() if key != "implementation_status"}
                for row in csv.DictReader(stream) if row["product"].casefold() in {"common", product}]
