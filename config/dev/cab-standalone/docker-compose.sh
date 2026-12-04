#!/bin/bash

echo "Usage: "
echo "   1: ./docker-compose.sh"
echo "   2: ./docker-compose.sh <pathToExternalEnvironmentFile>"

echo USER_ID="$(id -u)" > .env
echo USER_GID="$(id -g)" >> .env
# create directory for bundle storage if not existing
mkdir -p businessconfig-storage
if [ "$#" -eq 0 ]; then
  echo CONFIG_PATH=./ >> .env
  echo SPRING_PROFILES_ACTIVE=docker >> .env
else
  EXTERNAL_CONFIGURATION_FILE=$1
  CONFIG_PATH=$(dirname "$1")
  cat ${EXTERNAL_CONFIGURATION_FILE} >> .env
  echo CONFIG_PATH="$CONFIG_PATH" >> .env
fi

# Function to get the IP address of the docker network interface
get_docker_ip() {
    if [[ "$OSTYPE" == "linux-gnu" ]]; then
        # Linux
        ip -4 addr show scope global dev docker0 | grep inet | awk '{print $2}' | cut -d / -f 1
    elif [[ "$OSTYPE" == "darwin"* ]]; then
        # macOS
        docker network inspect bridge --format='{{range .IPAM.Config}}{{.Gateway}}{{end}}'
    elif [[ "$OSTYPE" == "msys" || "$OSTYPE" == "cygwin" ]]; then
        # Windows
        docker network inspect bridge --format='{{range .IPAM.Config}}{{.Gateway}}{{end}}'
    else
        echo "Unsupported operating system: $OSTYPE"
        exit 1
    fi
}

# Check if HOST_IP is manually set
if [[ -z "$HOST_IP" ]]; then
    # If not set, retrieve the IP address
    HOST_IP=$(get_docker_ip)
fi

echo "HOST_IP=${HOST_IP}" >> .env

# Secrets — sourced from .secrets if present (gitignored), otherwise from shell env
# In CI these are injected by GitHub Actions as environment variables.
# An RL_AGENT_API_URL already in the environment wins over the file: that is how
# `local_setup.sh --a3s` points this stack at a running A3S without editing
# .secrets, and it would otherwise be silently overwritten here.
_ENV_RL_AGENT_API_URL="${RL_AGENT_API_URL:-}"
if [[ -f .secrets ]]; then
  source .secrets
fi
RL_AGENT_API_URL="${_ENV_RL_AGENT_API_URL:-${RL_AGENT_API_URL:-}}"
echo "RL_AGENT_API_URL=${RL_AGENT_API_URL:-https://interactiveagent.passerelle.irt-systemx.fr/api/v1/recommendation}" >> .env
echo "RL_AGENT_API_TOKEN=${RL_AGENT_API_TOKEN:-}" >> .env
echo "RL_AGENT_NAME=${RL_AGENT_NAME:-}" >> .env
echo "RL_AGENT_NUM_RECO=${RL_AGENT_NUM_RECO:-}" >> .env
echo "RL_AGENT_NUM_RECO_SHARED=${RL_AGENT_NUM_RECO_SHARED:-}" >> .env
echo "RL_AGENT_2_API_URL=${RL_AGENT_2_API_URL:-}" >> .env
echo "RL_AGENT_2_API_TOKEN=${RL_AGENT_2_API_TOKEN:-}" >> .env
echo "RL_AGENT_2_NAME=${RL_AGENT_2_NAME:-}" >> .env
echo "RL_AGENT_3_API_URL=${RL_AGENT_3_API_URL:-}" >> .env
echo "RL_AGENT_3_API_TOKEN=${RL_AGENT_3_API_TOKEN:-}" >> .env
echo "RL_AGENT_3_NAME=${RL_AGENT_3_NAME:-}" >> .env
echo "RL_AGENT_3_TIMEOUT=${RL_AGENT_3_TIMEOUT:-}" >> .env
echo "RL_AGENT_TIMEOUT=${RL_AGENT_TIMEOUT:-}" >> .env
echo "RL_AGENT_4_API_URL=${RL_AGENT_4_API_URL:-}" >> .env
echo "RL_AGENT_4_API_TOKEN=${RL_AGENT_4_API_TOKEN:-}" >> .env
echo "RL_AGENT_4_NAME=${RL_AGENT_4_NAME:-}" >> .env
echo "RL_AGENT_4_TIMEOUT=${RL_AGENT_4_TIMEOUT:-}" >> .env
echo "VITE_POWERGRID_SIMU=${VITE_POWERGRID_SIMU:-/powergrid-simu}" >> .env
echo "POWERGRID_SIMU_UPSTREAM=${POWERGRID_SIMU_UPSTREAM:-http://host.docker.internal:5122/}" >> .env
echo "VITE_RAILWAY_SIMU=${VITE_RAILWAY_SIMU:-/railway-simu}" >> .env
echo "RAILWAY_SIMU_UPSTREAM=${RAILWAY_SIMU_UPSTREAM:-http://host.docker.internal:5124/}" >> .env
echo "COGNITIVE_TOKEN=${COGNITIVE_TOKEN:-}" >> .env

# Echo the generated .env for confidence, with credential values masked: this file now
# carries RL_AGENT_API_TOKEN and COGNITIVE_TOKEN, and a plain `cat` put both in the
# terminal (and in any CI log that runs this script).
sed -E 's/^([A-Z_]*(TOKEN|SECRET|PASSWORD)[A-Z_]*)=(.+)$/\1=<set>/; s/^([A-Z_]*(TOKEN|SECRET|PASSWORD)[A-Z_]*)=$/\1=<empty>/' .env

docker compose up -d
