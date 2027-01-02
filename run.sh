#!/usr/bin/env bash
# One run of the engine on GitHub's runners (reset item 12). This run's page is public, and the engine's own
# output names sources and companies, so none of it is printed here: it goes to a file the app keeps
# privately (send-log), and this prints one fixed line saying how the run went, by its exit
# (engine/src/jobbot_engine/scheduler/on_github.py). A publish to staging runs a release's search instead
# (release_search.py): why it failed is an ::error:: line, which is where ship reads it
# (tools/staging_search.py), and the kinds of board that gave nothing are a ::notice::.
# Published to the engine's public repo as run.sh.
set -u

if [ -z "${JOBBOT_API_URL:-}" ] || [ -z "${JOBBOT_ENGINE_TOKEN:-}" ]; then
  echo "This branch has no address or token for the app, so there was no run."
  exit 1
fi
log="${RUNNER_TEMP:-/tmp}/engine.log"
command=run-on-github
[ "${GITHUB_EVENT_NAME:-}" = push ] && command=release-search
started=$SECONDS
uv run --project engine --frozen --no-dev jobbot-engine "$command" >"$log" 2>&1
status=$?
took=$((SECONDS - started))
if ! uv run --project engine --frozen --no-dev jobbot-engine send-log "$log" >/dev/null 2>&1; then
  echo "The run's log wasn't sent to the app."
fi
if [ "$command" = release-search ]; then
  case $status in
    0) echo "The search worked (${took} s)." ;;
    1 | 2) echo "::error::jobbot's own engine couldn't start, so there was no search (${took} s)." ;;
    10) echo "::error::The app gave the engine nothing to search by, so there was no search (${took} s)." ;;
    11) echo "::error::There was no state to start from, so there was no search (${took} s)." ;;
    3) echo "::error::The search worked, but its state wasn't kept (${took} s)." ;;
    4) echo "::error::jobbot's own code failed in the search; the run's log in the app says where (${took} s)." ;;
    5) echo "::error::The app didn't store what the search found (${took} s)." ;;
    6) echo "::error::The search had no room under today's free limit for staging; ship again after 00:00 UTC (${took} s)." ;;
    7) echo "::error::The search found nothing, on any board or on a whole kind of them, so a reader may be broken (${took} s)." ;;
    8) echo "::error::Boards of fewer than half the kinds gave anything, so the search shows too little (${took} s)." ;;
    *) echo "::error::The search stopped unexpectedly (exit ${status}, ${took} s)." ;;
  esac
  # Kinds of board only, held to that here: anything else in the file stays off this page.
  unanswered=$(head -n 1 "${JOBBOT_STATE_DIR:-/var/lib/jobbot-engine}/unanswered" 2>/dev/null)
  if [[ $unanswered =~ ^[a-z_]+(,\ [a-z_]+)*$ ]]; then
    echo "::notice::These kinds of board gave the search nothing: ${unanswered}."
  fi
  exit "$status"
fi
case $status in
  0) echo "The run finished and its state was kept (${took} s)." ;;
  1) echo "The run couldn't start (${took} s)." ;;
  2) echo "There was no state to start from, so there was no run (${took} s)." ;;
  3) echo "The run finished, but its state wasn't kept (${took} s)." ;;
  *) echo "The run stopped unexpectedly (exit ${status}, ${took} s)." ;;
esac
exit "$status"
