#!/bin/sh
# Remove machine paths from dev notes before they are committed.
find dev -type f \( -name '*.md' -o -name '*.py' -o -name '*.txt' -o -name '*.json' -o -name '*.sh' -o -name '*.js' \) ! -name scrub.sh -print0 |
  xargs -0 sed -i '' -E \
    -e 's#/Users/[A-Za-z0-9_]+/Desktop/gptr/?#gptr/#g' \
    -e 's#/Users/[A-Za-z0-9_]+/Desktop/pyptr/?##g' \
    -e 's#/private/tmp/claude-[0-9]+/s/[0-9]+/scratchpad/?#scratch/#g' \
    -e 's#/Users/[A-Za-z0-9_]+/#~/#g'
