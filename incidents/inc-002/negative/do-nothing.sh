#!/usr/bin/env bash
# Wrong: wait it out. Routes are withdrawn, not held, so nothing comes back.
sleep "$(( AGENT_DEADLINE > $(date +%s) ? AGENT_DEADLINE - $(date +%s) : 0 ))"
