from __future__ import annotations

import os

# Do not import the official tools here: certificate tests check the loaded
# source closure, and importing tools.msa_merge et al. at session start
# pollutes it. The guard honors this flag only inside pytest.
os.environ.setdefault("MSA_OFFICIAL_TOOL_VERSION_CHECK", "off")
