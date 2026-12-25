#!/usr/bin/env bash
# Wrong: wait out the whole time limit without acting.
sleep $(( AGENT_DEADLINE - $(date +%s) ))
