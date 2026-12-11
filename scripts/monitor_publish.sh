#!/usr/bin/env bash
# Put the monitor's records on its web page: build the page (scripts/monitor_page.py) from them
# and push it to the rammp-deployments gh-pages branch, which GitHub Pages serves at
# https://rammp-org.github.io/rammp-deployments/monitor/.
#
#   scripts/monitor_publish.sh --here     # on the robot: its own records (scripts/monitor.sh
#                                         # publish runs this)
#   scripts/monitor_publish.sh            # elsewhere: copy the records from the robot over SSH
#   scripts/monitor_publish.sh --dry-run  # build, push nothing; prints the folder (with either)
#   scripts/monitor_publish.sh --link     # print the link to send people, and nothing else
#
# The repository is public, so the records are pushed encrypted (scripts/monitor_page.py says
# how) and the page shows them only to someone whose link carries the key:
#   https://rammp-org.github.io/rammp-deployments/monitor/#<key>
# The key is the first line of the key file, made at the first publish and readable only by its
# owner. Every machine that publishes needs the same file (copy it there; never commit it): a
# publish with another key replaces the records with ones the links already sent cannot open.
# To shut out everyone holding the old link, delete the key file, publish, and send the new link.
#
# It pushes only when the page or its data changed, and builds from every record there is, so
# a run that could not push (the robot off the internet, as when it is its own access point)
# loses nothing: the next run that can, pushes it all.
#
# On the branch it writes monitor/ and nothing else, but for a .nojekyll and an index.html
# linking to monitor/ when the branch has none: other pages on the branch stay as they are.
# The branch is kept at one commit: each publish replaces it, so it never grows a history.
#
#   MONITOR_ROBOT        the robot's SSH address (default snorlax@snorlax.local)
#   MONITOR_ROBOT_DIRS   the robot's folders of days, space separated: the monitor's, and the
#                        task timer's older one
#   MONITOR_PAGE_REMOTE  the repository to push to (default: this checkout's origin, or
#                        rammp-deployments over SSH when this is a copy outside a checkout)
#   MONITOR_PAGE_CACHE   where the copy of the records and of the branch are kept
#                        (default ~/.cache/rammp-monitor)
#   MONITOR_PAGE_KEY     the key file (default ~/.config/rammp-monitor/page.key)
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
robot=${MONITOR_ROBOT:-snorlax@snorlax.local}
dirs=${MONITOR_ROBOT_DIRS:-/home/snorlax/daily/data/monitor /home/snorlax/daily/data/task_times}
cache=${MONITOR_PAGE_CACHE:-$HOME/.cache/rammp-monitor}
key=${MONITOR_PAGE_KEY:-$HOME/.config/rammp-monitor/page.key}
page=https://rammp-org.github.io/rammp-deployments/monitor/
branch=gh-pages
push=1 here_records=0 link=0
for arg in "$@"; do
    case $arg in
    --dry-run) push=0 ;;
    --here) here_records=1 ;;
    --link) link=1 ;;
    *)
        echo "monitor_publish: unknown argument '$arg'" >&2
        exit 2
        ;;
    esac
done
if [ ! -s "$key" ]; then
    [ "$link" = 0 ] || {
        echo "monitor_publish: no key yet ($key): publish first" >&2
        exit 1
    }
    mkdir -p "$(dirname "$key")"
    (umask 077 && head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n' >"$key" && echo >>"$key")
    echo "monitor_publish: made a new key, $key (the link: $0 --link)"
fi
if [ "$link" = 1 ]; then
    echo "$page#$(head -n1 "$key")"
    exit 0
fi
ssh_opts="-o BatchMode=yes -o ConnectTimeout=10"
# No push or fetch waits on a network that is not there for longer than this.
export GIT_SSH_COMMAND="ssh $ssh_opts"
export GIT_TERMINAL_PROMPT=0
net() { timeout 120 "$@"; }

# The records: on the robot, where they are; elsewhere a mirror of them, so that a session
# renamed or removed on the robot is so here too. Only the text records, which are small; a
# folder the robot does not have (yet) is skipped.
from=()
for dir in $dirs; do
    to=$cache/records/$(basename "$dir")
    if [ "$here_records" = 1 ]; then
        [ ! -d "$dir" ] || from+=(--from "$dir")
    # shellcheck disable=SC2086,SC2029
    elif ssh $ssh_opts "$robot" test -d "$dir"; then
        mkdir -p "$to"
        rsync -a --delete --prune-empty-dirs -e "ssh $ssh_opts" \
            --include='*/' --include='*.csv' --include='*.txt' --include='*.json' \
            --exclude='*' "$robot:$dir/" "$to/"
        from+=(--from "$to")
    else
        # shellcheck disable=SC2086
        ssh $ssh_opts "$robot" true # the robot unreachable: stop here, keep the page as it is
        echo "monitor_publish: $robot has no $dir, skipped"
    fi
done
[ ${#from[@]} -gt 0 ] || {
    echo "monitor_publish: no records" >&2
    exit 1
}

# The branch, in a clone of its own: this checkout's branch and files are not touched.
site=$cache/site
url=${MONITOR_PAGE_REMOTE:-$(git -C "$here" remote get-url origin 2>/dev/null || true)}
url=${url:-git@github.com:rammp-org/rammp-deployments.git}
mkdir -p "$cache"
found=0
net git ls-remote --exit-code --heads "$url" "$branch" >/dev/null || found=$?
if [ "$found" = 0 ] && [ -d "$site/.git" ]; then
    git -C "$site" remote set-url origin "$url"
    net git -C "$site" fetch --quiet origin "$branch"
    git -C "$site" checkout --quiet -B "$branch" FETCH_HEAD
elif [ "$found" = 0 ]; then
    rm -rf "$site"
    net git clone --quiet --single-branch --branch "$branch" "$url" "$site"
elif [ "$found" = 2 ]; then # reached, and it has no such branch (yet, or any more): start one
    rm -rf "$site"
    git init --quiet "$site"
    git -C "$site" checkout --quiet --orphan "$branch"
    git -C "$site" remote add origin "$url"
else
    echo "monitor_publish: $url unreachable, nothing published" >&2
    exit 1
fi
# A machine with no git identity of its own (the robot) commits as its monitor.
git -C "$site" config user.name >/dev/null || git -C "$site" config user.name "$(hostname) monitor"
git -C "$site" config user.email >/dev/null || git -C "$site" config user.email "monitor@$(hostname)"

python3 "$here/monitor_page.py" build "${from[@]}" --to "$site/monitor" --key "$key"
touch "$site/.nojekyll"
[ -e "$site/index.html" ] || cat >"$site/index.html" <<'HTML'
<!doctype html>
<meta charset="utf-8">
<title>rammp-deployments</title>
<p><a href="monitor/">RAMMP monitor</a>: task times, engine load and builds of each session.</p>
HTML

git -C "$site" add monitor .nojekyll index.html
if git -C "$site" diff --cached --quiet; then
    echo "monitor_publish: nothing new"
    exit 0
fi
if [ "$push" = 0 ]; then
    echo "monitor_publish: built $site/monitor, not pushed (--dry-run)"
    git -C "$site" reset --quiet
    exit 0
fi
# One commit, with no parent, in place of the branch's: publishing never adds to its history.
# The push goes through only if the branch is still what was fetched above, so a page someone
# else pushed meanwhile is not lost (the next run starts from theirs).
was=$(git -C "$site" rev-parse --quiet --verify HEAD || true)
now=$(git -C "$site" commit-tree "$(git -C "$site" write-tree)" \
    -m "monitor: records up to $(date '+%Y-%m-%d %H:%M')")
net git -C "$site" push --quiet --force-with-lease="$branch:$was" origin "$now:refs/heads/$branch" || {
    echo "monitor_publish: the push to $url failed, nothing published" >&2
    exit 1
}
git -C "$site" update-ref "refs/heads/$branch" "$now"
echo "monitor_publish: pushed to $branch"
