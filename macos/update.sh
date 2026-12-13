#!/bin/sh
# The signed app runs this copy even when Git updates the checkout.
set -eu
cd "$2"
export GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=30
export GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=2"
fail() { echo "$1"; exit 1; }

if [ "$1" = restart ]; then
    sleep 2
    if (
        MEMC="$3" /bin/sh macos/install.sh update
    ); then exit 0; fi
    open -a "MemConstruct" || true
    osascript -e 'display alert "MemConstruct could not restart." message "Check ~/Library/Logs/MemConstruct-update.log for details."'
    exit 1
fi

[ "$(git branch --show-current)" = main ] || fail "Switch the checkout to main first."
changes=$(git status --porcelain --untracked-files=normal) || fail "Cannot inspect local changes."
[ -z "$changes" ] || fail "Save or commit local changes before updating."
git fetch --quiet --no-tags --no-write-fetch-head origin refs/heads/main:refs/remotes/origin/main || fail "Cannot fetch origin/main. Check your connection, Git access and remote branch history."
target=$(git rev-parse --verify 'refs/remotes/origin/main^{commit}')
if git merge-base --is-ancestor "$target" HEAD; then
    target=$(git rev-parse HEAD)
else
    git merge-base --is-ancestor HEAD "$target" || fail "Local main and origin/main have diverged. Reconcile them in Git."
fi
git merge-base --is-ancestor "$5" "$target" ||
    fail "Cannot verify the installed revision. Run make setup and macos/install.sh."
git diff --quiet "$5" "$target" -- .python-version pyproject.toml poetry.lock ||
    fail "Dependencies changed. Update main manually, then run make setup and macos/install.sh."
case "$1" in
    check) echo "$target" ;;
    apply)
        [ "$target" = "$3" ] || fail "The update changed. Check for updates again."
        [ "$(git branch --show-current)" = main ] && [ -z "$(git status --porcelain)" ] ||
            fail "The checkout changed. Check for updates again."
        git merge --ff-only --no-overwrite-ignore --quiet "$target" >&2 || fail "Git could not update main. Check the checkout."
        log="$HOME/Library/Logs/MemConstruct-update.log"
        # Remove the keepalive job even if the installer fails or replaces this script.
        label="local.mem-construct.tray.update.$$"
        launchctl submit -l "$label" -o "$log" -e "$log" -- /bin/sh -c \
            '/bin/sh "$@"; launchctl remove "$0"' "$label" "$0" restart "$PWD" "$4" ||
            fail "Cannot schedule the restart. Check the launch service."
        ;;
    *) exit 1 ;;
esac
