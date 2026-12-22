#!/bin/bash


source venv/bin/activate

set -a
source .env
set +a

python gsbot2.py --debug=true
