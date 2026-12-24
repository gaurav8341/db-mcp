import json
from urllib.parse import quote

import httpx

from .base import BaseClient

ROW_LIMIT = 500

# Read-only by construction: this client only ever issues GET, and only to these
# management API resources. It never calls /api/queues/<vhost>/<queue>/get, which
# reads (and briefly removes) message bodies.
RESOURCES = ("overview", "vhosts", "queues", "consumers", "exchanges", "bindings",
             "connections", "nodes")

QUEUE_FIELDS = (
    "name", "vhost", "state", "type", "node", "policy", "consumers",
    "messages_ready", "messages_unacknowledged", "messages", "idle_since",
)


def _rate(stats: dict, key: str):
    return (stats.get(key + "_details") or {}).get("rate")


class RabbitMQClient(BaseClient):
    """
    Read-only probe on the RabbitMQ management HTTP API.

    The query is JSON:
      {"resource": "queues", "vhost": "uphost", "name_prefix": "qp-"}
      {"resource": "queues", "vhost": "uphost", "name": "qp-med"}
      {"resource": "queues", "vhost": "uphost", "name_contains": "webhook"}
      {"resource": "queues", "vhost": "uphost"}   (all queues; celeryev.* and *.pidbox
                                                    are hidden unless "include_internal": true)
      {"resource": "consumers", "vhost": "uphost", "queue": "qp-med"}
      {"resource": "exchanges", "vhost": "uphost", "name_prefix": "eis."}
                                (also name / name_contains; the default "" exchange and
                                 amq.* are hidden unless "include_internal": true)
      {"resource": "bindings", "vhost": "uphost", "source": "eis.orders"}
      {"resource": "bindings", "vhost": "uphost", "destination": "orders_biz_1"}
                                (routing_key and arguments show what each binding matches,
                                 e.g. the biz_id header of a headers exchange)
      {"resource": "connections", "vhost": "uphost", "peer_host": "172.23.174.213"}
                                (also user / state; shows channels, state, traffic rates and the
                                 client product. state "blocked"/"blocking" means the broker is
                                 refusing publishes)
      {"resource": "nodes"}     (health per broker node: memory/disk alarms, free disk, fds,
                                 sockets, uptime; "alarms" lists what is set)
      {"resource": "vhosts"}  or  {"resource": "overview"}
    "vhost" falls back to the datasource's "vhost" setting.
    """

    def connect(self) -> None:
        self._base_url = self.cfg["url"].rstrip("/")
        self._auth = (self.cfg["user"], self.cfg["password"])
        self._http = httpx.Client(auth=self._auth, timeout=30)

    def _get(self, path: str):
        res = self._http.get(f"{self._base_url}/api/{path}")
        if res.status_code == 401:
            raise PermissionError(
                "RabbitMQ rejected the login (401). The user needs the 'monitoring' "
                "(or 'management') tag: " + res.text[:200]
            )
        res.raise_for_status()
        return res.json()

    def execute(self, query: str) -> tuple[list[dict], bool]:
        spec = json.loads(query)
        resource = spec.get("resource")
        if resource not in RESOURCES:
            raise ValueError(f"resource must be one of {list(RESOURCES)}")

        vhost = spec.get("vhost") or self.cfg.get("vhost")
        if resource == "overview":
            data = self._get("overview")
            rows = [{
                "rabbitmq_version": data.get("rabbitmq_version"),
                "cluster_name": data.get("cluster_name"),
                "queue_totals": data.get("queue_totals"),
                "object_totals": data.get("object_totals"),
            }]
        elif resource == "vhosts":
            rows = [{"name": v["name"]} for v in self._get("vhosts")]
        elif resource == "queues":
            rows = self._queues(vhost, spec)
        elif resource == "exchanges":
            rows = self._exchanges(vhost, spec)
        elif resource == "bindings":
            rows = self._bindings(vhost, spec)
        elif resource == "connections":
            rows = self._connections(vhost, spec)
        elif resource == "nodes":
            rows = self._nodes()
        else:
            rows = self._consumers(vhost, spec)

        truncated = len(rows) > ROW_LIMIT
        return rows[:ROW_LIMIT], truncated

    def _queues(self, vhost, spec) -> list[dict]:
        if not vhost:
            raise ValueError("vhost is required for queues")
        if spec.get("name"):
            data = [self._get(f"queues/{quote(vhost, safe='')}/{quote(spec['name'], safe='')}")]
        else:
            data = self._get(f"queues/{quote(vhost, safe='')}")
        prefix = spec.get("name_prefix")
        contains = spec.get("name_contains")
        include_internal = spec.get("include_internal", False)
        rows = []
        for q in data:
            name = q["name"]
            if prefix and not name.startswith(prefix):
                continue
            if contains and contains not in name:
                continue
            if not include_internal and (name.startswith("celeryev.") or name.endswith(".pidbox")):
                continue
            row = {k: q.get(k) for k in QUEUE_FIELDS}
            stats = q.get("message_stats") or {}
            for key in ("publish", "deliver_get", "ack", "redeliver"):
                row[key + "_total"] = stats.get(key)
                row[key + "_rate"] = _rate(stats, key)
            row["message_ttl_ms"] = (q.get("effective_policy_definition") or {}).get("message-ttl")
            rows.append(row)
        return rows

    def _exchanges(self, vhost, spec) -> list[dict]:
        if not vhost:
            raise ValueError("vhost is required for exchanges")
        data = self._get(f"exchanges/{quote(vhost, safe='')}")
        name_eq = spec.get("name")
        prefix = spec.get("name_prefix")
        contains = spec.get("name_contains")
        include_internal = spec.get("include_internal", False)
        rows = []
        for e in data:
            name = e["name"]
            if name_eq and name != name_eq:
                continue
            if prefix and not name.startswith(prefix):
                continue
            if contains and contains not in name:
                continue
            if not include_internal and (name == "" or name.startswith("amq.")):
                continue
            stats = e.get("message_stats") or {}
            rows.append({
                "name": name,
                "vhost": e.get("vhost"),
                "type": e.get("type"),
                "durable": e.get("durable"),
                "internal": e.get("internal"),
                "alternate_exchange": (e.get("arguments") or {}).get("alternate-exchange"),
                "arguments": e.get("arguments"),
                "publish_in_total": stats.get("publish_in"),
                "publish_out_total": stats.get("publish_out"),
            })
        return rows

    def _bindings(self, vhost, spec) -> list[dict]:
        if not vhost:
            raise ValueError("vhost is required for bindings")
        data = self._get(f"bindings/{quote(vhost, safe='')}")
        source = spec.get("source")
        destination = spec.get("destination")
        include_internal = spec.get("include_internal", False)
        rows = []
        for b in data:
            if source is not None and b.get("source") != source:
                continue
            if destination is not None and b.get("destination") != destination:
                continue
            # the default exchange ("") has an implicit binding per queue; it is noise
            if not include_internal and b.get("source") == "":
                continue
            rows.append({
                "source": b.get("source"),
                "destination": b.get("destination"),
                "destination_type": b.get("destination_type"),
                "routing_key": b.get("routing_key"),
                "arguments": b.get("arguments"),
            })
        return rows

    def _connections(self, vhost, spec) -> list[dict]:
        # connections are listed for the whole broker; narrow by vhost only when asked
        data = self._get("connections")
        wanted_vhost = spec.get("vhost")
        peer_host = spec.get("peer_host")
        user = spec.get("user")
        state = spec.get("state")
        rows = []
        for c in data:
            if wanted_vhost and c.get("vhost") != wanted_vhost:
                continue
            if peer_host and c.get("peer_host") != peer_host:
                continue
            if user and c.get("user") != user:
                continue
            if state and c.get("state") != state:
                continue
            props = c.get("client_properties") or {}
            rows.append({
                "name": c.get("name"),
                "vhost": c.get("vhost"),
                "user": c.get("user"),
                "peer_host": c.get("peer_host"),
                "state": c.get("state"),
                "channels": c.get("channels"),
                "connected_at": c.get("connected_at"),
                "client_product": props.get("product"),
                "recv_bytes_rate": _rate(c, "recv_oct"),
                "send_bytes_rate": _rate(c, "send_oct"),
            })
        return rows

    def _nodes(self) -> list[dict]:
        rows = []
        for n in self._get("nodes"):
            alarms = [name for name, key in (("memory", "mem_alarm"), ("disk", "disk_free_alarm"))
                      if n.get(key)]
            rows.append({
                "name": n.get("name"),
                "running": n.get("running"),
                "uptime_ms": n.get("uptime"),
                "alarms": alarms,
                "mem_used": n.get("mem_used"),
                "mem_limit": n.get("mem_limit"),
                "disk_free": n.get("disk_free"),
                "disk_free_limit": n.get("disk_free_limit"),
                "fd_used": n.get("fd_used"),
                "fd_total": n.get("fd_total"),
                "sockets_used": n.get("sockets_used"),
                "sockets_total": n.get("sockets_total"),
                "partitions": n.get("partitions"),
            })
        return rows

    def _consumers(self, vhost, spec) -> list[dict]:
        if not vhost:
            raise ValueError("vhost is required for consumers")
        data = self._get(f"consumers/{quote(vhost, safe='')}")
        queue = spec.get("queue")
        rows = []
        for c in data:
            name = (c.get("queue") or {}).get("name")
            if queue and name != queue:
                continue
            ch = c.get("channel_details") or {}
            rows.append({
                "queue": name,
                "peer_host": ch.get("peer_host"),
                "connection": ch.get("connection_name"),
                "consumer_tag": c.get("consumer_tag"),
                "active": c.get("active"),
                "ack_required": c.get("ack_required"),
                "prefetch_count": c.get("prefetch_count"),
            })
        return rows

    def close(self) -> None:
        self._http.close()
