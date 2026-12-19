#!/bin/bash
set -e

export DISPLAY=:99
exec python3 /home/op/scripts/supervisor.py
