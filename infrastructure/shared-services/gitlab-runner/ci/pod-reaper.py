#!/usr/bin/env python3
"""Reap ORPHANED GitLab Runner Kubernetes job pods.

A runner job pod is deleted ONLY when nothing is executing it anymore:
  * its phase is terminal/unknown (Succeeded / Failed / Unknown), AND
  * it stopped more than GRACE seconds ago (measured from the last container
    finish time, falling back to creation time for pods the node lost status on).

Pending and Running pods are NEVER touched, so a genuinely long-running job --
however long -- is structurally safe. This targets the specific leak where a
runner manager dies/restarts before deleting the pods it created; those corpses
otherwise squat on the runner's hard one-job-per-node anti-affinity slots and
starve scheduling. Effective equivalent of "if no runner manages it, delete it".

Stdlib only (urllib + the mounted service-account token); no client libraries.
"""
import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

NAMESPACE = os.environ.get("REAP_NAMESPACE", "ci")
JOB_LABEL = "ci.brmartin.co.uk/job=true"
GRACE = int(os.environ.get("REAP_GRACE_SECONDS", "900"))
TERMINAL_PHASES = frozenset({"Succeeded", "Failed", "Unknown"})
LIVE_PHASES = frozenset({"Pending", "Running"})

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
API = "https://kubernetes.default.svc"

_TS = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?([+-]\d{2}:\d{2}|Z)?$")


def parse_ts(value):
    """RFC3339 (<= nanosecond precision) -> epoch seconds, or None."""
    if not value:
        return None
    m = _TS.match(value.strip())
    if not m:
        return None
    frac = (m.group(2) or "")[:7]          # keep '.dddddd' at most
    tz = m.group(3) or "+00:00"
    if tz == "Z":
        tz = "+00:00"
    try:
        return datetime.fromisoformat(m.group(1) + frac + tz).timestamp()
    except ValueError:
        return None


def stopped_at(pod):
    """Latest container finish time for a pod (epoch seconds) or None."""
    stamps = []
    status = pod.get("status") or {}
    for key in ("initContainerStatuses", "containerStatuses", "ephemeralContainerStatuses"):
        for cs in status.get(key) or []:
            terminated = (cs.get("state") or {}).get("terminated") or {}
            ts = parse_ts(terminated.get("finishedAt"))
            if ts is not None:
                stamps.append(ts)
    return max(stamps) if stamps else None


def eligible_since(pod):
    """Time from which the pod counts as 'stopped': finish time, else creation."""
    s = stopped_at(pod)
    if s is not None:
        return s
    return parse_ts((pod.get("metadata") or {}).get("creationTimestamp"))


def is_orphan(pod, now, grace=GRACE):
    md = pod.get("metadata") or {}
    if md.get("deletionTimestamp"):        # already terminating
        return False
    phase = (pod.get("status") or {}).get("phase")
    if phase in LIVE_PHASES:               # pending or running -> managed, never touch
        return False
    if phase not in TERMINAL_PHASES:       # unknown phase string -> be conservative
        return False
    ref = eligible_since(pod)
    if ref is None:
        return False
    return (now - ref) >= grace


def select_orphans(pods, now, grace=GRACE):
    return [p for p in pods if is_orphan(p, now, grace)]


def _http(method, path, token, ca, timeout=20):
    ctx = ssl.create_default_context(cafile=ca)
    req = urllib.request.Request(
        API + path, method=method,
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
        body = resp.read()
        return resp.status, (json.loads(body) if body else {})


def list_pods(token, ca, namespace=NAMESPACE, label_selector=JOB_LABEL):
    query = urllib.parse.urlencode({"labelSelector": label_selector})
    _, data = _http("GET", "/api/v1/namespaces/%s/pods?%s" % (namespace, query), token, ca)
    return data.get("items", [])


def delete_pod(token, ca, name, namespace=NAMESPACE):
    return _http("DELETE", "/api/v1/namespaces/%s/pods/%s" % (namespace, urllib.parse.quote(name)), token, ca)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--execute", action="store_true", help="actually delete (default: dry-run)")
    ap.add_argument("--namespace", default=NAMESPACE)
    ap.add_argument("--grace", type=int, default=GRACE)
    args = ap.parse_args(argv)

    with open(os.path.join(SA_DIR, "token")) as fh:
        token = fh.read().strip()
    ca = os.path.join(SA_DIR, "ca.crt")

    now = time.time()
    pods = list_pods(token, ca, args.namespace)
    orphans = select_orphans(pods, now, args.grace)
    orphan_names = {(p.get("metadata") or {}).get("name") for p in orphans}

    for pod in pods:
        name = (pod.get("metadata") or {}).get("name")
        phase = (pod.get("status") or {}).get("phase")
        if name in orphan_names:
            if args.execute:
                try:
                    delete_pod(token, ca, name, args.namespace)
                    print("DELETED %s (phase=%s)" % (name, phase))
                except urllib.error.HTTPError as exc:
                    print("FAILED  %s: %s" % (name, exc))
            else:
                print("WOULD DELETE %s (phase=%s)" % (name, phase))
        else:
            print("KEEP %s (phase=%s)" % (name, phase))

    print("scanned=%d orphans=%d execute=%s grace=%ds namespace=%s"
          % (len(pods), len(orphans), args.execute, args.grace, args.namespace))
    return 0


if __name__ == "__main__":
    sys.exit(main())
