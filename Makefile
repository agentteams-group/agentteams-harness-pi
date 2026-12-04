include versions.env

IMAGE ?= ghcr.io/agentteams-group/agentteams-harness-pi
VERSION ?= dev
PLATFORMS ?= linux/amd64,linux/arm64
AT_SOURCE ?= https://github.com/agentscope-ai/AgentTeams.git\#$(AT_REF)
SHARED_CONTEXT ?= $(AT_SOURCE):shared/lib
TEAMHARNESS_CONTEXT ?= $(AT_SOURCE):plugins/teamharness
DOCKER_BUILD_ARGS ?=
BUILD_ARGS = --build-context agentteams=$(AT_SOURCE) --build-context shared=$(SHARED_CONTEXT) --build-context teamharness=$(TEAMHARNESS_CONTEXT) --build-arg PI_VERSION=$(PI_VERSION) $(DOCKER_BUILD_ARGS)

.PHONY: test build push smoke

test:
	bash -n scripts/pi-worker-entrypoint.sh
	python3 -m py_compile health_adapter.py scripts/pi_matrix_bridge.py scripts/pi_rpc_client.py scripts/bridge_state.py scripts/matrix_channel.py scripts/runtime_env.py tests/fake_pi.py tests/test_pi_rpc_client.py tests/test_pi_process_pool.py tests/pi_smoke_support.py tests/test_pi_rpc_smoke.py tests/test_pi_session_recovery_smoke.py tests/test_pi_half_line_smoke.py tests/test_package_management.py
	node --check plugins/teamharness/adapters/pi/extension.js
	node --test tests/pi_extension_receipts_test.mjs
	python3 -m unittest discover -s tests -p "test_*.py"

build:
	docker buildx build --pull --load $(BUILD_ARGS) -t $(IMAGE):$(VERSION) .

push:
	docker buildx build --pull --push --platform $(PLATFORMS) $(BUILD_ARGS) -t $(IMAGE):$(VERSION) .

# design §9.1.3 in-image smoke surface: real pi binary + in-process mock
# gateway (RPC full-turn / session recovery / G4 half-line tolerance). The
# health adapter four states already live in `test`. Requires a real pi
# binary, so this is not part of CI; in-image /usr/local/bin/pi is
# guaranteed, on a host set PI_SMOKE_PI_BIN.
smoke:
	@bash tests/live-gate.sh
