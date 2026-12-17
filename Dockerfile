ARG HIGRESS_REGISTRY=higress-registry.cn-hangzhou.cr.aliyuncs.com
ARG AGENTTEAMS_CONTROLLER_IMAGE=higress-registry.cn-hangzhou.cr.aliyuncs.com/agentteams/agentteams-controller:v1.2.6

FROM ${HIGRESS_REGISTRY}/higress/mc:20260216 AS mc

FROM ${AGENTTEAMS_CONTROLLER_IMAGE} AS controller

# Build the public CLI from the same pinned Core as the protocol assets.
# Base = golang:1.26.11 (same as the sibling qwenpaw harness image): the Alpine
# higress base still ships Go 1.26.10 with GOTOOLCHAIN=local, and the Core go.mod
# requires >= 1.26.11 (GO-2026-6859 patch-release floor), so the build would fail.
FROM golang:1.26.11 AS public-cli
WORKDIR /build
COPY --from=agentteams /agentteams-controller/ ./
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -o /out/agt ./cmd/agt && /out/agt assistant --help > /dev/null

FROM node:24-bookworm-slim

ARG PI_VERSION=1.7.0
# design §3 base row: assert the Node floor at build time. The Pi floor is
# engines.node >=22.19.0 (@earendil-works/pi-coding-agent 1.7.0 root package.json,
# verified against SC/pi); node:24 satisfies it, so the assertion checks major >= 22.
RUN node -e 'const [a,b]=process.versions.node.split(".").map(Number); if (a < 22) { console.error("Node " + process.versions.node + " is below the Pi floor (>=22.19.0)"); process.exit(1) }'

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git jq python3 python3-venv tini tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=mc /usr/bin/mc /usr/local/bin/mc.bin
COPY --from=shared . /opt/agentteams/scripts/lib/
# Build-time assertion: the pinned shared/lib must carry the task_coordination
# metadata_json overlay in executable code (not just a comment). Pi's
# task_assigned path verifies project_id/assigned_to/notifyTxn from the task
# meta response; a stale shared/lib raises
# IgnoredNotification("task membership changed") and silently drops the event.
RUN grep -Eq '^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*[[:space:]]*=.*metadata_json' \
        /opt/agentteams/scripts/lib/task_coordination.py
RUN python3 -m venv /opt/venv/agentteams \
    && /opt/venv/agentteams/bin/pip install --no-cache-dir -r /opt/agentteams/scripts/lib/telemetry/requirements.txt openai==2.54.0
ENV PATH="/opt/venv/agentteams/bin:${PATH}" \
    TEAMHARNESS_PYTHON=/opt/venv/agentteams/bin/python3
COPY --from=public-cli /out/agt /usr/local/bin/agt

# Pi itself (design §3 Pi body row): one global npm package, one bin. No pnpm needed —
# @earendil-works/pi-coding-agent ships a single bundled dist/bundle/cli.js.
# NOTE: npm install --global creates its own bin link at /usr/local/bin/pi
# (package bin field = dist/bundle/cli.js). The explicit ln -sf below re-points
# that link at the bundled CLI so the design link step is idempotent. The previous
# target (node_modules/.bin/pi under the package dir) does not exist for a global
# install: npm never places the root package's own bin in its .bin directory,
# which left a dangling /usr/local/bin/pi in the first real image build.
# Build-time assertion (design §9.1.2): Pi package version must match the pin.
RUN npm install --global "@earendil-works/pi-coding-agent@${PI_VERSION}" \
    && ln -sf "$(npm root -g)/@earendil-works/pi-coding-agent/dist/bundle/cli.js" /usr/local/bin/pi \
# Version assertion loads package.json under $(npm root -g) because bare-specifier
# require() resolves from cwd, not the npm global prefix.
    && [ "$(node -e "console.log(require('$(npm root -g)/@earendil-works/pi-coding-agent/package.json').version)" )" = "${PI_VERSION}" ] \
    && npm cache clean --force

# TeamHarness base (design §3 teamharness base row): shared L2 assets from the pinned
# AgentTeams core (versions.env AT_REF), plus the Pi adapter package from this repo.
COPY --from=teamharness . /opt/agentteams/plugins/teamharness/

# Pi adapter package bake (design §6 + §3). Design text says "pi install <local tgz>"
# but Pi 1.7.0 has no tgz/local-file install source (package-manager.ts parseSource()
# only recognizes npm:/git:/https:// prefixes; a local path is only *registered*,
# stored in settings.json as a path relative to the agent directory that breaks when
# the agentDir moves from the build template to $WORKER_HOME/.pi at runtime).
# Equivalent bake contract instead: the extension package is copied into the template
# agentDir extensions/ directory, where Pi auto-discovers it (loader.ts
# discoverAndLoadExtensions -> <agentDir>/extensions/<dir>/package.json "pi.extensions"
# manifest, pi-manifest.ts). /opt/agentteams/pi-template/ therefore holds the CONTENTS
# of the future $PI_CODING_AGENT_DIR (design §3 line 87 "template source of $PI_CODING_AGENT_DIR").
# Stage the repo-local Pi adapter source so the build-time cmp can compare it
# against the baked template (the teamharness build context is the AgentTeams core
# plugins/teamharness, which has no adapters/pi directory).
COPY plugins/teamharness/adapters/pi/ /opt/agentteams/pi-source/extensions/teamharness-pi/
COPY plugins/teamharness/adapters/pi/ /opt/agentteams/pi-template/extensions/teamharness-pi/
# Build-time assertion (design §9.1.2 "teamharness-pi install artifact cmp"):
# baked files must match the repo source, and the entry must parse as ESM.
RUN cmp /opt/agentteams/pi-source/extensions/teamharness-pi/extension.js \
        /opt/agentteams/pi-template/extensions/teamharness-pi/extension.js \
    && cmp /opt/agentteams/pi-source/extensions/teamharness-pi/package.json \
        /opt/agentteams/pi-template/extensions/teamharness-pi/package.json \
    && node --check /opt/agentteams/pi-template/extensions/teamharness-pi/extension.js

# design §8 line 277: baked-in manifest consumed by the runtime package stack
# visualization (pi list + this manifest + settings.json).
COPY pi-baked-in.json /opt/agentteams/pi-baked-in.json

COPY scripts/pi-worker-entrypoint.sh /opt/agentteams/scripts/pi-worker-entrypoint.sh
# scripts/runtime_env.py is shipped repo-local (DSH precedent, its Dockerfile line 69):
# shared/lib at the current AT_REF pin (b89d140, see versions.env) does NOT
# contain runtime_env.py, so the "zero-modification reuse from shared/lib"
# claim of design §3 line 83 is not satisfiable at this pin. Re-check when
# bumping AT_REF.
COPY scripts/runtime_env.py /opt/agentteams/scripts/runtime_env.py
# W4 bridge (design section 5): the Matrix loop plus the per-room Pi RPC
# process pool and its protocol layer. bridge_state.py / matrix_channel.py
# are the Pi-repo-local structural copies (design section 5.4: copy
# structure, do not share code across harness repos).
COPY scripts/pi_matrix_bridge.py /opt/agentteams/scripts/pi_matrix_bridge.py
COPY scripts/pi_rpc_client.py /opt/agentteams/scripts/pi_rpc_client.py
COPY scripts/bridge_state.py /opt/agentteams/scripts/bridge_state.py
COPY scripts/matrix_channel.py /opt/agentteams/scripts/matrix_channel.py
# v8: one renderer materialises runtime.yaml into models.json, settings.json
# and mcp.json. It runs under TEAMHARNESS_PYTHON (PyYAML is in the shared lib
# requirements), so it must be shipped next to runtime_env.py.
COPY scripts/pi_agent_config.py /opt/agentteams/scripts/pi_agent_config.py

RUN chmod +x /opt/agentteams/scripts/lib/mc-wrapper.sh \
        /opt/agentteams/scripts/pi-worker-entrypoint.sh \
        /opt/agentteams/scripts/pi_matrix_bridge.py \
    && ln -sf /opt/agentteams/scripts/lib/mc-wrapper.sh /usr/local/bin/mc \
    && mkdir -p /root/agentteams-fs/agents

WORKDIR /root/agentteams-fs/agents
EXPOSE 8088
COPY --from=controller \
    /opt/agentteams/agent/skills/worker-management/scripts/install-worker-skill.sh \
    /opt/agentteams/agent/skills/worker-management/scripts/safe-extract-worker-skill.py \
    /opt/agentteams/agent/skills/worker-management/scripts/push-worker-skills.sh \
    /opt/agentteams/agent/skills/worker-management/scripts/

COPY health_adapter.py /opt/agentteams/health_adapter.py
RUN printf '#!/bin/sh\nexec /opt/venv/agentteams/bin/python3 /opt/agentteams/health_adapter.py "$@"\n' > /opt/agentteams/harness-health \
    && chmod 0755 /opt/agentteams/harness-health

# Environment contract (design §3 env contract row):
#   PI_OFFLINE=1 kills the startup pi.dev version check and model catalog refresh
#   (F8); pi update is never run by the entrypoint.
#   PI_CODING_AGENT_DIR is intentionally NOT an image ENV: it is per-worker
#   ($WORKER_HOME/.pi), exported by the entrypoint at step 10.
ENV PI_OFFLINE=1

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/agentteams/scripts/pi-worker-entrypoint.sh"]
