# Ark's developer commands. Poetry runs everything on the host; the integration tests run
# inside the image's test target, which carries the Postgres 18, age and rclone binaries.

POETRY ?= env -u VIRTUAL_ENV poetry
IMAGE ?= ark:dev
TEST_IMAGE ?= ark-test:dev
NET ?= ark-test-$(shell id -u)
MOTO_IMAGE ?= motoserver/moto:5.2.7@sha256:9d6a02f85c40484818cece7a5f54cb27ca4a5eabcfe395c8da1462dcd4997219
POSTGRES_IMAGE ?= postgres:18@sha256:64c8b0d31e4ab6ea665e8426ea406a94bf52de3c05b3a4a8bf713704eefa9328

.PHONY: setup test test-integration gates api image test-image

setup:
	$(POETRY) install

# Unit tests only; they need no external service.
test:
	$(POETRY) run pytest -q

# Every test inside the test image, with a throwaway Postgres 18 and moto on a private network,
# both removed afterwards.
test-integration: test-image
	@docker network create $(NET) >/dev/null
	@docker run -d --rm --name $(NET)-pg --network $(NET) \
		-e POSTGRES_USER=ark_ci -e POSTGRES_PASSWORD=ark_ci -e POSTGRES_DB=ark_ci $(POSTGRES_IMAGE) >/dev/null
	@docker run -d --rm --name $(NET)-s3 --network $(NET) $(MOTO_IMAGE) >/dev/null
	@status=0; \
	until docker exec $(NET)-pg pg_isready -q -U ark_ci -d ark_ci; do sleep 1; done; sleep 2; \
	docker run --rm --network $(NET) \
		-e ARK_TEST_PGHOST=$(NET)-pg -e ARK_TEST_PGPORT=5432 \
		-e ARK_TEST_PGUSER=ark_ci -e ARK_TEST_PGPASSWORD=ark_ci \
		-e ARK_TEST_S3_ENDPOINT=http://$(NET)-s3:5000 \
		-e ARK_TEST_S3_ACCESS_KEY=ark-ci -e ARK_TEST_S3_SECRET_KEY=ark-ci-secret \
		$(TEST_IMAGE) $(ARGS) || status=$$?; \
	docker rm -f $(NET)-pg $(NET)-s3 >/dev/null 2>&1; \
	docker network rm $(NET) >/dev/null 2>&1; \
	exit $$status

gates:
	$(POETRY) run ruff check .
	$(POETRY) run ruff format --check .
	$(POETRY) run mypy src tests scripts
	$(POETRY) run python scripts/export_openapi.py --check

api:
	$(POETRY) run python scripts/export_openapi.py

image:
	docker build -f docker/ark.Dockerfile --target runtime -t $(IMAGE) .

test-image:
	docker build -f docker/ark.Dockerfile --target test -t $(TEST_IMAGE) .
