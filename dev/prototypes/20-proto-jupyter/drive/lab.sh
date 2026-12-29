#!/bin/sh
# lab.sh start | stop : one isolated JupyterLab server for the drive scripts. Source env.sh first.
case $1 in
start) cd "$S/work" || exit
       nohup jupyter lab --no-browser --port="${LAB_PORT:-18899}" --IdentityProvider.token=proto \
         --ServerApp.root_dir="$S/work" --LabApp.check_for_updates_class=jupyterlab.NeverCheckForUpdate > "$S/lab.log" 2>&1 &
       echo $! > "$S/lab.pid" ;;
stop) kill "$(cat "$S/lab.pid")" ;;
esac
