SHELL := bash
.SHELLFLAGS := -eo pipefail -c

.PHONY: imdb queries job job-complex all report beam-job beam-job-complex beam-all beam-report

# IMDb plain-text snapshot (the *.list.gz files) -> imdb/
imdb:
	mkdir -p imdb
	cd imdb && wget 'ftp://ftp.fu-berlin.de/misc/movies/database/frozendata/*gz'

# Query files: JOB/ (113 queries) and JOB-Complex/ (30 queries, line N of JOB-Complex.sql -> qNN.sql).
# The two upstream repos are cloned into vendor/ at the commits used in the paper.
JOB_REPO = https://github.com/gregrahn/join-order-benchmark.git
JOB_COMMIT = a39603662e023e449cb2121997a5034df9e02ebf
JOBC_REPO = https://github.com/DataManagementLab/JOB-Complex.git
JOBC_COMMIT = 3c02814a0374072825caba67c8cd909c80c4a5e4

vendor/join-order-benchmark:
	git clone -q $(JOB_REPO) $@ && git -C $@ checkout -q $(JOB_COMMIT)

vendor/JOB-Complex:
	git clone -q $(JOBC_REPO) $@ && git -C $@ checkout -q $(JOBC_COMMIT)

queries: vendor/join-order-benchmark vendor/JOB-Complex
	rm -rf JOB JOB-Complex
	mkdir -p JOB JOB-Complex
	cp vendor/join-order-benchmark/[0-9]*.sql JOB/
	awk '{ f = sprintf("JOB-Complex/q%02d.sql", NR); print > f; close(f) }' vendor/JOB-Complex/JOB-Complex.sql
	@echo "$$(ls JOB | wc -l) JOB queries, $$(ls JOB-Complex | wc -l) JOB-Complex queries"

# Epsilon-greedy tree search: make job / make job-complex / make all
# Extra options go in ARGS, e.g. make job ARGS="--budget 12 --model opus"
# Output goes to ongoing-search/, the console log also to ongoing-search/logs/<target>-<timestamp>.log
ARGS ?=
LOG = ongoing-search/logs/$@-$(shell date +%Y%m%d-%H%M%S).log

job job-complex all:
	mkdir -p ongoing-search/logs
	python3 -u search/search.py run $@ $(ARGS) 2>&1 | tee $(LOG)

# Suite summary of every finished query -> ongoing-search/summary.md (read-only; safe during a run)
report:
	python3 search/search.py report

# Beam search: make beam-job / beam-job-complex / beam-all (same ARGS, no --seed)
# Output goes to ongoing-search-beam/. Shares a lock with search.py: the two never run at the same time.
BEAM_LOG = ongoing-search-beam/logs/$@-$(shell date +%Y%m%d-%H%M%S).log

beam-job beam-job-complex beam-all:
	mkdir -p ongoing-search-beam/logs
	python3 -u search/beamsearch.py run $(@:beam-%=%) $(ARGS) 2>&1 | tee $(BEAM_LOG)

beam-report:
	python3 search/beamsearch.py report
