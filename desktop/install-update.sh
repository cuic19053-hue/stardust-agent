#!/bin/sh
set -eu

kind=$1
archive=$2
destination=$3
launch=$4
executable=$5
app_pid=$6
service_pid=$7
lock=$8
work=
backup=
cleanup() {
    if [ -n "$work" ]; then
        if [ -e "$backup" ] && [ ! -e "$destination" ]; then
            mv "$backup" "$destination" || return
        fi
        rm -rf "$work"
    fi
    rm -f "$lock"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

# Wait for both the GUI and its Python service to release the installation.
attempts=0
while kill -0 "$app_pid" 2>/dev/null || { [ "$service_pid" != 0 ] && kill -0 "$service_pid" 2>/dev/null; }; do
    attempts=$((attempts + 1))
    [ "$attempts" -lt 30 ] || exit 1
    sleep 1
done

if [ "$kind" = deb ]; then
    /usr/bin/pkexec /usr/bin/dpkg --install "$archive"
    if [ "$launch" = yes ]; then "$executable" >/dev/null 2>&1 & fi
    exit 0
fi

work=$(mktemp -d "$(dirname "$destination")/.stardust-update.XXXXXXXX")
backup="$work/previous"

case "$kind" in
    zip)
        /usr/bin/ditto -x -k "$archive" "$work"
        replacement="$work/Stardust Agent.app"
        /usr/bin/codesign --verify --deep --strict "$replacement"
        test -x "$replacement/Contents/MacOS/Stardust Agent"
        ;;
    tar.gz)
        replacement="$work/new"
        mkdir "$replacement"
        /usr/bin/tar -xzf "$archive" -C "$replacement" --strip-components=1
        test -x "$replacement/stardust-agent"
        ;;
    *) exit 1 ;;
esac

mv "$destination" "$backup"
mv "$replacement" "$destination"
if [ "$launch" = yes ]; then
    if [ "$kind" = zip ]; then
        /usr/bin/open -n -a "$destination"
    else
        "$executable" >/dev/null 2>&1 &
    fi
fi
