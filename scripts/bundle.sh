#!/bin/sh
set -eu
# Build from the clean image filesystem, never from the running launcher.
mkdir -p /etc/nut /run/nut /var/lib/nut
printf '[ups]\n driver = usbhid-ups\n port = auto\n vendorid = 0764\n productid = 0601\n' >/etc/nut/ups.conf
printf 'LISTEN 127.0.0.1 3493\nLISTEN ::1 3493\n' >/etc/nut/upsd.conf
: >/etc/nut/upsd.users
printf 'MODE=standalone\n' >/etc/nut/nut.conf
chmod 644 /etc/nut/ups.conf /etc/nut/upsd.conf /etc/nut/upsd.users /etc/nut/nut.conf
chmod 755 /etc/nut
cd /
# VFS copies every layer on every start. Share the large, immutable directories read-only.
set -- bin sbin lib etc var/lib/nut var/run
if [ -L lib64 ]; then set -- "$@" lib64; fi
tar --exclude='etc/hosts' --exclude='etc/hostname' --exclude='etc/resolv.conf' \
    --exclude='etc/shadow*' --exclude='etc/gshadow*' -czf /runtime.tar.gz "$@"
