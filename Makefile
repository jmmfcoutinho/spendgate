# Same commands as CONTRIBUTING.md section 3; CI calls these targets.
.PHONY: check lint format-check format type arch test test-memory coverage-gates test-postgres \
	test-docker load fuzz secrets audit size price-watch

check: lint format-check type arch test secrets audit size

lint:
	uv run ruff check .

format-check:
	uv run ruff format --check .

format:
	uv run ruff format .

type:
	uv run mypy --strict src tests scripts

arch:
	uv run lint-imports

# Coverage (CONTRIBUTING.md section 2): `make test` measures all of src/spendgate (line and branch)
# and fails below 90% overall, then `coverage-gates` holds each money package to its own floor, so
# well-covered code elsewhere cannot hide a gap in one of them. Without a Postgres server the
# ledger floor counts the Postgres backend at what the SQLite run reaches; `make test-postgres`
# gates that backend on its own run (CI runs both).
COVERAGE_GATES := core:95 ledger:90 pipeline:90
COVERAGE_POSTGRES_FLOOR := 90
# Not `.coverage.*`: pytest-cov combines those into `.coverage`, which would mix the two runs.
COVERAGE_POSTGRES_FILE := .coverage-postgres
# COVERAGE=0 runs the same tests without measuring coverage or checking its floors. CI's Python 3.13
# leg uses it: before 3.14, coverage measures branches with its slow C tracer (sys.monitoring cannot
# yet), so the floors are checked on the 3.14 leg only.
COVERAGE ?= 1
TEST_MARKERS := not live and not load and not fuzz and not memory
# The tests run in parallel (pytest-xdist), one worker per CPU this process may use; then the
# `serial` ones run alone, so a short deadline or a time limit never shares the CPUs with other
# tests. TEST_WORKERS=0 runs everything in one process. The second run appends its coverage to the
# first, which pytest-cov has already combined from the workers, and checks the floor on the sum.
TEST_WORKERS ?= auto

test:
ifeq ($(COVERAGE),0)
	uv run pytest -m "($(TEST_MARKERS)) and not serial" -n $(TEST_WORKERS)
	uv run pytest -m "($(TEST_MARKERS)) and serial"
else
	uv run pytest -m "($(TEST_MARKERS)) and not serial" -n $(TEST_WORKERS) --cov --cov-report=
	uv run pytest -m "($(TEST_MARKERS)) and serial" --cov --cov-append --cov-fail-under=90
	@$(MAKE) --no-print-directory coverage-gates
endif

# The rest of the peak-memory table (ADR-0049): minutes of tracemalloc, so not in `make test`, which
# runs the plain variant of every shape and the emoji one where the body is converted. Also the
# process memory over a few hundred Bedrock credential replacements (#175) and RDS IAM database token
# replacements.
test-memory:
	uv run pytest -m memory tests/integration/test_sent_within_hold.py \
		tests/contract/providers/test_replacement_memory.py \
		tests/unit/test_db_token_replacement_memory.py -q

# Reads the `.coverage` file the last `make test` wrote.
coverage-gates:
	@set -e; for gate in $(COVERAGE_GATES); do \
		pkg=$${gate%:*}; floor=$${gate#*:}; \
		echo "coverage gate: spendgate.$$pkg >= $$floor%"; \
		uv run coverage report --include="src/spendgate/$$pkg/*" --format=total \
			--fail-under=$$floor; \
	done

load:
	uv run pytest -m load tests/load -q

# Short budget by default (200 examples per case). SPENDGATE_FUZZ_SECONDS=600 gives each target
# (one test file) that many wall-clock seconds; run one file per process to parallelise.
# SPENDGATE_FUZZ_SEED fixes the seed, SPENDGATE_FUZZ_REPORT_DIR collects one JSON report per target.
fuzz:
	uv run pytest -m fuzz tests/fuzz -q -s

# Needs SPENDGATE_TEST_POSTGRES_URL: without it every test skips and the gate would fail on an
# empty run. Its coverage file is separate from the one `make test` writes. Each test has its own
# schema, so the workers share the server; the load cases and the `serial` tests run alone after.
test-postgres:
	@test -n "$$SPENDGATE_TEST_POSTGRES_URL" || { echo "set SPENDGATE_TEST_POSTGRES_URL" >&2; exit 2; }
	COVERAGE_FILE=$(COVERAGE_POSTGRES_FILE) uv run pytest -m "postgres and not load and not serial" \
		-n $(TEST_WORKERS) -q --cov --cov-report=
	COVERAGE_FILE=$(COVERAGE_POSTGRES_FILE) uv run pytest -m "postgres and (load or serial)" -q \
		--cov --cov-append --cov-report=
	@echo "coverage gate: spendgate.ledger.postgres* >= $(COVERAGE_POSTGRES_FLOOR)% (Postgres run)"
	uv run coverage report --data-file=$(COVERAGE_POSTGRES_FILE) \
		--include="src/spendgate/ledger/postgres*" --fail-under=$(COVERAGE_POSTGRES_FLOOR)

# The Docker tests (CI's docker job): the Compose perimeter and the local guide's Compose step. They
# build their own image and run in one process; a run names its Docker objects after itself and
# removes only those (tests/docker_run.py). `make test` skips them. Here a missing Docker fails the
# tests instead of skipping them, so a run of nothing but skips cannot pass.
test-docker:
	SPENDGATE_TEST_REQUIRE_DOCKER=1 uv run pytest -m docker tests/perimeter tests/docs -q

secrets:
	git ls-files -z | xargs -0 uv run detect-secrets-hook --baseline .secrets.baseline  # pragma: allowlist secret

# Audit the locked set, not whatever happens to be installed; the project itself is left out.
audit:
	uv export --frozen --format requirements-txt --no-emit-project 2>/dev/null \
		| uv run pip-audit -r /dev/stdin --no-deps --disable-pip --strict

size:
	uv run python scripts/lightweight_report.py

# The daily price watch, by hand (.github/workflows/price-watch.yml, docs/catalog-how-to.md):
# downloads the three providers' price data into a new temporary directory, rewrites only the
# generated blocks that are out of date and prints the pull request text the job would open.
# Needs the network and a Google Cloud Pricing API key (GOOGLE_PRICING_API_KEY or its key file);
# LITELLM_SHA=<commit> adds the LiteLLM diff. Not part of `check`. Review the catalog diff after.
price-watch:
	@set -e; snap="$$(mktemp -d)"; \
	uv run python scripts/bedrock_prices.py --download "$$snap/aws"; \
	uv run python scripts/azure_prices.py --download "$$snap/azure.json"; \
	uv run python scripts/vertex_prices.py --download "$$snap/vertex"; \
	uv run python scripts/price_watch.py --from-dir "$$snap" --out "$$snap/proposal" \
		$(if $(LITELLM_SHA),--litellm-commit $(LITELLM_SHA)); \
	cat "$$snap/proposal/body.md"; echo "snapshot and proposal: $$snap"
