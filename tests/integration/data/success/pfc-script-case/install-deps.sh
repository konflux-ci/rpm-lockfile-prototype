#!/bin/bash
set -ex

case "${VERSION_ID}" in
    9.* | 10.0)
        microdnf install -y test-script-common
        ;;
    *)
        exit 1
        ;;
esac

if [ $(arch) = x86_64 ]; then
    microdnf install -y test-script-x86
fi
