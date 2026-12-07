from .. import crypto
from .base import Connector, ConnectorError
from .box import BoxConnector
from .gdrive import GDriveConnector
from .immich import ImmichConnector
from .local import LocalConnector
from .nextcloud import NextcloudConnector
from .onedrive import OneDriveConnector

REGISTRY = {c.kind: c for c in (NextcloudConnector, ImmichConnector, BoxConnector, GDriveConnector, OneDriveConnector, LocalConnector)}


def kinds():
    return [{"kind": c.kind, "label": c.label, "roles": list(c.roles), "fields": c.FIELDS} for c in REGISTRY.values()]


def build(row) -> Connector:
    cls = REGISTRY.get(row["kind"])
    if not cls:
        raise ConnectorError(f"unknown connector kind {row['kind']}")
    return cls(crypto.dec(row["config"]) or {}, conn_id=row["id"])
