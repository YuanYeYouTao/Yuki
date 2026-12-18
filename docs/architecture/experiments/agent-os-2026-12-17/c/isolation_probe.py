"""Where may a shared instance run? Run the Connector's own isolation facts (#865).

Run once on the host and once inside a throwaway container; see README.md. Prints one
JSON object: the boundary ``yuki_agent_connector.environment`` reports, and whether a
host-only sentinel file and the owner's home directory are reachable from here.
No model, network or Yuki server is involved.
"""

import json
import os
import sys
from pathlib import Path

from yuki_agent_connector.environment import environment_id, instance_environment, isolation

sentinel = Path(sys.argv[1])
home = Path(sys.argv[2])
kind, evidence = isolation()
print(
    json.dumps(
        {
            "isolation": kind,
            "evidence": evidence,
            "environment_id_present": bool(environment_id()),
            "shareable_when_dedicated": instance_environment("probe", True)["isolation"]
            in {"container", "vm"},
            "host_sentinel_readable": sentinel.is_file(),
            "owner_home_listable": home.is_dir() and bool(list(home.iterdir())[:1]),
            "uid": os.getuid(),
        },
        sort_keys=True,
    )
)
