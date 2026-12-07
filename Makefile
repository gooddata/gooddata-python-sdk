# (C) 2021 GoodData Corporation
# Load .env if it exists (staging secrets, gitignored)
-include .env

# Exported so the staging recipes can read them as shell variables ($$VAR) instead of make
# interpolations. An interpolated secret is printed by `make -n` even on an @-prefixed recipe
# line, and lands in the sub-make's argv where any user can see it via `ps`.
export STAGING_ADMIN_TOKEN
export STAGING_DS_PASSWORD

# list all full paths to files and directories in CWD containing "gooddata", filter out the generated API client
NO_CLIENT_GD_PROJECTS_ABS = $(filter-out %api-client, $(wildcard $(CURDIR)/packages/*gooddata*))
# for each path, take only the base name of the path
NO_CLIENT_GD_PROJECTS_DIRS = $(foreach dir, $(NO_CLIENT_GD_PROJECTS_ABS), $(notdir $(dir)))
# TODO: replace API_VERSION in the future by call to API
API_VERSION="v1"
# Default: generate from localhost; use `make api-client STAGING=1` to download from staging
ifdef STAGING
BASE_URL="https://staging.dev-latest.stg11.panther.intgdc.com"
else
BASE_URL="http://localhost:3000"
endif
URL="${BASE_URL}/api/${API_VERSION}/schemas"

include ci_tests.mk

# Common command components
RUFF = .venv/bin/ruff

all:
	echo "Nothing here yet."

.PHONY: dev
# The second install wires up the commit-msg stage, where gitlint runs; plain
# `pre-commit install` only installs the pre-commit stage.
dev:
	uv sync --all-groups
	.venv/bin/pre-commit install
	.venv/bin/pre-commit install --hook-type commit-msg

.PHONY: lint
lint:
	$(RUFF) check .

.PHONY: lint-fix
lint-fix:
	$(RUFF) check . --fix

.PHONY: format
format:
	$(RUFF) format --check .

.PHONY: format-fix
format-fix:
	$(RUFF) format .

.PHONY: format-diff
format-diff:
	$(RUFF) format --diff .


define download_client
    curl "${URL}/$(1)" | jq --sort-keys > schemas/gooddata-$(1)-client.json
endef

define generate_client
	./scripts/generate_client.sh gooddata-$(1)-client -f "/local/schemas/gooddata-$(1)-client.json"
endef

# The OpenAPI generator aborts on a request body that declares no schema, so such bodies are
# dropped from the merged spec; the per-API specs stay exactly as the backend serves them.
STRIP_SCHEMALESS_BODIES = .paths |= map_values(map_values(if type == "object" and has("requestBody") and ([.requestBody.content[]?.schema] | all(. == null)) then del(.requestBody) else . end))

# Publisher content is an anyOf of one schema per content version, both as a named schema and
# inline in the JSON:API attributes. The generator builds every alternative from the same typed
# `pages`, `filters` and `layout`, so it rejects all versions but one. The merged spec types this
# content as a free-form object; metadata-api validates it against the version the entity names.
# A string property every version declares the same way stays declared, because the generator
# turns a free-form string that looks like a date into a date.
FREE_FORM_PUBLISHER_CONTENT = .components.schemas as $$schemas | walk(if type == "object" and (.anyOf | type) == "array" and (.anyOf | length) > 0 and all(.anyOf[]; (.["$$ref"] // "") | test("/PublisherDocument(PageTemplate)?ContentV[0-9]+$$")) then ([.anyOf[]["$$ref"] | split("/") | $$schemas[last].properties // {}] as $$versions | $$versions[0] | with_entries(select(.value.type == "string" and (.value | has("$$ref") | not)) | select(.key as $$k | .value as $$v | all($$versions[]; .[$$k] == $$v))) | map_values(del(.enum))) as $$shared | {type: "object", additionalProperties: {}} + (if $$shared != {} then {properties: $$shared} else {} end) + (if .description then {description} else {} end) else . end)

.PHONY: _api-client-generate
_api-client-generate:
	rm -f schemas/gooddata-api-client.json
	cat schemas/gooddata-*.json | jq -S -s 'reduce .[] as $$item ({}; . * $$item) + { tags : ( reduce .[].tags as $$item (null; . + $$item) | unique_by(.name) ) }' | jq -S '$(STRIP_SCHEMALESS_BODIES) | $(FREE_FORM_PUBLISHER_CONTENT)' > "schemas/gooddata-api-client.json"
	$(call generate_client,api)

.PHONY: api-client
api-client: download _api-client-generate

.PHONY: api-client-local
api-client-local: _api-client-generate

.PHONY: download
download:
	$(call download_client,afm)
	$(call download_client,metadata)
	$(call download_client,scan)
	$(call download_client,"export")
	$(call download_client,automation)
	$(call download_client,result)

.PHONY: type-check
type-check:
	RESULT=0; \
	for project in $(NO_CLIENT_GD_PROJECTS_DIRS); do $(MAKE) -C packages/$${project} type-check || RESULT=$$?; done; \
	exit $$RESULT

.PHONY: types
types: type-check

.PHONY: test
test:
	RESULT=0; \
	for project in $(NO_CLIENT_GD_PROJECTS_DIRS); do $(MAKE) -C packages/$${project} test || RESULT=$$?; done; \
	exit $$RESULT

.PHONY: test-staging
test-staging:
	@test -n "$${STAGING_ADMIN_TOKEN}" || (echo "ERROR: STAGING_ADMIN_TOKEN is required. Set it in .env or export it." && exit 1)
	@test -n "$${STAGING_DS_PASSWORD}" || (echo "ERROR: STAGING_DS_PASSWORD is required. Set it in .env or export it." && exit 1)
	@TOKEN="$${STAGING_ADMIN_TOKEN}" DS_PASSWORD="$${STAGING_DS_PASSWORD}" $(MAKE) -C packages/gooddata-sdk test-staging

.PHONY: clean-staging
clean-staging:
	@test -n "$${STAGING_ADMIN_TOKEN}" || (echo "ERROR: STAGING_ADMIN_TOKEN is required. Set it in .env or export it." && exit 1)
	@test -n "$${STAGING_DS_PASSWORD}" || (echo "ERROR: STAGING_DS_PASSWORD is required. Set it in .env or export it." && exit 1)
	@cd packages/tests-support && STAGING=1 TOKEN="$${STAGING_ADMIN_TOKEN}" DS_PASSWORD="$${STAGING_DS_PASSWORD}" uv run --locked python clean_staging.py

.PHONY: load-staging
load-staging:
	@test -n "$${STAGING_ADMIN_TOKEN}" || (echo "ERROR: STAGING_ADMIN_TOKEN is required. Set it in .env or export it." && exit 1)
	@test -n "$${STAGING_DS_PASSWORD}" || (echo "ERROR: STAGING_DS_PASSWORD is required. Set it in .env or export it." && exit 1)
	@cd packages/tests-support && STAGING=1 TOKEN="$${STAGING_ADMIN_TOKEN}" DS_PASSWORD="$${STAGING_DS_PASSWORD}" uv run --locked python upload_demo_layout.py

.PHONY: release
release:
	if [ -z "$(VERSION)" ]; then echo "Usage: 'make release VERSION=X.Y.Z'"; false; else \
	uv run tbump $(VERSION) --no-tag --no-push ; fi

.PHONY: release-ci
release-ci:
	if [ -z "$(VERSION)" ]; then echo "Usage: 'make release-ci VERSION=X.Y.Z'"; false; else \
	uv run tbump $(VERSION) --only-patch --non-interactive && uv lock ; fi

.PHONY: check-copyright
check-copyright:
	uv run ./scripts/check_copyright.py FOLDER

.PHONY: docs
docs:
	RESULT=0; \
	for project in gooddata-fdw gooddata-pandas; do $(MAKE) -C packages/$${project} $@ || RESULT=$$?; done; \
	exit $$RESULT

.PHONY: remove-cassettes
remove-cassettes:
	RESULT=0; \
	for project in $(NO_CLIENT_GD_PROJECTS_DIRS); do $(MAKE) -C packages/$${project} $@ || RESULT=$$?; done; \
	exit $$RESULT

.PHONY: test-docs-scripts
test-docs-scripts:
	uv run pytest scripts/docs/tests/ scripts/tests/ -v

.PHONY: new-docs
new-docs:
	cd docs; \
	npm install; \
	hugo server
