# shellcheck shell=bash
# Contract: sourced into set -euo pipefail callers; do not re-set shell options.
#
# PROBLEM CLASS — is this review, thread or comment the automated reviewer's?
# It sources nothing, so a sparse checkout needs no other file.

REVIEWER_LOGIN="${REVIEWER_LOGIN:-github-actions[bot]}"

# REST spells a bot login with `[bot]` and GraphQL without it, so both sides drop it.
REVIEWER_LOGIN_BARE="${REVIEWER_LOGIN%'[bot]'}"

# Exported for the jq that gh runs in its own process.
export REVIEWER_LOGIN REVIEWER_LOGIN_BARE

# is_reviewer reads a GraphQL `.author` or a REST `.user`. is_reviewer_review also needs a
# body, because GitHub adds a body-less review around each review-thread reply.
# shellcheck disable=SC2034 # spliced into the sourcing scripts' jq programs
REVIEWER_JQ='def bare_login: (. // "") | sub("\\[bot\\]$"; "");
def is_reviewer: (.author.login // .user.login) | bare_login == env.REVIEWER_LOGIN_BARE;
def is_reviewer_review: is_reviewer and ((.body // "") != "");
'
