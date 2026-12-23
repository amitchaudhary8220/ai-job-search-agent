# Job Outreach - learning project 5.   Usage: make <target>    e.g.  make run   |   make collect RANGE=week
RANGE ?= auto

.PHONY: help setup install-command run test collect night send sync export status schedule unschedule schedule-status

help: ## Show all commands
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  make %-16s %s\n", $$1, $$2}'

setup: ## Install Python deps and create .env
	uv sync
	@test -f .env || (cp .env.example .env && echo "Created .env: fill it in")

install-command: ## Add the job-outreach command to your terminal (job-outreach start | stop | status)
	mkdir -p $(HOME)/.local/bin && ln -sf "$(CURDIR)/scripts/job-outreach" $(HOME)/.local/bin/job-outreach
	@echo "Done. In any terminal: job-outreach start   (job-outreach help for the rest)"

run: ## Start the app: http://127.0.0.1:8765
	uv run outreach

test: ## Tests (fake LLM + fake mail server, nothing leaves the Mac)
	uv run pytest -q

collect: ## Claude reads LinkedIn in Brave now, then writes emails (RANGE=auto|24h|week)
	uv run outreach-cli collect --range $(RANGE)

night: ## The whole night job now: collect + write emails + follow-ups
	uv run outreach-cli night --range $(RANGE) --force

send: ## Send approved emails now (daily limit applies)
	uv run outreach-cli send

sync: ## Copy leads, emails and the resume list to MongoDB Atlas
	uv run outreach-cli sync

export: ## Write every lead to data/leads.csv
	uv run outreach-cli export

status: ## How many leads in each tab
	uv run outreach-cli status

schedule: ## Every day: night job at 01:00, send at 10:30 (NIGHT_AT=.. SEND_AT=.. to change)
	scripts/schedule.sh install

unschedule: ## Stop the daily jobs
	scripts/schedule.sh remove

schedule-status: ## Are the daily jobs on, and how did the last run end?
	scripts/schedule.sh status
