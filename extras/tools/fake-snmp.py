#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["psycopg[binary]>=3.2"]
# ///
"""
fake-snmp: write fake SNMP data into Gondul's `snmp` table for testing.

The api-worker reads the newest row per device/interface from the last 15 minutes of
the `snmp` table. This tool writes rows in that format for every device Gondul knows
about (from the API's /api/public/switches), so the map and info boxes light up
without real switches.

By default everything is healthy. Induce fail states with --switch and --state:

    fake-snmp.py generate                                 # one healthy snapshot
    fake-snmp.py run                                      # keep writing every 30s
    fake-snmp.py run --switch e1-1 --state reboot
    fake-snmp.py run --switch e1-1,e1-2 --state lag-member-down --state reboot
    fake-snmp.py run --switch A --state sysname-mismatch  # on every switch
    fake-snmp.py run --switch e1-1 --state A              # every fail state on e1-1
    fake-snmp.py clear                                    # delete all fake rows

--switch and --state accept comma-separated values and can be repeated. "A" means all
switches / all fail states. Each --state applies to the --switch values given since the
previous --state, so pairs work:

    fake-snmp.py run --switch e1-1 --state reboot --switch e1-2,e1-3 --state silent

A --state with no --switch before it applies to all switches; trailing --switch values
with no --state after them get all fail states.

The `snmp` table must already exist. This tool does not create it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.types.json import Jsonb

ALL = "A"

# name -> description. Order is the order they're listed in --help.
FAIL_STATES = {
    "reboot": "sysUpTime under 5 minutes (\"System rebooted last 5 minutes\")",
    "lag-member-down": "one uplink LAG member (G:) oper-down (\"Missing 1 of N links\")",
    "uplink-down": "uplink aggregate (B:) and all its members down",
    "sysname-mismatch": "SNMP sysName differs from the Gondul sysname",
    "clients-down": "most client ports lowerLayerDown",
    "admin-down": "a few client ports administratively down",
    "silent": "no SNMP rows at all (\"No SNMP data\"). Not included in --state A",
}
# States included when --state A is given. `silent` hides every other state.
ALL_STATES_EXPANSION = [s for s in FAIL_STATES if s != "silent"]

DEFAULT_DSN = "postgresql://postgres:postgres@localhost:5432/postgres"
DEFAULT_API = "http://localhost:8080"

# Port layout per fake device
CLIENT_PORTS = 48
CLIENT_SPEED = 1000  # Mbit/s (ifHighSpeed)
UPLINK_MEMBERS = 2
UPLINK_MEMBER_SPEED = 10000

COUNTER_WINDOW = 30 * 86400  # seconds; see counter()

# Prune fake rows older than this in `run` mode (the worker only reads 15 min back)
PRUNE_AFTER = timedelta(minutes=20)


# --- helpers -----------------------------------------------------------------------


def seeded(*parts: str) -> random.Random:
    """Deterministic RNG per device/port, so values are stable across runs."""
    digest = hashlib.sha256(";".join(parts).encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def normalize_dsn(dsn: str) -> str:
    """Accept SQLAlchemy-style URLs like postgresql+psycopg2:// too."""
    scheme, sep, rest = dsn.partition("://")
    if sep and "+" in scheme:
        scheme = scheme.split("+", 1)[0]
    return f"{scheme}{sep}{rest}"


def split_values(values: list[str] | None) -> list[str]:
    """--x a,b --x c  ->  [a, b, c]"""
    out: list[str] = []
    for v in values or []:
        out.extend(p.strip() for p in v.split(",") if p.strip())
    return out


def fetch_switches(api_url: str) -> list[str]:
    url = api_url.rstrip("/") + "/api/public/switches"
    with urllib.request.urlopen(url, timeout=10) as resp:
        return sorted(json.load(resp)["switches"].keys())


# --- fail-state selection ----------------------------------------------------------


@dataclass
class Plan:
    switches: list[str]
    states: dict[str, set[str]] = field(default_factory=dict)  # sysname -> states

    def of(self, sysname: str) -> set[str]:
        return self.states.get(sysname, set())


class OrderedSelection(argparse.Action):
    """Record --switch/--state in command-line order, so they can be paired."""

    def __call__(self, parser, namespace, values, option_string=None):
        order = getattr(namespace, "selection", None) or []
        order.append((self.dest, values))
        namespace.selection = order


def selection_groups(selection: list[tuple[str, str]]) -> list[tuple[list[str], list[str]]]:
    """
    [(switch, a), (switch, b), (state, x), (state, y), (switch, c)]
      -> [([a, b], [x, y]), ([c], [A])]
    """
    groups: list[tuple[list[str], list[str]]] = []
    switches: list[str] = []
    states: list[str] = []
    for kind, value in selection:
        if kind == "switch":
            if states:  # a --switch after a --state starts a new group
                groups.append((switches or [ALL], states))
                switches, states = [], []
            switches.extend(split_values([value]))
        else:
            states.extend(split_values([value]))
    if switches or states:
        groups.append((switches or [ALL], states or [ALL]))
    return groups


def expand_states(st_args: list[str]) -> set[str]:
    if ALL in st_args:
        states = set(ALL_STATES_EXPANSION) | {s for s in st_args if s != ALL}
    else:
        states = set(st_args)
    unknown = states - FAIL_STATES.keys()
    if unknown:
        sys.exit(f"error: unknown --state {', '.join(sorted(unknown))}. "
                 f"Valid: {', '.join(FAIL_STATES)}, or {ALL} for all")
    return states


def build_plan(args: argparse.Namespace) -> Plan:
    groups = [(sws, expand_states(sts))
              for sws, sts in selection_groups(getattr(args, "selection", None) or [])]
    any_all = any(ALL in sws for sws, _ in groups)

    # Device list: from the API
    named = sorted({s for sws, _ in groups for s in sws if s != ALL})
    try:
        known = fetch_switches(args.api_url)
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        if any_all or not named:
            sys.exit(f"error: could not get switches from {args.api_url} ({e}). "
                     "Is the Gondul API running? Use --api-url, or name switches with --switch.")
        print(f"warning: could not reach {args.api_url} ({e}); "
              f"only writing data for {', '.join(named)}", file=sys.stderr)
        known = []

    for n in named:
        if known and n not in known:
            print(f"warning: {n} is not a switch in Gondul; writing data for it anyway",
                  file=sys.stderr)
    switches = sorted(set(known) | set(named))
    if not switches:
        sys.exit("error: no switches to write data for (Gondul has none yet?)")

    plan = Plan(switches=switches)
    for sws, states in groups:
        for sw in (switches if ALL in sws else sws):
            plan.states.setdefault(sw, set()).update(states)
    return plan


# --- row generation ----------------------------------------------------------------


@dataclass
class Port:
    name: str
    alias: str
    speed: int
    oper: str = "up"
    admin: str = "up"
    utilization: float = 0.0


def device_ports(sysname: str, states: set[str]) -> list[Port]:
    ports: list[Port] = []

    # Uplink aggregate + members (Juniper-style names, aliases per web/js/nms.js regexes)
    members = [
        Port(f"xe-0/1/{i}", "G: ae0 uplink member", UPLINK_MEMBER_SPEED,
             utilization=seeded(sysname, f"xe-0/1/{i}").uniform(0.05, 0.4))
        for i in range(UPLINK_MEMBERS)
    ]
    if "lag-member-down" in states:
        members[-1].oper = "down"
    if "uplink-down" in states:
        for m in members:
            m.oper = "lowerLayerDown"

    up_members = [m for m in members if m.oper == "up"]
    agg = Port("ae0", "B: uplink", sum(m.speed for m in members),
               oper="up" if up_members else "down",
               utilization=sum(m.utilization for m in up_members) / max(len(members), 1))
    ports.append(agg)
    ports.extend(members)

    # Client ports: about 70% in use when "healthy"
    for i in range(CLIENT_PORTS):
        name = f"ge-0/0/{i}"
        rng = seeded(sysname, name)
        in_use = rng.random() < 0.7
        p = Port(name, "C: clients", CLIENT_SPEED,
                 oper="up" if in_use else "down",
                 utilization=rng.uniform(0.001, 0.3) if in_use else 0.0)
        if "clients-down" in states and rng.random() < 0.8:
            p.oper, p.utilization = "lowerLayerDown", 0.0
        if "admin-down" in states and i % 8 == 0:
            p.admin, p.oper, p.utilization = "down", "down", 0.0
        ports.append(p)
    return ports


def counter(sysname: str, port: Port, direction: str, now: float) -> int:
    """
    Monotonic octet counter derived from wall-clock time, so successive runs (even
    separate `generate` invocations) produce steadily increasing values.
    """
    rng = seeded(sysname, port.name, direction)
    base = rng.randrange(10**9, 10**12)
    bytes_per_sec = port.speed * 1_000_000 / 8 * port.utilization
    ratio = rng.uniform(0.6, 1.4)  # in vs out differ a bit
    elapsed = now % COUNTER_WINDOW
    return int(base + elapsed * bytes_per_sec * ratio)


def uptime_ticks(sysname: str, states: set[str], now: float, started: float) -> int:
    """sysUpTime in hundredths of a second."""
    if "reboot" in states:
        since = (now - started) % 240 if started else 90
        return int((since + 30) * 100)
    offset = seeded(sysname, "uptime").uniform(0, 59 * 86400)
    return int((86400 + (now + offset) % (59 * 86400)) * 100)


def rows_for(sysname: str, states: set[str], now: float, started: float) -> list[tuple]:
    if "silent" in states:
        return []

    ts = datetime.fromtimestamp(now, tz=timezone.utc).replace(tzinfo=None)
    rows = []

    system = {
        "sysName": "wrong-" + sysname if "sysname-mismatch" in states else sysname,
        "sysDescr": "Juniper Networks, Inc. ex3400-48t Ethernet Switch, kernel JUNOS 23.4R2 "
                    "(fake-snmp)",
        "sysUpTime": uptime_ticks(sysname, states, now, started),
        "entPhysicalSerialNum": f"FAKE{seeded(sysname, 'serial').randrange(10**8):08d}",
    }
    rows.append((ts, Jsonb({"id": f"{sysname};system", "target": sysname, "fake": True}),
                 Jsonb(system)))

    for p in device_ports(sysname, states):
        data = {
            "ifName": p.name,
            "ifDescr": p.name,
            "ifAlias": p.alias,
            "ifType": "ieee8023adLag" if p.name.startswith("ae") else "ethernetCsmacd",
            "ifHighSpeed": p.speed,
            "ifOperStatus": p.oper,
            "ifAdminStatus": p.admin,
            "ifHCInOctets": counter(sysname, p, "in", now),
            "ifHCOutOctets": counter(sysname, p, "out", now),
        }
        meta = {"id": f"{sysname};ports", "target": sysname, "ifName": p.name, "fake": True}
        rows.append((ts, Jsonb(meta), Jsonb(data)))
    return rows


# --- database ----------------------------------------------------------------------


def connect(dsn: str) -> psycopg.Connection:
    try:
        conn = psycopg.connect(normalize_dsn(dsn))
    except psycopg.OperationalError as e:
        sys.exit(f"error: could not connect to Postgres: {e}")
    exists = conn.execute("SELECT to_regclass('snmp')").fetchone()[0]
    if exists is None:
        sys.exit("error: table `snmp` does not exist in this database. "
                 "Create it first (columns: time timestamp, metadata jsonb, data jsonb).")
    return conn


def write_snapshot(conn: psycopg.Connection, plan: Plan, started: float) -> int:
    now = time.time()
    rows = [r for sw in plan.switches for r in rows_for(sw, plan.of(sw), now, started)]
    silent = [sw for sw in plan.switches if "silent" in plan.of(sw)]
    with conn.cursor() as cur:
        if silent:
            # Drop earlier fake rows so the device goes dark now, not 15 minutes from now
            cur.execute("DELETE FROM snmp WHERE metadata->>'fake' = 'true' "
                        "AND metadata->>'target' = ANY(%s)", (silent,))
        cur.executemany("INSERT INTO snmp (time, metadata, data) VALUES (%s, %s, %s)", rows)
    conn.commit()
    return len(rows)


def prune(conn: psycopg.Connection) -> int:
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - PRUNE_AFTER
    cur = conn.execute(
        "DELETE FROM snmp WHERE metadata->>'fake' = 'true' AND time < %s", (cutoff,))
    conn.commit()
    return cur.rowcount


def describe(plan: Plan) -> str:
    failing = {sw: st for sw, st in plan.states.items() if st}
    lines = [f"{len(plan.switches)} switches, {len(failing)} with fail states"]
    for sw, st in sorted(failing.items()):
        lines.append(f"  {sw}: {', '.join(sorted(st))}")
    return "\n".join(lines)


# --- commands ----------------------------------------------------------------------


def cmd_generate(args: argparse.Namespace) -> None:
    plan = build_plan(args)
    print(describe(plan))
    with connect(args.dsn) as conn:
        n = write_snapshot(conn, plan, started=0)
    print(f"wrote {n} rows")


def cmd_run(args: argparse.Namespace) -> None:
    plan = build_plan(args)
    print(describe(plan))
    print(f"writing every {args.interval}s, Ctrl+C to stop")
    started = time.time()
    with connect(args.dsn) as conn:
        try:
            while True:
                n = write_snapshot(conn, plan, started)
                pruned = prune(conn)
                print(f"{datetime.now():%H:%M:%S} wrote {n} rows"
                      + (f", pruned {pruned} old" if pruned else ""), flush=True)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nstopped")


def cmd_clear(args: argparse.Namespace) -> None:
    with connect(args.dsn) as conn:
        cur = conn.execute("DELETE FROM snmp WHERE metadata->>'fake' = 'true'")
        conn.commit()
    print(f"deleted {cur.rowcount} fake rows")


def main() -> None:
    states_help = "\n".join(f"  {k:<18} {v}" for k, v in FAIL_STATES.items())
    parser = argparse.ArgumentParser(
        prog="fake-snmp.py",
        description="Write fake SNMP data into Gondul's snmp table for testing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"fail states (--state):\n{states_help}\n\n"
               "--switch/--state take comma-separated values, can be repeated, and accept "
               f"{ALL} for all. Each --state applies to the --switch values before it.",
    )
    parser.add_argument(
        "--dsn", default=os.environ.get("PSQL_CONNECTION_STRING", DEFAULT_DSN),
        help="Postgres connection URL (default: $PSQL_CONNECTION_STRING or %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_selection(p: argparse.ArgumentParser) -> None:
        p.add_argument("--api-url", default=os.environ.get("GONDUL_API_URL", DEFAULT_API),
                       help="Gondul API to read switches from (default: $GONDUL_API_URL "
                            "or %(default)s)")
        p.add_argument("--switch", action=OrderedSelection, metavar="NAME[,NAME...]",
                       help=f"switch(es) to put in a fail state, or {ALL} for all")
        p.add_argument("--state", action=OrderedSelection, metavar="STATE[,STATE...]",
                       help=f"fail state(s) for the preceding --switch values, or {ALL} "
                            "for all (see below)")

    p_gen = sub.add_parser("generate", help="write one snapshot and exit",
                           formatter_class=argparse.RawDescriptionHelpFormatter,
                           epilog=f"fail states:\n{states_help}")
    add_selection(p_gen)
    p_gen.set_defaults(func=cmd_generate)

    p_run = sub.add_parser("run", help="write a snapshot every --interval seconds",
                           formatter_class=argparse.RawDescriptionHelpFormatter,
                           epilog=f"fail states:\n{states_help}")
    add_selection(p_run)
    p_run.add_argument("--interval", type=float, default=30, help="seconds (default: 30)")
    p_run.set_defaults(func=cmd_run)

    p_clear = sub.add_parser("clear", help="delete all rows written by this tool")
    p_clear.set_defaults(func=cmd_clear)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
